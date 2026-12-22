//! Codex (`kind: codex`), `codex exec --json`.

use super::{categorize, AgentResult, Failure, FailureCategory, Invocation, InvocationContext, Item, StreamParser, Usage};
use crate::config::AdapterConfig;
use serde_json::Value;
use std::path::PathBuf;

/// Inside the sandbox. /job is read-only, so the last message goes to $HOME.
pub const LAST_MESSAGE: &str = "/home/agent/last-message.txt";

pub fn invocation(cfg: &AdapterConfig, ctx: &InvocationContext) -> Invocation {
    let binary = cfg.binary.clone().unwrap_or_default();
    let mut argv = vec![
        binary.to_string_lossy().into_owned(),
        "exec".into(),
        "--json".into(),
        "--sandbox".into(),
        "workspace-write".into(),
        "--ephemeral".into(),
        "--skip-git-repo-check".into(),
        "-o".into(),
        LAST_MESSAGE.into(),
    ];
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
        let ctx = InvocationContext { prompt: "# Task", max_cost_usd: 3.0, credential: None, memory_hub: None, effort: None, model: None };
        let inv = crate::adapters::invocation(&cfg, &ctx);
        assert_eq!(
            inv.argv,
            ["/usr/local/bin/codex", "exec", "--json", "--sandbox", "workspace-write", "--ephemeral",
             "--skip-git-repo-check", "-o", LAST_MESSAGE, "# Task"]
        );
        assert!(inv.env.contains(&("CODEX_HOME".into(), "/home/agent/.codex".into())));
    }

    #[test]
    fn effort_maps_to_reasoning_effort_and_max_becomes_xhigh() {
        let cfg = crate::config::Config::parse(crate::config::tests::DOC_EXAMPLE).unwrap().adapters[1].clone();
        let ctx = InvocationContext { prompt: "# Task", max_cost_usd: 3.0, credential: None, memory_hub: None, effort: Some("max"), model: Some("gpt-test") };
        let inv = crate::adapters::invocation(&cfg, &ctx);
        assert_eq!(&inv.argv[9..], ["-c", "model_reasoning_effort=\"xhigh\"", "-m", "gpt-test", "# Task"]);
    }
}
