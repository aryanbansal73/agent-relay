//! Codex (`kind: codex`), `codex exec --json`.

use super::{categorize, AgentResult, Failure, FailureCategory, Invocation, InvocationContext, Item, StreamParser, Usage};
use crate::config::AdapterConfig;
use serde_json::Value;
use std::path::PathBuf;

/// Inside the sandbox. /job is read-only, so the last message goes to $HOME.
pub const LAST_MESSAGE: &str = "/home/agent/last-message.txt";

/// Marks a credential file as the `auth.json` of a ChatGPT sign-in. It becomes a file in the job's
/// CODEX_HOME, never an environment variable.
pub const LOGIN_ENV: &str = "CODEX_AUTH_JSON";
/// Where that file goes, relative to the job's home.
pub const AUTH_FILE: &str = ".codex/auth.json";
pub const MAX_AUTH_BYTES: usize = 64 * 1024;

/// A ChatGPT sign-in as one line of JSON, or None when `text` is not one.
pub fn login(text: &str) -> Option<String> {
    let v: Value = serde_json::from_str(text).ok()?;
    ["access_token", "refresh_token", "account_id"].iter().all(|k| token(&v, k).is_some()).then(|| v.to_string())
}

fn token<'a>(v: &'a Value, key: &str) -> Option<&'a str> {
    v.get("tokens")?.get(key)?.as_str().filter(|s| !s.is_empty())
}

/// The secrets inside a sign-in, for redaction.
pub fn secrets(login: &str) -> Vec<String> {
    let v: Value = serde_json::from_str(login).unwrap_or_default();
    ["access_token", "refresh_token", "id_token"].iter().filter_map(|k| token(&v, k)).map(str::to_string).collect()
}

/// Codex renews its tokens as it runs, and a used refresh token stops working, so the renewed
/// sign-in must be kept. The file was in the agent's reach: it only counts for the same account.
pub fn renewed(before: &str, after: &str) -> Option<String> {
    let after = login(after)?;
    let (old, new): (Value, Value) = (serde_json::from_str(before).ok()?, serde_json::from_str(&after).ok()?);
    let same_account = token(&old, "account_id") == token(&new, "account_id");
    (same_account && old.get("tokens") != new.get("tokens")).then_some(after)
}

/// Codex wraps each command it runs in its own sandbox. macOS cannot start one inside the worker's
/// Seatbelt sandbox, so there every command would fail; inside Seatbelt, Codex's own layer is off
/// and the worker's sandbox alone confines the job (docs/subscriptions.md). Anywhere else Codex
/// keeps its own sandbox.
pub fn sandbox_mode(ctx: &InvocationContext) -> &'static str {
    if ctx.outer_seatbelt { "danger-full-access" } else { "workspace-write" }
}

pub fn invocation(cfg: &AdapterConfig, ctx: &InvocationContext) -> Invocation {
    let binary = cfg.binary.clone().unwrap_or_default();
    let mut argv = vec![
        binary.to_string_lossy().into_owned(),
        "exec".into(),
        "--json".into(),
        "--sandbox".into(),
        sandbox_mode(ctx).into(),
        "--ephemeral".into(),
        "--skip-git-repo-check".into(),
        "-o".into(),
        LAST_MESSAGE.into(),
    ];
    let login = ctx.credential.as_ref().filter(|(name, _)| name == LOGIN_ENV).map(|(_, text)| text.clone());
    if login.is_some() {
        // Nothing but the plan's own hosts: a refused destination fails the job.
        for setting in ["analytics.enabled=false", "otel.metrics_exporter=\"none\"", "check_for_update_on_startup=false",
                        "cli_auth_credentials_store=\"file\""] {
            argv.extend(["-c".into(), setting.into()]);
        }
        // Plugins sync from github.com and chatgpt.com at start; a refused host fails the job.
        argv.extend(["--disable".into(), "apps".into(), "--disable".into(), "plugins".into()]);
    }
    if let Some(effort) = ctx.effort {
        // Codex has no `max`; its highest documented level is `xhigh`.
        let level = if effort == "max" { "xhigh" } else { effort };
        argv.extend(["-c".into(), format!("model_reasoning_effort=\"{level}\"")]);
    }
    if let Some(model) = ctx.model {
        argv.extend(["-m".into(), model.into()]);
    }
    argv.push(ctx.prompt.to_string());
    Invocation {
        argv,
        env: vec![("CODEX_HOME".into(), "/home/agent/.codex".into())],
        ro_binds: vec![(binary.clone(), binary)],
        destinations: cfg.destinations(),
        report_file: Some(PathBuf::from("last-message.txt")),
        home_dirs: vec![PathBuf::from(".codex")],
        home_files: login.map(|text| (PathBuf::from(AUTH_FILE), text)).into_iter().collect(),
    }
}

