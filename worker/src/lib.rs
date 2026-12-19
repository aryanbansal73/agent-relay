//! Agent Relay worker supervisor (phase 3).
//!
//! Module ownership while phase 3 is built in parallel:
//! - `sandbox`: Linux namespaces, mounts, limits, the in-sandbox init and the
//!   allowlisting egress proxy.
//! - everything else: worker config, hub client, adapter drivers, supervisor loop.
//! The contract between them is `sandbox::SandboxSpec` / `sandbox::spawn` /
//! `sandbox::Running`, documented in docs/worker-protocol.md.

pub mod adapters;
pub mod config;
pub mod hub;
pub mod launcher;
pub mod local_agent;
pub mod redact;
pub mod sandbox;
pub mod supervisor;
pub mod util;

#[cfg(test)]
mod testutil;
