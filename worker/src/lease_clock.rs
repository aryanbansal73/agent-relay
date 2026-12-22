//! Local lease bookkeeping: when each running lease expires as far as this
//! worker can know, and whether it is lost.
//!
//! A lease is lost once its expiry passes without a successful renewal
//! (transport errors count) or once the hub refuses it. A lost lease stays
//! lost: the hub client refuses to send anything more for it, even if the
//! hub becomes reachable again (docs/pairing-protocol.md, "Disconnects,
//! expiry and reassignment").
//!
//! Expiry is kept as a local monotonic instant. At claim time it is
//! `now + (expires_at - wall clock now)`, so the worker's and the hub's
//! clocks are assumed to agree to within a few seconds (NTP). The lease
//! length is taken from the claim; a successful renewal that was *sent* at
//! `t` extends the expiry to `t + length`, which is never later than what
//! the hub granted (the hub extends from when it processed the renewal).

use std::collections::HashMap;
use std::sync::Mutex;
use std::time::{Duration, Instant};

/// Used when a claim has no usable `expires_at`.
pub const DEFAULT_LEASE: Duration = Duration::from_secs(60);

#[derive(Debug, Clone, Copy)]
struct Entry {
    expires: Instant,
    length: Duration,
    lost: bool,
}

#[derive(Debug, Default)]
pub struct LeaseBook {
    leases: Mutex<HashMap<String, Entry>>,
}

impl LeaseBook {
    fn with<T>(&self, f: impl FnOnce(&mut HashMap<String, Entry>) -> T) -> T {
        let mut g = self.leases.lock().unwrap_or_else(|e| e.into_inner());
        f(&mut g)
    }

    /// Start tracking a lease from its claim's `expires_at`.
    pub fn track(&self, lease_id: &str, expires_at: Option<&str>) {
        let now = Instant::now();
        let length = expires_at
            .and_then(crate::util::parse_time)
            .map(|t| Duration::from_secs((t - crate::util::now_unix()).max(0) as u64))
            .unwrap_or(DEFAULT_LEASE);
        self.with(|m| {
            m.insert(lease_id.to_string(), Entry { expires: now + length, length, lost: false });
        });
    }

    pub fn forget(&self, lease_id: &str) {
        self.with(|m| {
            m.remove(lease_id);
        });
    }

    /// A renewal sent at `sent` was accepted.
    pub fn renewed(&self, lease_id: &str, sent: Instant) {
        self.with(|m| {
            if let Some(e) = m.get_mut(lease_id) {
                if !e.lost && sent < e.expires {
                    e.expires = e.expires.max(sent + e.length);
                }
            }
        });
    }

    /// The hub refused the lease, or it was given up: never send for it again.
    pub fn mark_lost(&self, lease_id: &str) {
        self.with(|m| {
            if let Some(e) = m.get_mut(lease_id) {
                e.lost = true;
            }
        });
    }

    /// Whether the lease is lost (expired locally or refused). Untracked
    /// leases are never lost here; the hub decides for them.
    pub fn is_lost(&self, lease_id: &str) -> bool {
        self.with(|m| match m.get_mut(lease_id) {
            Some(e) => {
                if !e.lost && Instant::now() >= e.expires {
                    e.lost = true;
                }
                e.lost
            }
            None => false,
        })
    }

    /// Time left before the lease expires locally (None when untracked).
    pub fn remaining(&self, lease_id: &str) -> Option<Duration> {
        self.with(|m| m.get(lease_id).map(|e| if e.lost { Duration::ZERO } else { e.expires.saturating_duration_since(Instant::now()) }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn expiry_renewal_and_loss_are_sticky() {
        let book = LeaseBook::default();
        assert!(!book.is_lost("x"), "untracked leases are the hub's business");
        let soon = crate::util::unix_to_rfc3339(crate::util::now_unix() + 2).unwrap();
        book.track("l1", Some(&soon));
        assert!(!book.is_lost("l1"));
        let left = book.remaining("l1").unwrap();
        assert!(left <= Duration::from_secs(2) && left > Duration::from_millis(500), "{left:?}");
        // A renewal extends from when it was sent.
        book.renewed("l1", Instant::now());
        assert!(book.remaining("l1").unwrap() > Duration::from_millis(1500));
        // A renewal sent after expiry cannot revive the lease.
        let mut book2 = LeaseBook::default();
        book2.track("l2", Some(&crate::util::unix_to_rfc3339(crate::util::now_unix() - 1).unwrap()));
        assert!(book2.is_lost("l2"));
        book2.renewed("l2", Instant::now());
        assert!(book2.is_lost("l2"));
        book2 = LeaseBook::default();
        book2.track("l3", None);
        assert!(book2.remaining("l3").unwrap() > Duration::from_secs(50));
        book2.mark_lost("l3");
        assert!(book2.is_lost("l3"));
        book2.renewed("l3", Instant::now());
        assert!(book2.is_lost("l3"), "lost stays lost");
        assert_eq!(book2.remaining("l3"), Some(Duration::ZERO));
        book2.forget("l3");
        assert_eq!(book2.remaining("l3"), None);
    }
}
