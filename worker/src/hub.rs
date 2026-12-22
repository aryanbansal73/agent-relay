//! Blocking hub client (heartbeat, claim, lease events, artifacts).
//!
//! The client never takes a proxy from the environment. With an `http://` hub
//! URL (loopback, phase 3) it sends the worker bearer token; with `https://`
//! it uses mutual TLS with the device certificate (phase 4, see `tls.rs`). A 409 saying the lease is no longer active or has expired
//! becomes [`HubError::LeaseGone`]: the supervisor stops the job and sends
//! nothing more for it.

use crate::lease_clock::LeaseBook;
use serde::Deserialize;
use serde_json::{json, Map, Value};
use std::io::Read;
use std::sync::{Arc, RwLock};
use std::time::Duration;

#[derive(Debug)]
pub enum HubError {
    /// The lease is no longer active or has expired. Stop the job.
    LeaseGone(String),
    /// Any other non-2xx answer.
    Status(u16, String),
    /// Connection, timeout or malformed body.
    Transport(String),
}

impl std::fmt::Display for HubError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            HubError::LeaseGone(d) => write!(f, "lease gone: {d}"),
            HubError::Status(c, d) => write!(f, "hub answered {c}: {d}"),
            HubError::Transport(d) => write!(f, "hub unreachable: {d}"),
        }
    }
}

impl std::error::Error for HubError {}

/// A lease as returned by `POST /v1/leases/claim`. Unknown fields are kept
/// out on purpose; `task` and `plan` stay raw for job.json.
#[derive(Debug, Clone, Deserialize)]
pub struct Claim {
    pub lease_id: String,
    pub attempt_id: String,
    pub task_id: String,
    pub task: Value,
    pub plan: Value,
    #[serde(default)]
    pub expires_at: Option<String>,
    #[serde(default)]
    pub memory_token: Option<String>,
    /// W3C trace context assigned by the hub at submission.
    #[serde(default)]
    pub trace_id: Option<String>,
    #[serde(default)]
    pub traceparent: Option<String>,
    /// Effort level for this attempt, from the approved plan's effort ladder.
    #[serde(default)]
    pub effort: Option<String>,
    /// Model chosen by the owner's routing profile for this adapter.
    #[serde(default)]
    pub model: Option<String>,
}

/// Effort levels the hub may send. Anything else is dropped, never passed to a CLI.
pub const EFFORT_LEVELS: [&str; 5] = ["low", "medium", "high", "xhigh", "max"];

impl Claim {
    /// The effort level, only if it is one of the known levels.
    pub fn valid_effort(&self) -> Option<&str> {
        self.effort.as_deref().filter(|e| EFFORT_LEVELS.contains(e))
    }

    /// The model name, only if it is a short name of letters, digits and `. _ : / -`
    /// that does not start with `-`, so it can never be read as a flag.
    pub fn valid_model(&self) -> Option<&str> {
        self.model.as_deref().filter(|m| {
            !m.is_empty() && m.len() <= 64 && m.as_bytes()[0].is_ascii_alphanumeric()
                && m.bytes().all(|b| b.is_ascii_alphanumeric() || b".-_:/".contains(&b))
        })
    }

    /// The trace id to put on events, only if it is a well-formed 32 hex id.
    pub fn valid_trace_id(&self) -> Option<&str> {
        self.trace_id.as_deref().filter(|t| is_trace_id(t))
    }

    /// The `traceparent` for the agent environment, only if well formed
    /// (`00-<32 hex>-<16 hex>-01`); anything else is dropped, never passed on.
    pub fn valid_traceparent(&self) -> Option<&str> {
        let tp = self.traceparent.as_deref()?;
        let parts: Vec<&str> = tp.split('-').collect();
        let hex = |s: &str, n: usize| s.len() == n && s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'));
        (parts.len() == 4 && parts[0] == "00" && hex(parts[1], 32) && hex(parts[2], 16) && hex(parts[3], 2)).then_some(tp)
    }
}

