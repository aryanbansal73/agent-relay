//! Agent Relay worker supervisor (phase 3).
//!
//! Module ownership while phase 3 is built in parallel:
//! - `sandbox`: Linux namespaces, mounts, limits, the in-sandbox init and the
//!   allowlisting egress proxy.
//! - everything else: worker config, hub client, adapter drivers, supervisor loop.
//! - phase 4 (pairing two machines): `identity`, `tls`, `der`, `enroll`,
//!   `renew`, `lease_clock` and `memory_forward`.
//!
//! The contract between them is `sandbox::SandboxSpec` / `sandbox::spawn` /
//! `sandbox::Running`, documented in docs/worker-protocol.md.

pub mod adapters;
pub mod config;
pub mod der;
pub mod enroll;
pub mod hub;
pub mod identity;
pub mod launcher;
pub mod lease_clock;
pub mod local_agent;
pub mod login;
pub mod memory_forward;
pub mod redact;
pub mod renew;
pub mod sandbox;
pub mod session;
pub mod steering;
pub mod supervisor;
pub mod tls;
pub mod util;

#[cfg(test)]
mod pairing_tests;
#[cfg(test)]
mod testpki;
#[cfg(test)]
mod testutil;