#[derive(Default)]
pub struct CodexParser {
    completed_turns: u32,
    failed: bool,
    /// An `error` event not (yet) followed by a completed turn.
    pending_error: Option<String>,
    input_tokens: u64,
    output_tokens: u64,
    unparseable: usize,
}

fn message(v: &Value) -> String {
    v.pointer("/error/message")
        .or_else(|| v.get("message"))
        .and_then(Value::as_str)
        .map(str::to_string)
        .unwrap_or_else(|| "Codex reported an error".into())
}

impl StreamParser for CodexParser {
    fn parse_line(&mut self, line: &str) -> Vec<Item> {
        let line = line.trim();
        if line.is_empty() {
            return vec![];
        }
        let Ok(v) = serde_json::from_str::<Value>(line) else {
            self.unparseable += 1;
            return vec![];
        };
        if self.failed {
            return vec![];
        }
        match v.get("type").and_then(Value::as_str) {
            Some("item.completed") => {
                let item = v.get("item").cloned().unwrap_or(Value::Null);
                let kind = item.get("type").or_else(|| item.get("item_type")).and_then(Value::as_str);
                let text = item.get("text").and_then(Value::as_str).unwrap_or("");
                if matches!(kind, Some("agent_message") | Some("assistant_message")) && !text.trim().is_empty() {
                    vec![Item::Progress(text.to_string()), Item::Report(text.to_string())]
                } else {
                    vec![]
                }
            }
            Some("turn.completed") => {
                self.completed_turns += 1;
                self.pending_error = None;
                self.input_tokens += v.pointer("/usage/input_tokens").and_then(Value::as_u64).unwrap_or(0);
                self.output_tokens += v.pointer("/usage/output_tokens").and_then(Value::as_u64).unwrap_or(0);
                vec![Item::Usage(Usage {
                    source: "client_estimate",
                    input_tokens: Some(self.input_tokens),
                    output_tokens: Some(self.output_tokens),
                    cost_usd: None,
                })]
            }
            Some("turn.failed") => {
                self.failed = true;
                let text = message(&v);
                let (category, retryable) = categorize(&text);
                vec![Item::Failure(Failure::new(category, retryable, text))]
            }
            Some("error") => {
                self.pending_error = Some(message(&v));
                vec![]
            }
            _ => vec![],
        }
    }