fn is_trace_id(t: &str) -> bool {
    t.len() == 32 && t.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ArtifactRef {
    pub digest: String,
    pub bytes: u64,
}

/// How requests reach the hub: plain HTTP with the worker bearer token
/// (phase 3, loopback), or mutual TLS with the device certificate (phase 4,
/// `https://` hub URLs). Cloning shares the agent, so a renewed certificate
/// reaches every clone (the memory forwarder holds one).
#[derive(Clone)]
pub struct Transport {
    agent: Arc<RwLock<ureq::Agent>>,
    base: String,
    /// `Bearer <worker token>` in HTTP mode; None with mutual TLS.
    auth: Option<String>,
}

/// A raw hub answer, for the memory forwarder.
#[derive(Debug)]
pub struct RawResponse {
    pub status: u16,
    pub body: Vec<u8>,
}

fn agent_builder() -> ureq::AgentBuilder {
    ureq::AgentBuilder::new()
        .try_proxy_from_env(false)
        .redirects(0)
        .timeout_connect(Duration::from_secs(5))
        .timeout(Duration::from_secs(30))
}

impl Transport {
    pub fn bearer(base_url: &str, token: &str) -> Self {
        Self {
            agent: Arc::new(RwLock::new(agent_builder().build())),
            base: base_url.trim_end_matches('/').to_string(),
            auth: Some(format!("Bearer {token}")),
        }
    }

    pub fn tls(base_url: &str, tls: rustls::ClientConfig) -> Self {
        Self {
            agent: Arc::new(RwLock::new(agent_builder().tls_config(Arc::new(tls)).build())),
            base: base_url.trim_end_matches('/').to_string(),
            auth: None,
        }
    }

    pub fn is_mtls(&self) -> bool {
        self.auth.is_none()
    }

    /// Use a new TLS configuration (a renewed certificate) from now on.
    pub fn set_tls(&self, tls: rustls::ClientConfig) {
        let agent = agent_builder().tls_config(Arc::new(tls)).build();
        *self.agent.write().unwrap_or_else(|e| e.into_inner()) = agent;
    }

    fn agent(&self) -> ureq::Agent {
        self.agent.read().unwrap_or_else(|e| e.into_inner()).clone()
    }

    fn request(&self, method: &str, path: &str, timeout: Option<Duration>) -> ureq::Request {
        let mut r = self.agent().request(method, &format!("{}{}", self.base, path));
        if let Some(auth) = &self.auth {
            r = r.set("Authorization", auth);
        }
        if let Some(t) = timeout {
            r = r.timeout(t);
        }
        r
    }

    pub fn post_json(&self, path: &str, body: &Value, timeout: Option<Duration>) -> Result<Value, HubError> {
        let text = serde_json::to_string(body).map_err(|e| HubError::Transport(e.to_string()))?;
        let response = self.request("POST", path, timeout).set("Content-Type", "application/json").send_string(&text);
        answer(response)
    }

    pub fn get_json(&self, path: &str) -> Result<Value, HubError> {
        answer(self.request("GET", path, None).call())
    }

    /// Forward a memory request as is: `authorization` is the agent's lease
    /// token. The hub's status and body (at most `max_body` bytes) come back
    /// unchanged; only transport failures are errors.
    pub fn forward(&self, path: &str, authorization: &str, body: &[u8], max_body: usize, timeout: Duration)
        -> Result<RawResponse, String> {
        let r = self
            .request("POST", path, Some(timeout))
            .set("Authorization", authorization)
            .set("Content-Type", "application/json")
            .send_bytes(body);
        let response = match r {
            Ok(r) => r,
            Err(ureq::Error::Status(_, r)) => r,
            Err(ureq::Error::Transport(t)) => return Err(format!("{}", t.kind())),
        };
        let status = response.status();
        let mut out = Vec::new();
        response
            .into_reader()
            .take(max_body as u64 + 1)
            .read_to_end(&mut out)
            .map_err(|e| format!("reading the hub's answer failed: {}", e.kind()))?;
        if out.len() > max_body {
            return Err("the hub's answer is too large".into());
        }
        Ok(RawResponse { status, body: out })
    }
}

fn answer(response: Result<ureq::Response, ureq::Error>) -> Result<Value, HubError> {
    match response {
        Ok(r) => {
            let body = r.into_string().map_err(|e| HubError::Transport(e.to_string()))?;
            serde_json::from_str(&body).map_err(|e| HubError::Transport(format!("bad JSON from hub: {e}")))
        }
        Err(ureq::Error::Status(code, r)) => {
            let body = r.into_string().unwrap_or_default();
            let detail = serde_json::from_str::<Value>(&body)
                .ok()
                .and_then(|v| v.get("detail").map(|d| d.as_str().map(str::to_string).unwrap_or_else(|| d.to_string())))
                .unwrap_or(body);
            let detail = crate::util::truncate_chars(&detail, 300);
            if is_lease_gone(code, &detail) {
                Err(HubError::LeaseGone(detail))
            } else {
                Err(HubError::Status(code, detail))
            }
        }
        Err(e) => Err(HubError::Transport(e.to_string())),
    }
}

pub struct Hub {
    pub transport: Transport,
    /// Local lease expiry; a lost lease gets nothing more sent for it.
    pub leases: Arc<LeaseBook>,
}

/// See [`Hub::device_refusal`]. Plain bearer-token workers keep their phase 3 behavior.
pub fn device_refusal(mtls: bool, result: Result<Value, HubError>) -> Result<Value, HubError> {
    match result {
        Err(HubError::Status(403, detail)) if mtls => {
            Err(HubError::LeaseGone(format!("the hub refused this device: {detail}")))
        }
        other => other,
    }
}

pub fn is_lease_gone(status: u16, detail: &str) -> bool {
    let d = detail.to_ascii_lowercase();
    status == 409 && (d.contains("lease no longer active") || d.contains("lease expired"))
}

impl Hub {
    /// HTTP with the worker bearer token (phase 3).
    pub fn new(base_url: &str, token: &str) -> Self {
        Self::with_transport(Transport::bearer(base_url, token))
    }

    pub fn with_transport(transport: Transport) -> Self {
        Self { transport, leases: Arc::default() }
    }

    fn post(&self, path: &str, body: &Value) -> Result<Value, HubError> {
        self.transport.post_json(path, body, None)
    }

    /// Refuse locally when the lease is lost, and bound the request so it
    /// returns by the lease's local expiry.
    fn lease_guard(&self, lease_id: &str) -> Result<Option<Duration>, HubError> {
        if self.leases.is_lost(lease_id) {
            return Err(HubError::LeaseGone("lease lost on this worker (not renewed before it expired)".into()));
        }
        Ok(self.leases.remaining(lease_id).map(|r| r.clamp(Duration::from_secs(1), Duration::from_secs(30))))
    }

    fn note(&self, lease_id: &str, result: &Result<Value, HubError>) {
        if let Err(HubError::LeaseGone(_)) = result {
            self.leases.mark_lost(lease_id);
        }
    }

    /// Over mutual TLS a 403 on a lease request means the hub no longer accepts this device for
    /// the lease (revoked or expired certificate, or a lease it did not issue to it): the lease
    /// is gone, and the supervisor must stop the sandbox now rather than when the lease times out.
    fn device_refusal(&self, result: Result<Value, HubError>) -> Result<Value, HubError> {
        device_refusal(self.transport.is_mtls(), result)
    }

    /// `POST /v1/workers/heartbeat`. Returns the hub's answer (`accepted`, `limits`).
    pub fn heartbeat(&self, body: &Value) -> Result<Value, HubError> {
        self.post("/v1/workers/heartbeat", body)
    }

    /// `POST /v1/leases/claim`. None when nothing is queued for this worker.
    pub fn claim(&self, worker_id: &str) -> Result<Option<Claim>, HubError> {
        let v = self.post("/v1/leases/claim", &json!({ "worker_id": worker_id }))?;
        if v.is_null() {
            return Ok(None);
        }
        serde_json::from_value(v).map(Some).map_err(|e| HubError::Transport(format!("bad claim: {e}")))
    }

    /// `POST /v1/leases/{lease_id}/events`.
    pub fn event(&self, lease_id: &str, body: &Value) -> Result<Value, HubError> {
        if !crate::util::is_safe_id(lease_id) {
            return Err(HubError::Transport("unsafe lease id".into()));
        }
        let timeout = self.lease_guard(lease_id)?;
        let sent = std::time::Instant::now();
        let result = self.device_refusal(self.transport.post_json(&format!("/v1/leases/{lease_id}/events"), body, timeout));
        self.note(lease_id, &result);
        if result.is_ok() && body.get("type").and_then(Value::as_str) == Some("renew") {
            self.leases.renewed(lease_id, sent);
        }
        result
    }

    /// `POST /v1/leases/{lease_id}/artifacts`. Checks the returned digest.
    pub fn artifact(&self, lease_id: &str, kind: &str, content: &str) -> Result<ArtifactRef, HubError> {
        if !crate::util::is_safe_id(lease_id) {
            return Err(HubError::Transport("unsafe lease id".into()));
        }
        let timeout = self.lease_guard(lease_id)?;
        let result = self.device_refusal(self.transport.post_json(
            &format!("/v1/leases/{lease_id}/artifacts"),
            &json!({ "kind": kind, "content": content }),
            timeout,
        ));
        self.note(lease_id, &result);
        let v = result?;
        let digest = v.get("digest").and_then(Value::as_str).unwrap_or("").to_string();
        let expected = crate::util::sha256_digest(content.as_bytes());
        if digest != expected {
            return Err(HubError::Transport(format!("artifact digest mismatch: hub said {digest:?}")));
        }
        let bytes = v.get("bytes").and_then(Value::as_u64).unwrap_or(content.len() as u64);
        Ok(ArtifactRef { digest, bytes })
    }
}

/// Builds lease events with a monotonic `seq` (starting at 1) per lease.
pub struct LeaseEvents {
    pub lease_id: String,
    pub attempt_id: String,
    next_seq: u64,
    trace_id: Option<String>,
}

impl LeaseEvents {
    pub fn new(lease_id: &str, attempt_id: &str) -> Self {
        Self { lease_id: lease_id.into(), attempt_id: attempt_id.into(), next_seq: 1, trace_id: None }
    }

    /// Send `trace_id` on every event built from here on (ignored unless 32 lowercase hex).
    pub fn with_trace(mut self, trace_id: Option<&str>) -> Self {
        self.trace_id = trace_id.filter(|t| is_trace_id(t)).map(String::from);
        self
    }

    /// A new event body of `kind` with the common fields filled in.
    pub fn next(&mut self, kind: &str) -> Map<String, Value> {
        let seq = self.next_seq;
        self.next_seq += 1;
        let mut m = Map::new();
        m.insert("schema_version".into(), json!(1));
        m.insert("lease_id".into(), json!(self.lease_id));
        m.insert("attempt_id".into(), json!(self.attempt_id));
        m.insert("seq".into(), json!(seq));
        m.insert("sent_at".into(), json!(crate::util::now_rfc3339()));
        if let Some(t) = &self.trace_id {
            m.insert("trace_id".into(), json!(t));
        }
        m.insert("type".into(), json!(kind));
        m
    }
}

/// Send one event, retrying transport errors with the identical body (the
/// hub accepts an identical repeat of a seq). LeaseGone and other statuses
/// are returned at once.
pub fn send_event(hub: &Hub, lease_id: &str, body: &Value, attempts: u32) -> Result<Value, HubError> {
    let mut last = HubError::Transport("not sent".into());
    for i in 0..attempts.max(1) {
        match hub.event(lease_id, body) {
            Ok(v) => return Ok(v),
            Err(HubError::Transport(e)) => {
                last = HubError::Transport(e);
                if i + 1 < attempts {
                    std::thread::sleep(Duration::from_millis(500 * (i as u64 + 1)));
                }
            }
            Err(e) => return Err(e),
        }
    }
    Err(last)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_403_on_a_lease_over_mutual_tls_ends_the_lease() {
        let refused = || Err(HubError::Status(403, "Device certificate revoked".into()));
        assert!(matches!(device_refusal(true, refused()), Err(HubError::LeaseGone(d)) if d.contains("revoked")));
        assert!(matches!(device_refusal(false, refused()), Err(HubError::Status(403, _))));
        assert!(matches!(device_refusal(true, Err(HubError::Status(409, "x".into()))), Err(HubError::Status(409, _))));
        assert!(matches!(device_refusal(true, Err(HubError::Transport("x".into()))), Err(HubError::Transport(_))));
        assert!(device_refusal(true, Ok(json!({}))).is_ok());
    }

    #[test]
    fn lease_gone_matches_both_hub_messages() {
        assert!(is_lease_gone(409, "Lease no longer active"));
        assert!(is_lease_gone(409, "Lease expired"));
        assert!(!is_lease_gone(409, "Event sequence must increase"));
        assert!(!is_lease_gone(403, "Lease expired"));
    }

    #[test]
    fn events_have_monotonic_seq_from_one() {
        let mut e = LeaseEvents::new("l1", "a1");
        let first = e.next("renew");
        let second = e.next("progress");
        assert_eq!(first["seq"], 1);
        assert_eq!(second["seq"], 2);
        assert_eq!(first["schema_version"], 1);
        assert_eq!(second["type"], "progress");
        assert!(first.get("trace_id").is_none());
    }

    #[test]
    fn events_carry_a_valid_trace_id_on_every_event() {
        let id = "0123456789abcdef0123456789abcdef";
        let mut e = LeaseEvents::new("l1", "a1").with_trace(Some(id));
        assert_eq!(e.next("renew")["trace_id"], id);
        assert_eq!(e.next("result")["trace_id"], id);
        let mut bad = LeaseEvents::new("l1", "a1").with_trace(Some("../etc"));
        assert!(bad.next("renew").get("trace_id").is_none());
    }

    fn claim_with(trace_id: Option<&str>, traceparent: Option<&str>) -> Claim {
        serde_json::from_value(json!({
            "lease_id": "l", "attempt_id": "a", "task_id": "t", "task": {}, "plan": {},
            "trace_id": trace_id, "traceparent": traceparent,
        })).unwrap()
    }

    #[test]
    fn claim_trace_fields_are_validated() {
        let tp = "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01";
        let c = claim_with(Some("0123456789abcdef0123456789abcdef"), Some(tp));
        assert_eq!(c.valid_trace_id(), Some("0123456789abcdef0123456789abcdef"));
        assert_eq!(c.valid_traceparent(), Some(tp));
        let c = claim_with(Some("XYZ"), Some("00-abc-def-01\nX=1"));
        assert_eq!(c.valid_trace_id(), None);
        assert_eq!(c.valid_traceparent(), None);
        assert_eq!(claim_with(None, None).valid_traceparent(), None);
    }
}

#[cfg(test)]
mod routing_field_tests {
    use super::Claim;

    fn claim(effort: &str, model: &str) -> Claim {
        serde_json::from_value(serde_json::json!({
            "lease_id": "l", "attempt_id": "a", "task_id": "t", "task": {}, "plan": {},
            "effort": effort, "model": model,
        })).unwrap()
    }

    #[test]
    fn only_known_effort_levels_and_safe_model_names_pass() {
        assert_eq!(claim("high", "claude-opus-5-5").valid_effort(), Some("high"));
        assert_eq!(claim("high", "claude-opus-5-5").valid_model(), Some("claude-opus-5-5"));
        assert_eq!(claim("ultra; rm", "x").valid_effort(), None);
        assert_eq!(claim("low", "--dangerously-skip-permissions").valid_model(), None);
        assert_eq!(claim("low", "a b").valid_model(), None);
        assert_eq!(claim("low", &"m".repeat(65)).valid_model(), None);
    }
}
