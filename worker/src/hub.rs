//! Blocking hub client (heartbeat, claim, lease events, artifacts).
//!
//! The hub is on loopback in phase 3, so the client never takes a proxy from
//! the environment. A 409 saying the lease is no longer active or has expired
//! becomes [`HubError::LeaseGone`]: the supervisor stops the job and sends
//! nothing more for it.

use serde::Deserialize;
use serde_json::{json, Map, Value};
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
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ArtifactRef {
    pub digest: String,
    pub bytes: u64,
}

pub struct Hub {
    agent: ureq::Agent,
    base: String,
    auth: String,
}

pub fn is_lease_gone(status: u16, detail: &str) -> bool {
    let d = detail.to_ascii_lowercase();
    status == 409 && (d.contains("lease no longer active") || d.contains("lease expired"))
}

impl Hub {
    pub fn new(base_url: &str, token: &str) -> Self {
        let agent = ureq::AgentBuilder::new()
            .try_proxy_from_env(false)
            .redirects(0)
            .timeout_connect(Duration::from_secs(5))
            .timeout(Duration::from_secs(30))
            .build();
        Self { agent, base: base_url.trim_end_matches('/').to_string(), auth: format!("Bearer {token}") }
    }

    fn post(&self, path: &str, body: &Value) -> Result<Value, HubError> {
        let url = format!("{}{}", self.base, path);
        let text = serde_json::to_string(body).map_err(|e| HubError::Transport(e.to_string()))?;
        let response = self
            .agent
            .post(&url)
            .set("Authorization", &self.auth)
            .set("Content-Type", "application/json")
            .send_string(&text);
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
        self.post(&format!("/v1/leases/{lease_id}/events"), body)
    }

    /// `POST /v1/leases/{lease_id}/artifacts`. Checks the returned digest.
    pub fn artifact(&self, lease_id: &str, kind: &str, content: &str) -> Result<ArtifactRef, HubError> {
        if !crate::util::is_safe_id(lease_id) {
            return Err(HubError::Transport("unsafe lease id".into()));
        }
        let v = self.post(&format!("/v1/leases/{lease_id}/artifacts"), &json!({ "kind": kind, "content": content }))?;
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
}

impl LeaseEvents {
    pub fn new(lease_id: &str, attempt_id: &str) -> Self {
        Self { lease_id: lease_id.into(), attempt_id: attempt_id.into(), next_seq: 1 }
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
    }
}
