//! Claude Code (`kind: claude-code`), headless stream-json mode.

use super::{categorize, find_usage_limit_reset, Failure, FailureCategory, InvocationContext, Invocation, Item, StreamParser, Usage, AgentResult};
use crate::config::AdapterConfig;
use serde_json::Value;

pub const ALLOWED_TOOLS: &str = "Read,Edit,Write,Glob,Grep,Bash(python3 -m pytest *)";
/// Credential variable for a Claude subscription token from `claude setup-token`.
pub const OAUTH_ENV: &str = "CLAUDE_CODE_OAUTH_TOKEN";
/// The plain-HTTP name the egress proxy serves as the sign-in broker (sandbox::Broker).
pub const BROKER_HOST: &str = "anthropic.broker.relay";
/// Where the broker sends Claude Code's requests, always over TLS.
pub const BROKER_UPSTREAM: &str = "api.anthropic.com:443";

/// The credential stays host-side and the agent gets a placeholder (config `credential.broker`).
pub fn uses_broker(cfg: &AdapterConfig) -> bool {
    uses_oauth(cfg) && cfg.credential.as_ref().is_some_and(|c| c.broker)
}

/// True when the adapter signs in with a subscription token rather than an API key.
pub fn uses_oauth(cfg: &AdapterConfig) -> bool {
    cfg.credential.as_ref().is_some_and(|c| c.env == OAUTH_ENV)
}

/// All input Claude read: Claude Code reports cached input apart from `input_tokens`, while
/// Codex's `input_tokens` already includes it, so the hub compares like with like.
fn input_tokens(result: &Value) -> Option<u64> {
    let field = |k: &str| result.pointer(&format!("/usage/{k}")).and_then(Value::as_u64);
    let base = field("input_tokens")?;
    Some(["cache_read_input_tokens", "cache_creation_input_tokens"].iter()
        .fold(base, |sum, k| sum.saturating_add(field(k).unwrap_or(0))))
}

pub fn invocation(cfg: &AdapterConfig, ctx: &InvocationContext) -> Invocation {
    let binary = cfg.binary.clone().unwrap_or_default();
    let mut argv = vec![binary.to_string_lossy().into_owned()];
    if uses_oauth(cfg) {
        // `--bare` reads only ANTHROPIC_API_KEY. With a subscription token, run the normal mode
        // with nothing from the checkout or the home folder: no CLAUDE.md, skills, plugins,
        // hooks or MCP servers, no settings files, only built-in tools, and no saved session.
        argv.extend(["--safe-mode".into(), "--strict-mcp-config".into(), "--setting-sources".into(), "".into(),
                     "--tools".into(), "Read,Edit,Write,Glob,Grep,Bash".into(), "--no-session-persistence".into()]);
    } else {
        argv.push("--bare".into());
    }
    argv.extend([
        "-p".into(),
        ctx.prompt.to_string(),
        "--output-format".into(),
        "stream-json".into(),
        "--verbose".into(),
        "--permission-mode".into(),
        "dontAsk".into(),
        "--allowedTools".into(),
        ALLOWED_TOOLS.into(),
        "--max-budget-usd".into(),
        format!("{}", ctx.max_cost_usd),
    ]);
    if let Some(effort) = ctx.effort {
        argv.extend(["--effort".into(), effort.into()]);
    }
    if let Some(model) = ctx.model {
        argv.extend(["--model".into(), model.into()]);
    }
    Invocation {
        argv,
        env: vec![
            ("DISABLE_TELEMETRY".into(), "1".into()),
            ("DISABLE_ERROR_REPORTING".into(), "1".into()),
            ("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC".into(), "1".into()),
            // Claude Code otherwise writes to /tmp/claude-<uid>, which on macOS is the host's
            // shared /tmp (outside the sandbox's writable paths). /tmp maps to the job's own tmp.
            ("CLAUDE_CODE_TMPDIR".into(), "/tmp".into()),
        ]
        .into_iter()
        .chain(uses_broker(cfg).then(|| ("ANTHROPIC_BASE_URL".into(), format!("http://{BROKER_HOST}"))))
        .collect(),
        ro_binds: vec![(binary.clone(), binary)],
        destinations: cfg.destinations(),
        report_file: None,
        home_dirs: vec![],
        home_files: vec![],
    }
}

pub struct ClaudeParser {
    max_cost_usd: f64,
    saw_result: bool,
    /// An `api_retry` rate limit or a `usage_limit` was seen: Some(resets_at?).
    rate_limit: Option<Option<String>>,
    unparseable: usize,
}

