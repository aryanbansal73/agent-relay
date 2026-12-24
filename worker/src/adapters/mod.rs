//! Adapter drivers: for each adapter kind, the sandboxed invocation (argv,
//! env, read-only binds, egress destinations) and a streaming parser that
//! turns the agent's stdout lines into normalized [`Item`]s.
//!
//! The adapter never decides policy; the supervisor owns the sandbox,
//! credentials, timers and the final lease event.

pub mod claude;
pub mod codex;
pub mod local;
pub mod mock;

use crate::config::{AdapterConfig, AdapterKind, MOCK_VERSION};
use crate::sandbox::Destination;
use serde_json::{json, Value};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FailureCategory {
    RateLimited,
    AuthFailed,
    BudgetExhausted,
    Timeout,
    SandboxViolation,
    AdapterError,
    AgentError,
    Cancelled,
}

impl FailureCategory {
    pub fn as_str(self) -> &'static str {
        match self {
            FailureCategory::RateLimited => "rate_limited",
            FailureCategory::AuthFailed => "auth_failed",
            FailureCategory::BudgetExhausted => "budget_exhausted",
            FailureCategory::Timeout => "timeout",
            FailureCategory::SandboxViolation => "sandbox_violation",
            FailureCategory::AdapterError => "adapter_error",
            FailureCategory::AgentError => "agent_error",
            FailureCategory::Cancelled => "cancelled",
        }
    }

    pub fn parse(text: &str) -> Option<Self> {
        Some(match text {
            "rate_limited" => FailureCategory::RateLimited,
            "auth_failed" => FailureCategory::AuthFailed,
            "budget_exhausted" => FailureCategory::BudgetExhausted,
            "timeout" => FailureCategory::Timeout,
            "sandbox_violation" => FailureCategory::SandboxViolation,
            "adapter_error" => FailureCategory::AdapterError,
            "agent_error" => FailureCategory::AgentError,
            "cancelled" => FailureCategory::Cancelled,
            _ => return None,
        })
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct Failure {
    pub category: FailureCategory,
    pub retryable: bool,
    pub resets_at: Option<String>,
    pub detail: String,
}

impl Failure {
    pub fn new(category: FailureCategory, retryable: bool, detail: impl Into<String>) -> Self {
        Self { category, retryable, resets_at: None, detail: detail.into() }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct Usage {
    /// `provider_reported`, `client_estimate` or `unknown`.
    pub source: &'static str,
    pub input_tokens: Option<u64>,
    pub output_tokens: Option<u64>,
    pub cost_usd: Option<f64>,
}

impl Usage {
    pub fn unknown() -> Self {
        Self { source: "unknown", input_tokens: None, output_tokens: None, cost_usd: None }
    }

    pub fn to_json(&self) -> Value {
        let mut m = serde_json::Map::new();
        m.insert("source".into(), json!(self.source));
        if let Some(v) = self.input_tokens {
            m.insert("input_tokens".into(), json!(v));
        }
        if let Some(v) = self.output_tokens {
            m.insert("output_tokens".into(), json!(v));
        }
        if let Some(v) = self.cost_usd.filter(|c| c.is_finite() && *c >= 0.0) {
            m.insert("cost_usd".into(), json!(v));
        }
        Value::Object(m)
    }
}

pub fn usage_source(text: &str) -> &'static str {
    match text {
        "provider_reported" => "provider_reported",
        "client_estimate" => "client_estimate",
        _ => "unknown",
    }
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct AgentResult {
    /// The agent's own outcome claim (relay-jsonl). Advisory: the supervisor decides.
    pub outcome: Option<String>,
    pub handoff_id: Option<String>,
    pub evidence: Option<String>,
}

#[derive(Debug, Clone, PartialEq)]
pub enum Item {
    Progress(String),
    /// The agent's final report text.
    Report(String),
    Usage(Usage),
    Failure(Failure),
    /// The agent finished normally.
    Result(AgentResult),
}

pub trait StreamParser: Send {
    /// One line of the agent's stdout (without the newline).
    fn parse_line(&mut self, line: &str) -> Vec<Item>;
    /// Called once after the agent exits (`None` when it was killed).
    fn finish(&mut self, exit_code: Option<i32>) -> Vec<Item>;
}

/// Categorize agent failure text, case-insensitively, per docs/worker-protocol.md.
pub fn categorize(text: &str) -> (FailureCategory, bool) {
    let t = text.to_lowercase();
    let any = |needles: &[&str]| needles.iter().any(|n| t.contains(n));
    if any(&["429", "rate limit", "usage limit", "quota"]) {
        (FailureCategory::RateLimited, true)
    } else if any(&["401", "403", "invalid api key", "authentication", "not logged in", "unauthorized",
        // A suspended account or organization.
        "has been disabled", "has been suspended", "has been banned", "has been deactivated"]) {
        (FailureCategory::AuthFailed, false)
    } else if any(&["budget"]) {
        (FailureCategory::BudgetExhausted, false)
    } else {
        (FailureCategory::AgentError, false)
    }
}

pub fn failure_from_text(text: &str) -> Failure {
    let (category, retryable) = categorize(text);
    Failure::new(category, retryable, text.trim())
}

/// What the parser saw, folded together.
#[derive(Debug, Default, Clone)]
pub struct Summary {
    pub report: Option<String>,
    pub usage: Option<Usage>,
    pub failure: Option<Failure>,
    pub result: Option<AgentResult>,
}

impl Summary {
    pub fn absorb(&mut self, item: &Item) {
        match item {
            Item::Progress(_) => {}
            Item::Report(text) => {
                if !text.trim().is_empty() {
                    self.report = Some(text.clone());
                }
            }
            Item::Usage(u) => self.usage = Some(u.clone()),
            // The first failure wins; later ones are usually consequences.
            Item::Failure(f) => {
                if self.failure.is_none() {
                    self.failure = Some(f.clone());
                }
            }
            Item::Result(r) => self.result = Some(r.clone()),
        }
    }
}

/// Everything adapter-specific about one sandboxed run.
#[derive(Debug, Clone, Default)]
pub struct Invocation {
    pub argv: Vec<String>,
    /// Adapter env only (telemetry opt-outs, credential). The supervisor adds the base env.
    pub env: Vec<(String, String)>,
    pub ro_binds: Vec<(PathBuf, PathBuf)>,
    /// Egress destinations. Empty = `Egress::None`.
    pub destinations: Vec<Destination>,
    /// File under the job's home that holds the agent's last message, if any.
    pub report_file: Option<PathBuf>,
    /// Directories to create under the job's home before the run.
    pub home_dirs: Vec<PathBuf>,
    /// Private files (mode 600) to write under the job's home before the run.
    pub home_files: Vec<(PathBuf, String)>,
}

pub struct InvocationContext<'a> {
    pub prompt: &'a str,
    pub max_cost_usd: f64,
    /// (env name, secret), read at job time.
    pub credential: Option<(String, String)>,
    /// The hub as a destination, when the lease carries a memory token.
    pub memory_hub: Option<Destination>,
    /// Validated effort level and model from the lease (see `Claim::valid_effort`).
    pub effort: Option<&'a str>,
    pub model: Option<&'a str>,
    /// The job runs inside the macOS Seatbelt sandbox, where an agent cannot start a sandbox of its own.
    pub outer_seatbelt: bool,
}

pub fn invocation(cfg: &AdapterConfig, ctx: &InvocationContext) -> Invocation {
    let mut inv = match cfg.kind {
        AdapterKind::ClaudeCode => claude::invocation(cfg, ctx),
        AdapterKind::Codex => codex::invocation(cfg, ctx),
        AdapterKind::Local => local::invocation(cfg, ctx),
        AdapterKind::Mock => mock::invocation(cfg, ctx),
    };
    for p in &cfg.ro_paths {
        inv.ro_binds.push((p.clone(), p.clone()));
    }
    if let Some((name, secret)) = ctx.credential.as_ref().filter(|(name, _)| name != codex::LOGIN_ENV) {
        inv.env.push((name.clone(), secret.clone()));
    }
    if let Some(hub) = &ctx.memory_hub {
        if !inv.destinations.contains(hub) {
            inv.destinations.push(hub.clone());
        }
    }
    inv
}

pub fn parser(cfg: &AdapterConfig, max_cost_usd: f64) -> Box<dyn StreamParser> {
    match cfg.kind {
        AdapterKind::ClaudeCode => Box::new(claude::ClaudeParser::new(max_cost_usd)),
        AdapterKind::Codex => Box::new(codex::CodexParser::default()),
        AdapterKind::Local | AdapterKind::Mock => Box::new(RelayJsonlParser::default()),
    }
}

/// Parser for the relay-jsonl protocol spoken by the mock agent and the
/// local-model agent.
#[derive(Default)]
pub struct RelayJsonlParser {
    finished: bool,
    unparseable: usize,
}

const AGENT_CATEGORIES: &[FailureCategory] = &[
    FailureCategory::RateLimited,
    FailureCategory::AuthFailed,
    FailureCategory::BudgetExhausted,
    FailureCategory::AgentError,
    FailureCategory::AdapterError,
];

impl StreamParser for RelayJsonlParser {
    fn parse_line(&mut self, line: &str) -> Vec<Item> {
        let Ok(v) = serde_json::from_str::<Value>(line.trim()) else {
            if !line.trim().is_empty() {
                self.unparseable += 1;
            }
            return vec![];
        };
        let text = |k: &str| v.get(k).and_then(Value::as_str).map(str::to_string);
        match v.get("type").and_then(Value::as_str) {
            Some("progress") => text("text").map(Item::Progress).into_iter().collect(),
            Some("result") if !self.finished => {
                self.finished = true;
                let evidence = text("evidence").filter(|e| !e.trim().is_empty());
                let mut items = vec![];
                if let Some(u) = v.get("usage").filter(|u| u.is_object()) {
                    items.push(Item::Usage(Usage {
                        source: usage_source(u.get("source").and_then(Value::as_str).unwrap_or("")),
                        input_tokens: u.get("input_tokens").and_then(Value::as_u64),
                        output_tokens: u.get("output_tokens").and_then(Value::as_u64),
                        cost_usd: u.get("cost_usd").and_then(Value::as_f64),
                    }));
                }
                if let Some(e) = &evidence {
                    items.push(Item::Report(e.clone()));
                }
                items.push(Item::Result(AgentResult { outcome: text("outcome"), handoff_id: text("handoff_id"), evidence }));
                items
            }
            Some("failure") if !self.finished => {
                self.finished = true;
                let category = text("category")
                    .and_then(|c| FailureCategory::parse(&c))
                    .filter(|c| AGENT_CATEGORIES.contains(c))
                    .unwrap_or(FailureCategory::AgentError);
                let retryable = category == FailureCategory::RateLimited
                    && v.get("retryable").and_then(Value::as_bool).unwrap_or(true);
                let resets_at = v.get("resets_at").and_then(crate::util::normalize_reset);
                let detail = text("detail").unwrap_or_else(|| "agent reported a failure".into());
                vec![Item::Failure(Failure { category, retryable, resets_at, detail })]
            }
            _ => vec![],
        }
    }

    fn finish(&mut self, exit_code: Option<i32>) -> Vec<Item> {
        if self.finished {
            return vec![];
        }
        let mut detail = match exit_code {
            Some(c) => format!("agent exited with status {c} without a result"),
            None => "agent was stopped without a result".to_string(),
        };
        if self.unparseable > 0 {
            detail.push_str(&format!(" ({} unparseable output lines)", self.unparseable));
        }
        vec![Item::Failure(Failure::new(FailureCategory::AdapterError, false, detail))]
    }
}

/// Search any depth of a JSON value for `usage_limit.resets_at`.
pub fn find_usage_limit_reset(v: &Value) -> Option<String> {
    match v {
        Value::Object(m) => {
            if let Some(r) = m.get("usage_limit").and_then(|u| u.get("resets_at")) {
                if let Some(t) = crate::util::normalize_reset(r) {
                    return Some(t);
                }
            }
            m.values().find_map(find_usage_limit_reset)
        }
        Value::Array(a) => a.iter().find_map(find_usage_limit_reset),
        _ => None,
    }
}

/// Result of probing an adapter outside the sandbox.
#[derive(Debug, Clone, PartialEq)]
pub struct Probe {
    pub version: String,
    /// Some(reason) when the adapter must be reported `disabled`.
    pub disabled: Option<String>,
}

/// Extract the first version-looking token (`2.1.12` from `2.1.12 (Claude Code)`,
/// `0.80.0` from `codex-cli 0.80.0`).
pub fn parse_version(output: &str) -> Option<String> {
    output
        .split(|c: char| c.is_whitespace() || c == '(' || c == ')' || c == ',')
        .map(|t| t.trim_start_matches('v'))
        .find(|t| {
            let mut parts = t.split('.');
            parts.next().is_some_and(|p| !p.is_empty() && p.bytes().all(|b| b.is_ascii_digit()))
                && parts.next().is_some_and(|p| p.bytes().next().is_some_and(|b| b.is_ascii_digit()))
        })
        .map(str::to_string)
}

/// Run `binary --version` on the host (never with credentials) and compare
/// against `tested_versions`.
pub fn probe(cfg: &AdapterConfig, scratch_home: &Path) -> Probe {
    match cfg.kind {
        AdapterKind::Mock => Probe { version: MOCK_VERSION.into(), disabled: None },
        AdapterKind::Local => local::probe(cfg),
        AdapterKind::ClaudeCode | AdapterKind::Codex => {
            let Some(binary) = &cfg.binary else {
                return Probe { version: "unknown".into(), disabled: Some("no binary configured".into()) };
            };
            let output = match run_version(binary, scratch_home, Duration::from_secs(15)) {
                Ok(o) => o,
                Err(e) => return Probe { version: "unknown".into(), disabled: Some(e) },
            };
            match parse_version(&output) {
                None => Probe { version: "unknown".into(), disabled: Some("could not read the version".into()) },
                Some(v) => {
                    let tested = cfg.tested_versions.as_deref().unwrap_or(&[]);
                    let disabled = (!tested.iter().any(|t| t == &v)).then(|| format!("version {v} is not in tested_versions"));
                    Probe { version: v, disabled }
                }
            }
        }
    }
}

fn run_version(binary: &Path, home: &Path, timeout: Duration) -> Result<String, String> {
    let _ = std::fs::create_dir_all(home);
    let mut child = Command::new(binary)
        .arg("--version")
        .env_clear()
        .env("PATH", "/usr/local/bin:/usr/bin:/bin")
        .env("HOME", home)
        .env("LANG", "C.UTF-8")
        .env("DISABLE_TELEMETRY", "1")
        .env("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
        .current_dir(home)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("cannot run {} --version: {}", binary.display(), e.kind()))?;
    let start = Instant::now();
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) if start.elapsed() < timeout => std::thread::sleep(Duration::from_millis(20)),
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(format!("{} --version timed out", binary.display()));
            }
        }
    }
    let mut out = String::new();
    if let Some(mut s) = child.stdout.take() {
        use std::io::Read;
        let mut buf = Vec::new();
        let _ = s.by_ref().take(64 * 1024).read_to_end(&mut buf);
        out = String::from_utf8_lossy(&buf).into_owned();
    }
    Ok(out)
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    pub(crate) fn fixture(name: &str) -> String {
        let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures").join(name);
        std::fs::read_to_string(&path).unwrap_or_else(|e| panic!("{}: {e}", path.display()))
    }

    pub(crate) fn run(parser: &mut dyn StreamParser, text: &str, exit: Option<i32>) -> (Vec<Item>, Summary) {
        let mut items = vec![];
        for line in text.lines() {
            items.extend(parser.parse_line(line));
        }
        items.extend(parser.finish(exit));
        let mut s = Summary::default();
        for i in &items {
            s.absorb(i);
        }
        (items, s)
    }

    #[test]
    fn failure_text_categories() {
        use FailureCategory::*;
        let table = [
            ("API Error: 429 Too Many Requests", RateLimited, true),
            ("You have hit your Rate Limit", RateLimited, true),
            ("Claude usage limit reached|1797667200", RateLimited, true),
            ("Quota exceeded for this month", RateLimited, true),
            ("HTTP 401", AuthFailed, false),
            ("This organization has been disabled.", AuthFailed, false),
            ("403 Forbidden", AuthFailed, false),
            ("Invalid API key · Please run /login", AuthFailed, false),
            ("Authentication failed", AuthFailed, false),
            ("Not logged in", AuthFailed, false),
            ("unauthorized: token revoked", AuthFailed, false),
            ("Exceeded max budget", BudgetExhausted, false),
            ("error_max_budget_usd", BudgetExhausted, false),
            ("I could not find the file", AgentError, false),
            ("", AgentError, false),
            // Rate limit wins over auth when both appear.
            ("429 unauthorized", RateLimited, true),
        ];
        for (text, category, retryable) in table {
            assert_eq!(categorize(text), (category, retryable), "{text:?}");
        }
    }

    #[test]
    fn relay_jsonl_mock_result() {
        let mut p = RelayJsonlParser::default();
        let (items, s) = run(&mut p, &fixture("mock-result.jsonl"), Some(0));
        assert_eq!(items.iter().filter(|i| matches!(i, Item::Progress(_))).count(), 1);
        let r = s.result.unwrap();
        assert_eq!(r.outcome.as_deref(), Some("no_change"));
        assert!(r.handoff_id.unwrap().starts_with("ho_"));
        assert_eq!(s.usage.unwrap().source, "client_estimate");
        assert!(s.failure.is_none() && s.report.is_none());
    }

    #[test]
    fn relay_jsonl_failure_and_bad_output() {
        let mut p = RelayJsonlParser::default();
        let (_, s) = run(&mut p, &fixture("mock-rate-limited.jsonl"), Some(0));
        let f = s.failure.unwrap();
        assert_eq!(f.category, FailureCategory::RateLimited);
        assert!(f.retryable);
        assert_eq!(f.resets_at.as_deref(), Some("2026-12-19T08:00:00Z"));

        // An agent may not claim a supervisor-only category.
        let mut p = RelayJsonlParser::default();
        let (_, s) = run(&mut p, r#"{"type":"failure","category":"sandbox_violation","retryable":true,"detail":"x"}"#, Some(0));
        let f = s.failure.unwrap();
        assert_eq!((f.category, f.retryable), (FailureCategory::AgentError, false));

        let mut p = RelayJsonlParser::default();
        let (_, s) = run(&mut p, "garbage\nmore garbage", Some(3));
        let f = s.failure.unwrap();
        assert_eq!(f.category, FailureCategory::AdapterError);
        assert!(f.detail.contains("status 3") && f.detail.contains("2 unparseable"), "{}", f.detail);
    }

    #[test]
    fn versions_are_extracted() {
        assert_eq!(parse_version("2.1.12 (Claude Code)\n").as_deref(), Some("2.1.12"));
        assert_eq!(parse_version("codex-cli 0.80.0").as_deref(), Some("0.80.0"));
        assert_eq!(parse_version("v1.2.3-beta").as_deref(), Some("1.2.3-beta"));
        assert_eq!(parse_version("no version here"), None);
    }

    #[test]
    fn version_probe_disables_untested_versions() {
        let dir = tempfile::tempdir().unwrap();
        let bin = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/fake-claude.sh");
        let mut cfg = crate::config::Config::parse(crate::config::tests::DOC_EXAMPLE).unwrap().adapters[0].clone();
        cfg.binary = Some(bin);
        let p = probe(&cfg, dir.path());
        assert_eq!(p, Probe { version: "2.1.12".into(), disabled: None });
        cfg.tested_versions = Some(vec!["2.0.0".into()]);
        assert!(probe(&cfg, dir.path()).disabled.unwrap().contains("not in tested_versions"));
        cfg.binary = Some(PathBuf::from("/nonexistent/claude"));
        assert_eq!(probe(&cfg, dir.path()).version, "unknown");
    }

    #[test]
    fn usage_limit_reset_found_anywhere() {
        let v: Value = serde_json::from_str(r#"{"type":"system","x":[{"usage_limit":{"resets_at":1797667200}}]}"#).unwrap();
        assert_eq!(find_usage_limit_reset(&v).as_deref(), Some("2026-12-19T08:00:00Z"));
    }
}
