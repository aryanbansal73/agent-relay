//! Device certificate renewal over mutual TLS (docs/pairing-protocol.md,
//! "Renewal and revocation").
//!
//! Before each heartbeat the supervisor asks [`Renewer::maybe_renew`]. When
//! less than a third of the certificate's lifetime remains it makes a new key
//! (`key.pem.next`, mode 0600) and CSR, sends `POST /v1/devices/renew`
//! `{"csr_pem"}` with the current certificate, checks the answer (same CA,
//! chains to it as a client certificate, the new key, CN = worker_id), swaps
//! the pair in and switches the hub client to it. On any failure the old pair
//! stays, the half-made key is removed and the next try waits a minute.

use crate::hub::Transport;
use crate::identity::{self, Identity, IdentityPaths};
use serde_json::{json, Value};
use std::sync::Mutex;
use std::time::{Duration, Instant};

pub const RETRY_AFTER: Duration = Duration::from_secs(60);

#[derive(Debug)]
struct State {
    not_before: i64,
    not_after: i64,
    next_try: Option<Instant>,
}

#[derive(Debug)]
pub struct Renewer {
    paths: IdentityPaths,
    worker_id: String,
    ca_der: Vec<u8>,
    state: Mutex<State>,
}

#[derive(Debug, PartialEq, Eq)]
pub enum Outcome {
    NotDue,
    /// Waiting after a failed try.
    Backoff,
    Renewed { not_after: i64 },
}

impl Renewer {
    pub fn new(paths: IdentityPaths, worker_id: &str, identity: &Identity) -> Self {
        Self {
            paths,
            worker_id: worker_id.to_string(),
            ca_der: identity.ca.as_ref().to_vec(),
            state: Mutex::new(State { not_before: identity.not_before, not_after: identity.not_after, next_try: None }),
        }
    }

    pub fn not_after(&self) -> i64 {
        self.state.lock().unwrap_or_else(|e| e.into_inner()).not_after
    }

    /// Renew when due. Errors never contain key material.
    pub fn maybe_renew(&self, transport: &Transport, now: i64) -> Result<Outcome, String> {
        let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
        if !identity::renewal_due(st.not_before, st.not_after, now) {
            return Ok(Outcome::NotDue);
        }
        if st.next_try.is_some_and(|t| Instant::now() < t) {
            return Ok(Outcome::Backoff);
        }
        if now >= st.not_after {
            st.next_try = Some(Instant::now() + RETRY_AFTER);
            return Err("the device certificate has expired; the hub will refuse it. Enroll again with a new pairing code".into());
        }
        match self.renew(transport) {
            Ok(id) => {
                *st = State { not_before: id.not_before, not_after: id.not_after, next_try: None };
                Ok(Outcome::Renewed { not_after: id.not_after })
            }
            Err(e) => {
                let _ = std::fs::remove_file(&self.paths.key_next);
                st.next_try = Some(Instant::now() + RETRY_AFTER);
                Err(format!("certificate renewal failed, keeping the current certificate: {e}"))
            }
        }
    }

    fn renew(&self, transport: &Transport) -> Result<Identity, String> {
        let _ = std::fs::remove_file(&self.paths.key_next);
        let csr = identity::generate_key_and_csr(&self.paths.key_next, &self.worker_id)?;
        let spki = crate::der::csr_spki(&identity::csr_der(&csr)?)?.to_vec();
        let answer = transport.post_json("/v1/devices/renew", &json!({ "csr_pem": csr }), None).map_err(|e| e.to_string())?;
        let cert_pem = answer.get("certificate_pem").and_then(Value::as_str).ok_or("the hub's answer has no certificate_pem")?;
        let ca_pem = answer.get("ca_pem").and_then(Value::as_str).ok_or("the hub's answer has no ca_pem")?;
        let ca = identity::cert_from_pem(ca_pem)?;
        if ca.as_ref() != self.ca_der.as_slice() {
            return Err("the hub answered with a different CA; re-enroll to change the hub CA".into());
        }
        let cert = identity::cert_from_pem(cert_pem)?;
        identity::check_issued(&cert, &ca, &spki, &self.worker_id)?;
        identity::install_renewed(&self.paths, cert_pem)?;
        let id = Identity::load(&self.paths, &self.worker_id)?;
        transport.set_tls(id.client_config()?);
        Ok(id)
    }
}