impl ClaudeParser {
    pub fn new(max_cost_usd: f64) -> Self {
        Self { max_cost_usd, saw_result: false, rate_limit: None, unparseable: 0 }
    }

    fn rate_limited(&self, detail: String) -> Option<Failure> {
        self.rate_limit.as_ref().map(|resets_at| Failure {
            category: FailureCategory::RateLimited,
            retryable: true,
            resets_at: resets_at.clone(),
            detail,
        })
    }

    fn remember_rate_limit(&mut self, resets_at: Option<String>) {
        match &mut self.rate_limit {
            Some(existing) => {
                if resets_at.is_some() {
                    *existing = resets_at;
                }
            }
            None => self.rate_limit = Some(resets_at),
        }
    }
}

fn error_text(v: &Value) -> String {
    let mut parts: Vec<String> = vec![];
    for key in ["result", "error", "subtype"] {
        match v.get(key) {
            Some(Value::String(s)) if !s.is_empty() => parts.push(s.clone()),
            Some(Value::Object(o)) => {
                if let Some(m) = o.get("message").and_then(Value::as_str) {
                    parts.push(m.to_string());
                }
            }
            _ => {}
        }
    }
    if let Some(Value::Array(errors)) = v.get("errors") {
        for e in errors {
            match e {
                Value::String(s) => parts.push(s.clone()),
                other => parts.push(other.to_string()),
            }
        }
    }
    if parts.is_empty() {
        "Claude Code reported an error".into()
    } else {
        parts.join("; ")
    }
}

impl StreamParser for ClaudeParser {
    fn parse_line(&mut self, line: &str) -> Vec<Item> {
        let line = line.trim();
        if line.is_empty() {
            return vec![];
        }
        let Ok(v) = serde_json::from_str::<Value>(line) else {
            self.unparseable += 1;
            return vec![];
        };
        if let Some(reset) = find_usage_limit_reset(&v) {
            self.remember_rate_limit(Some(reset));
        }
        match v.get("type").and_then(Value::as_str) {
            Some("assistant") => {
                let texts: Vec<&str> = v
                    .pointer("/message/content")
                    .and_then(Value::as_array)
                    .map(|c| {
                        c.iter()
                            .filter(|b| b.get("type").and_then(Value::as_str) == Some("text"))
                            .filter_map(|b| b.get("text").and_then(Value::as_str))
                            .collect()
                    })
                    .unwrap_or_default();
                let text = texts.join("\n");
                if text.trim().is_empty() { vec![] } else { vec![Item::Progress(text)] }
            }
            Some("system") if v.get("subtype").and_then(Value::as_str) == Some("api_retry") => {
                let error = v.get("error").and_then(Value::as_str).unwrap_or("");
                if error == "rate_limit" {
                    self.remember_rate_limit(None);
                }
                vec![]
            }
            Some("result") if !self.saw_result => {
                self.saw_result = true;
                let mut items = vec![];
                let usage = Usage {
                    source: "client_estimate",
                    input_tokens: input_tokens(&v),
                    output_tokens: v.pointer("/usage/output_tokens").and_then(Value::as_u64),
                    cost_usd: v.get("total_cost_usd").and_then(Value::as_f64),
                };
                let cost = usage.cost_usd;
                items.push(Item::Usage(usage));
                if v.get("is_error").and_then(Value::as_bool).unwrap_or(false) {
                    let text = error_text(&v);
                    let failure = self.rate_limited(text.clone()).unwrap_or_else(|| {
                        let (category, retryable) = categorize(&text);
                        Failure::new(category, retryable, text)
                    });
                    items.push(Item::Failure(failure));
                    return items;
                }
                if let Some(cost) = cost {
                    if cost > self.max_cost_usd {
                        items.push(Item::Failure(Failure::new(
                            FailureCategory::BudgetExhausted,
                            false,
                            format!("total_cost_usd {cost} exceeds max_cost_usd {}", self.max_cost_usd),
                        )));
                        return items;
                    }
                }
                let report = v.get("result").and_then(Value::as_str).unwrap_or("").to_string();
                if !report.trim().is_empty() {
                    items.push(Item::Report(report));
                }
                items.push(Item::Result(AgentResult::default()));
                items
            }
            _ => vec![],
        }
    }