    fn finish(&mut self, exit_code: Option<i32>) -> Vec<Item> {
        if self.failed {
            return vec![];
        }
        if let Some(text) = self.pending_error.take() {
            self.failed = true;
            let (category, retryable) = categorize(&text);
            return vec![Item::Failure(Failure::new(category, retryable, text))];
        }
        if self.completed_turns == 0 {
            let mut detail = match exit_code {
                Some(c) => format!("Codex exited with status {c} without completing a turn"),
                None => "Codex was stopped without completing a turn".into(),
            };
            if self.unparseable > 0 {
                detail.push_str(&format!(" ({} unparseable output lines)", self.unparseable));
            }
            return vec![Item::Failure(Failure::new(FailureCategory::AdapterError, false, detail))];
        }
        vec![Item::Result(AgentResult::default())]
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::adapters::tests::{fixture, run};

    #[test]
    fn success_stream() {
        let mut p = CodexParser::default();
        let (items, s) = run(&mut p, &fixture("codex-success.jsonl"), Some(0));
        assert!(s.failure.is_none());
        assert!(s.result.is_some());
        assert!(s.report.unwrap().contains("Fixed"));
        let u = s.usage.unwrap();
        assert_eq!((u.input_tokens, u.output_tokens, u.cost_usd), (Some(24763), Some(122), None));
        assert_eq!(items.iter().filter(|i| matches!(i, Item::Progress(_))).count(), 2);
    }

    #[test]
    fn turn_failed_with_quota_is_rate_limited() {
        let mut p = CodexParser::default();
        let (_, s) = run(&mut p, &fixture("codex-rate-limited.jsonl"), Some(1));
        let f = s.failure.unwrap();
        assert_eq!((f.category, f.retryable), (FailureCategory::RateLimited, true));
        assert!(f.detail.contains("usage limit"));
    }

    #[test]
    fn transient_error_then_success_is_not_a_failure() {
        let mut p = CodexParser::default();
        let lines = r#"{"type":"thread.started","thread_id":"t"}
{"type":"error","message":"stream disconnected before completion; retrying 1/5"}
{"type":"turn.completed","usage":{"input_tokens":10,"cached_input_tokens":0,"output_tokens":2}}"#;
        let (_, s) = run(&mut p, lines, Some(0));
        assert!(s.failure.is_none() && s.result.is_some());
    }

    #[test]
    fn trailing_error_event_is_categorized() {
        let mut p = CodexParser::default();
        let (_, s) = run(&mut p, r#"{"type":"error","message":"401 Unauthorized: invalid api key"}"#, Some(1));
        assert_eq!(s.failure.unwrap().category, FailureCategory::AuthFailed);
    }

    #[test]
    fn no_turn_is_adapter_error() {
        let mut p = CodexParser::default();
        let (_, s) = run(&mut p, "not json", Some(2));
        assert_eq!(s.failure.unwrap().category, FailureCategory::AdapterError);
    }

    #[test]
    fn argv_matches_the_protocol() {
        let cfg = crate::config::Config::parse(crate::config::tests::DOC_EXAMPLE).unwrap().adapters[1].clone();
        let ctx = InvocationContext { prompt: "# Task", max_cost_usd: 3.0, credential: None, memory_hub: None, effort: None, model: None, outer_seatbelt: false };
        let inv = crate::adapters::invocation(&cfg, &ctx);
        assert_eq!(
            inv.argv,
            ["/usr/local/bin/codex", "exec", "--json", "--sandbox", "workspace-write", "--ephemeral",
             "--skip-git-repo-check", "-o", LAST_MESSAGE, "# Task"]
        );
        assert!(inv.env.contains(&("CODEX_HOME".into(), "/home/agent/.codex".into())));
    }

    #[test]
    fn only_inside_seatbelt_does_codex_drop_its_own_sandbox() {
        let cfg = crate::config::Config::parse(crate::config::tests::DOC_EXAMPLE).unwrap().adapters[1].clone();
        let mode = |outer_seatbelt| {
            let ctx = InvocationContext { prompt: "# Task", max_cost_usd: 3.0, credential: None, memory_hub: None, effort: None, model: None, outer_seatbelt };
            let argv = crate::adapters::invocation(&cfg, &ctx).argv;
            let i = argv.iter().position(|a| a == "--sandbox").unwrap();
            argv[i + 1].clone()
        };
        assert_eq!(mode(true), "danger-full-access");
        assert_eq!(mode(false), "workspace-write", "no outer Seatbelt (Linux, or no working sandbox): Codex keeps its own");
    }

    fn auth(account: &str, refresh: &str) -> String {
        serde_json::json!({"auth_mode": "chatgpt", "OPENAI_API_KEY": null, "last_refresh": "2026-12-24T00:00:00Z",
            "tokens": {"id_token": "id-secret", "access_token": "access-secret", "refresh_token": refresh, "account_id": account}}).to_string()
    }

    #[test]
    fn a_chatgpt_login_becomes_a_file_and_never_an_environment_variable() {
        let mut cfg = crate::config::Config::parse(crate::config::tests::DOC_EXAMPLE).unwrap().adapters[1].clone();
        cfg.credential.as_mut().unwrap().env = LOGIN_ENV.into();
        let ctx = InvocationContext { prompt: "# Task", max_cost_usd: 3.0, credential: Some((LOGIN_ENV.into(), auth("acc", "r1"))), memory_hub: None, effort: None, model: None, outer_seatbelt: false };
        let inv = crate::adapters::invocation(&cfg, &ctx);
        assert_eq!(inv.home_files, [(PathBuf::from(AUTH_FILE), auth("acc", "r1"))]);
        assert!(!inv.env.iter().any(|(k, v)| k == LOGIN_ENV || v.contains("secret")));
        assert!(!inv.argv.iter().any(|a| a.contains("secret")));
        assert_eq!(inv.argv.last().unwrap(), "# Task");
    }

    #[test]
    fn a_renewed_login_is_kept_only_for_the_same_account() {
        let old = auth("acc", "r1");
        assert_eq!(renewed(&old, &auth("acc", "r2")), login(&auth("acc", "r2")));
        assert_eq!(renewed(&old, &old), None);
        assert_eq!(renewed(&old, &auth("other", "r2")), None);
        for bad in ["", "{}", "not json", r#"{"tokens":{"access_token":"a"}}"#] {
            assert_eq!(renewed(&old, bad), None);
        }
        assert_eq!(secrets(&old), ["access-secret", "r1", "id-secret"]);
    }

    #[test]
    fn effort_maps_to_reasoning_effort_and_max_becomes_xhigh() {
        let cfg = crate::config::Config::parse(crate::config::tests::DOC_EXAMPLE).unwrap().adapters[1].clone();
        let ctx = InvocationContext { prompt: "# Task", max_cost_usd: 3.0, credential: None, memory_hub: None, effort: Some("max"), model: Some("gpt-test"), outer_seatbelt: false };
        let inv = crate::adapters::invocation(&cfg, &ctx);
        assert_eq!(&inv.argv[9..], ["-c", "model_reasoning_effort=\"xhigh\"", "-m", "gpt-test", "# Task"]);
    }
}
