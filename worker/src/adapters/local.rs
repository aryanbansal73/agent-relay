//! Local model (`kind: local`): `relay-worker local-agent` runs inside the
//! sandbox and talks to a loopback OpenAI-compatible endpoint through the
//! egress proxy. It speaks relay-jsonl.

use super::{Invocation, InvocationContext, Probe};
use crate::config::AdapterConfig;
use crate::sandbox::Destination;
use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
use std::time::Duration;

/// The init binary is mounted at this path inside the sandbox; it is this
/// same `relay-worker` executable.
pub const INIT_INSIDE: &str = "/.relay/init";

pub fn invocation(cfg: &AdapterConfig, _ctx: &InvocationContext) -> Invocation {
    Invocation {
        argv: vec![INIT_INSIDE.into(), "local-agent".into()],
        env: vec![],
        ro_binds: vec![],
        destinations: cfg.destinations(),
        report_file: None,
        home_dirs: vec![],
        home_files: vec![],
    }
}

/// Ready when the endpoint accepts a TCP connection; version is the worker's own.
pub fn probe(cfg: &AdapterConfig) -> Probe {
    let version = env!("CARGO_PKG_VERSION").to_string();
    let Some(dest) = cfg.endpoint.as_deref().and_then(|e| Destination::parse(e).ok()) else {
        return Probe { version, disabled: Some("no endpoint configured".into()) };
    };
    let addrs: Vec<SocketAddr> = (dest.host.as_str(), dest.port).to_socket_addrs().map(|a| a.collect()).unwrap_or_default();
    let reachable = addrs
        .iter()
        .filter(|a| a.ip().is_loopback())
        .any(|a| TcpStream::connect_timeout(a, Duration::from_secs(1)).is_ok());
    let disabled = (!reachable).then(|| format!("model endpoint {dest} is not reachable"));
    Probe { version, disabled }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn local_runs_the_init_binary_and_only_reaches_its_endpoint() {
        let cfg = crate::config::Config::parse(crate::config::tests::DOC_EXAMPLE).unwrap().adapters[2].clone();
        let ctx = InvocationContext { prompt: "", max_cost_usd: 0.0, credential: None, memory_hub: None, effort: None, model: None, outer_seatbelt: false };
        let inv = crate::adapters::invocation(&cfg, &ctx);
        assert_eq!(inv.argv, [INIT_INSIDE, "local-agent"]);
        assert_eq!(inv.destinations.len(), 1);
        assert_eq!(inv.destinations[0].to_string(), "127.0.0.1:11434");
    }

    #[test]
    fn probe_checks_the_endpoint() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let mut cfg = crate::config::Config::parse(crate::config::tests::DOC_EXAMPLE).unwrap().adapters[2].clone();
        cfg.endpoint = Some(listener.local_addr().unwrap().to_string());
        assert_eq!(probe(&cfg).disabled, None);
        drop(listener);
        assert!(probe(&cfg).disabled.is_some());
    }
}
