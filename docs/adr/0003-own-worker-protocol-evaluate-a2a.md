# 0003. Keep the lease protocol, evaluate A2A as a facade

- Status: Proposed
- Date: 2026-12-19

## Context

The [A2A protocol](https://github.com/a2aproject/A2A) is an open standard for agents to talk to each other, with agent cards, a task lifecycle and streaming. Agent Relay's worker protocol instead centres on hub-issued leases, attempt numbers, deny-by-default policy and worker-local enforcement, which A2A does not define.

## Decision

Keep the lease-based worker protocol for hub-to-worker traffic. During phase 5, evaluate an A2A-compatible facade on the hub so other agents or tools can submit tasks and follow their status, with every request still going through owner approval and policy.

## Consequences

- Security properties stay under this project's control.
- Interoperability is deferred. If the facade proves useful, write a new ADR with the exact mapping from A2A tasks to task envelopes.