    fn finish(&mut self, exit_code: Option<i32>) -> Vec<Item> {
        if self.saw_result {
            return vec![];
        }
        let mut detail = match exit_code {
            Some(c) => format!("Claude Code exited with status {c} without a result"),
            None => "Claude Code was stopped without a result".into(),
        };
        if self.unparseable > 0 {
            detail.push_str(&format!(" ({} unparseable output lines)", self.unparseable));
        }
        let failure = self
            .rate_limited(format!("{detail} after a rate limit"))
            .unwrap_or_else(|| Failure::new(FailureCategory::AdapterError, false, detail));
        vec![Item::Failure(failure)]
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::adapters::tests::{fixture, run};

    #[test]
    fn success_stream_gives_progress_report_and_usage() {
        let mut p = ClaudeParser::new(3.0);
        let (items, s) = run(&mut p, &fixture("claude-success.jsonl"), Some(0));
        let progress: Vec<_> = items.iter().filter_map(|i| if let Item::Progress(t) = i { Some(t) } else { None }).collect();
        assert_eq!(progress.len(), 2);
        assert!(progress[0].contains("look at the parser"));
        assert!(s.failure.is_none());
        assert!(s.result.is_some());
        assert!(s.report.unwrap().contains("off-by-one"));
        let u = s.usage.unwrap();
        assert_eq!((u.source, u.input_tokens, u.output_tokens), ("client_estimate", Some(48210), Some(3120)));
        assert_eq!(u.cost_usd, Some(0.41));
    }

    #[test]
    fn error_after_rate_limit_retry_becomes_rate_limited_with_reset() {
        let mut p = ClaudeParser::new(3.0);
        let (_, s) = run(&mut p, &fixture("claude-rate-limited.jsonl"), Some(1));
        let f = s.failure.unwrap();
        assert_eq!(f.category, FailureCategory::RateLimited);
        assert!(f.retryable);
        assert_eq!(f.resets_at.as_deref(), Some("2026-12-19T08:00:00Z"));
    }

    #[test]
    fn crash_after_api_retry_without_reset_is_rate_limited() {
        let mut p = ClaudeParser::new(3.0);
        let lines = r#"{"type":"system","subtype":"init","session_id":"s1"}
{"type":"system","subtype":"api_retry","attempt":1,"max_retries":10,"retry_delay_ms":500,"error_status":429,"error":"rate_limit"}"#;
        let (_, s) = run(&mut p, lines, Some(1));
        let f = s.failure.unwrap();
        assert_eq!((f.category, f.retryable, f.resets_at), (FailureCategory::RateLimited, true, None));
    }

    #[test]
    fn auth_error_result() {
        let mut p = ClaudeParser::new(3.0);
        let (_, s) = run(&mut p, &fixture("claude-auth-error.jsonl"), Some(1));
        let f = s.failure.unwrap();
        assert_eq!((f.category, f.retryable), (FailureCategory::AuthFailed, false));
        assert!(f.detail.contains("Invalid API key"));
    }

    #[test]
    fn cost_above_cap_is_budget_exhausted() {
        let mut p = ClaudeParser::new(0.10);
        let (_, s) = run(&mut p, &fixture("claude-success.jsonl"), Some(0));
        let f = s.failure.unwrap();
        assert_eq!(f.category, FailureCategory::BudgetExhausted);
        assert!(s.result.is_none());
    }

    #[test]
    fn crash_without_result_is_adapter_error() {
        let mut p = ClaudeParser::new(3.0);
        let (_, s) = run(&mut p, "Segmentation fault\n{\"type\":\"system\",\"subtype\":\"init\"}", Some(139));
        let f = s.failure.unwrap();
        assert_eq!(f.category, FailureCategory::AdapterError);
        assert!(f.detail.contains("139") && f.detail.contains("1 unparseable"));
    }

    #[test]
    fn argv_matches_the_protocol() {
        let cfg = crate::config::Config::parse(crate::config::tests::DOC_EXAMPLE).unwrap().adapters[0].clone();
        let ctx = InvocationContext { prompt: "# Task", max_cost_usd: 3.0, credential: Some(("ANTHROPIC_API_KEY".into(), "sk-x".into())), memory_hub: None, effort: None, model: None, outer_seatbelt: false };
        let inv = crate::adapters::invocation(&cfg, &ctx);
        assert_eq!(
            inv.argv,
            ["/usr/local/bin/claude", "--bare", "-p", "# Task", "--output-format", "stream-json", "--verbose",
             "--permission-mode", "dontAsk", "--allowedTools", ALLOWED_TOOLS, "--max-budget-usd", "3"]
        );
        for k in ["DISABLE_TELEMETRY", "DISABLE_ERROR_REPORTING", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "CLAUDE_CODE_TMPDIR", "ANTHROPIC_API_KEY"] {
            assert!(inv.env.iter().any(|(n, _)| n == k), "{k}");
        }
        assert_eq!(inv.destinations[0].to_string(), "api.anthropic.com:443");
        assert!(inv.ro_binds.iter().any(|(h, _)| h.to_str() == Some("/usr/local/lib/node_modules")));
    }

    #[test]
    fn cached_input_counts_as_input() {
        let with = serde_json::json!({"usage": {"input_tokens": 4, "cache_read_input_tokens": 20000,
                                                "cache_creation_input_tokens": 3000, "output_tokens": 378}});
        assert_eq!(input_tokens(&with), Some(23004));
        let without = serde_json::json!({"usage": {"input_tokens": 48210, "output_tokens": 3120}});
        assert_eq!(input_tokens(&without), Some(48210));
        let huge = serde_json::json!({"usage": {"input_tokens": u64::MAX, "cache_read_input_tokens": 5}});
        assert_eq!(input_tokens(&huge), Some(u64::MAX));
        assert_eq!(input_tokens(&serde_json::json!({"usage": {"cache_read_input_tokens": 5}})), None);
    }

    #[test]
    fn with_the_broker_claude_code_talks_plain_http_to_the_proxy_and_holds_only_the_placeholder() {
        let mut cfg = crate::config::Config::parse(crate::config::tests::DOC_EXAMPLE).unwrap().adapters[0].clone();
        cfg.credential = Some(crate::config::Credential { env: OAUTH_ENV.into(), file: "/etc/relay/claude.token".into(), broker: true });
        assert!(uses_broker(&cfg));
        let ctx = InvocationContext { prompt: "# Task", max_cost_usd: 3.0, credential: Some((OAUTH_ENV.into(), "relay-placeholder-ab".into())),
                                      memory_hub: None, effort: None, model: None, outer_seatbelt: false };
        let inv = crate::adapters::invocation(&cfg, &ctx);
        assert!(inv.env.contains(&("ANTHROPIC_BASE_URL".into(), "http://anthropic.broker.relay".into())));
        assert!(inv.env.contains(&(OAUTH_ENV.into(), "relay-placeholder-ab".into())));
        cfg.credential.as_mut().unwrap().broker = false;
        let inv = crate::adapters::invocation(&cfg, &ctx);
        assert!(!inv.env.iter().any(|(k, _)| k == "ANTHROPIC_BASE_URL"));
    }

    #[test]
    fn a_subscription_token_runs_without_bare_and_without_local_settings() {
        let mut cfg = crate::config::Config::parse(crate::config::tests::DOC_EXAMPLE).unwrap().adapters[0].clone();
        cfg.credential = Some(crate::config::Credential { env: OAUTH_ENV.into(), file: "/etc/relay/claude.token".into(), broker: false });
        let ctx = InvocationContext { prompt: "# Task", max_cost_usd: 3.0, credential: Some((OAUTH_ENV.into(), "t".into())), memory_hub: None, effort: None, model: None, outer_seatbelt: false };
        let inv = crate::adapters::invocation(&cfg, &ctx);
        assert!(!inv.argv.iter().any(|a| a == "--bare"));
        assert_eq!(&inv.argv[1..9], ["--safe-mode", "--strict-mcp-config", "--setting-sources", "", "--tools",
                                     "Read,Edit,Write,Glob,Grep,Bash", "--no-session-persistence", "-p"]);
        assert!(inv.env.iter().any(|(n, _)| n == OAUTH_ENV));
    }

    #[test]
    fn effort_and_model_from_the_lease_become_flags() {
        let cfg = crate::config::Config::parse(crate::config::tests::DOC_EXAMPLE).unwrap().adapters[0].clone();
        let ctx = InvocationContext { prompt: "# Task", max_cost_usd: 3.0, credential: None, memory_hub: None, effort: Some("high"), model: Some("claude-sonnet-5-5"), outer_seatbelt: false };
        let inv = crate::adapters::invocation(&cfg, &ctx);
        assert_eq!(&inv.argv[inv.argv.len() - 4..], ["--effort", "high", "--model", "claude-sonnet-5-5"]);
    }
}
