//! Mock adapter (`kind: mock`): runs `relay/mock_agent.py` with the system
//! Python. The agent-relay checkout is mounted read-only at /opt/relay. The
//! hub is its only destination, and only when the lease has a memory token.

use super::{Invocation, InvocationContext};
use crate::config::AdapterConfig;
use std::path::PathBuf;

pub const RELAY_INSIDE: &str = "/opt/relay";

pub fn invocation(cfg: &AdapterConfig, _ctx: &InvocationContext) -> Invocation {
    Invocation {
        argv: vec!["python3".into(), "-I".into(), format!("{RELAY_INSIDE}/relay/mock_agent.py")],
        env: vec![],
        ro_binds: vec![(cfg.relay_root(), PathBuf::from(RELAY_INSIDE))],
        // The memory hub, when needed, is added by `adapters::invocation`.
        destinations: vec![],
        report_file: None,
        home_dirs: vec![],
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::sandbox::Destination;

    #[test]
    fn mock_has_no_egress_unless_memory_is_needed() {
        let cfg = crate::config::Config::parse(crate::config::tests::DOC_EXAMPLE).unwrap().adapters[3].clone();
        let mut ctx = InvocationContext { prompt: "", max_cost_usd: 0.0, credential: None, memory_hub: None };
        let inv = crate::adapters::invocation(&cfg, &ctx);
        assert_eq!(inv.argv, ["python3", "-I", "/opt/relay/relay/mock_agent.py"]);
        assert!(inv.destinations.is_empty());
        assert_eq!(inv.ro_binds[0].1, PathBuf::from("/opt/relay"));
        assert!(inv.ro_binds[0].0.join("relay/mock_agent.py").exists());
        ctx.memory_hub = Some(Destination::parse("127.0.0.1:8765").unwrap());
        let inv = crate::adapters::invocation(&cfg, &ctx);
        assert_eq!(inv.destinations, vec![Destination::parse("127.0.0.1:8765").unwrap()]);
    }
}
