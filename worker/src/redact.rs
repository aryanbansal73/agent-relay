//! Remove secret values (credentials, worker token, memory token) from any
//! text the supervisor reports: events, artifacts and log lines.

use std::sync::{Arc, RwLock};

pub const MARK: &str = "[REDACTED]";

/// A shared, growable set of secrets. Cloning shares the same set, so a
/// credential read at job time is redacted everywhere at once.
#[derive(Clone, Default)]
pub struct Redactor {
    secrets: Arc<RwLock<Vec<String>>>,
}

impl Redactor {
    pub fn new() -> Self {
        Self::default()
    }

    /// Add a secret. Surrounding whitespace is ignored (files often end in a
    /// newline); empty values are skipped.
    pub fn add(&self, secret: &str) {
        let secret = secret.trim();
        if secret.is_empty() {
            return;
        }
        let mut list = self.secrets.write().unwrap_or_else(|e| e.into_inner());
        if !list.iter().any(|s| s == secret) {
            list.push(secret.to_string());
            // Longest first so a secret containing another is removed whole.
            list.sort_by_key(|s| std::cmp::Reverse(s.len()));
        }
    }

    pub fn redact(&self, text: &str) -> String {
        let list = self.secrets.read().unwrap_or_else(|e| e.into_inner());
        let mut out = text.to_string();
        for secret in list.iter() {
            if out.contains(secret.as_str()) {
                out = out.replace(secret.as_str(), MARK);
            }
        }
        out
    }

    /// Redact, then truncate to at most `max` characters.
    pub fn redact_truncate(&self, text: &str, max: usize) -> String {
        crate::util::truncate_chars(&self.redact(text), max)
    }

    pub fn contains_secret(&self, text: &str) -> bool {
        let list = self.secrets.read().unwrap_or_else(|e| e.into_inner());
        list.iter().any(|s| text.contains(s.as_str()))
    }
}

/// Log a line to stderr with secrets removed.
pub fn log(redactor: &Redactor, message: &str) {
    eprintln!("relay-worker: {}", redactor.redact(message));
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn redacts_every_occurrence_and_overlaps() {
        let r = Redactor::new();
        r.add("sk-ant-abc123\n");
        r.add("tok");
        r.add("sk-ant-abc123-extended");
        r.add("   ");
        let text = "key=sk-ant-abc123 again sk-ant-abc123-extended and tok";
        let out = r.redact(text);
        assert_eq!(out, "key=[REDACTED] again [REDACTED] and [REDACTED]");
        assert!(!r.contains_secret(&out));
        assert!(r.contains_secret(text));
    }

    #[test]
    fn shared_clones_see_new_secrets() {
        let r = Redactor::new();
        let other = r.clone();
        r.add("lease.signature");
        assert_eq!(other.redact("Bearer lease.signature"), "Bearer [REDACTED]");
    }

    #[test]
    fn redact_then_truncate_on_char_boundary() {
        let r = Redactor::new();
        r.add("SECRET");
        let out = r.redact_truncate("ééé SECRET ééé", 6);
        assert_eq!(out, "ééé [R");
        assert_eq!(r.redact_truncate("ab", 500), "ab");
    }
}
