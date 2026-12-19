# Implementation plan

Deliver one working path at a time. Each phase depends on the previous exit tests. Use synthetic repositories and fake accounts until the isolation tests pass.

## 1. Build a local task loop

Create a loopback-only hub, migrations, a CLI and two deterministic mock adapters. Implement project policy, assisted routing, idempotent submission, event storage and lease claims. Use the [example task](../examples/task.json) as a fixture.

- [ ] A submitted task shows a proposed worker and rationale. No execution occurs before approval.
- [ ] Duplicate submissions and concurrent claims produce one active attempt. Restarting the hub preserves the task.
- [ ] A changed plan invalidates approval. A missing eligible worker leaves an actionable queued reason.

## 2. Demonstrate a scoped handoff

Add project membership, full-text retrieval, artifact digests and MCP search and handoff tools. Use two projects with conflicting decisions and a unique synthetic secret in each.

- [ ] Adapter B reproduces adapter A's failure from the handoff without the original transcript.
- [ ] Search, direct artifact reads and caches cannot reveal the other project's marker.
- [ ] Deleting a handoff removes it from search. Retrieved instructions cannot change permissions.

## 3. Isolate execution and connect real agents

Build the Rust supervisor, sandbox and credential boundary on one supported OS. Document adapter capabilities and provider terms. Integrate Claude Code and Codex one at a time with dedicated test profiles. Add a local inference adapter for offline work.

- [ ] Attempts to read unrelated files, access host sockets or contact unapproved destinations fail.
- [ ] A real agent returns a patch and test evidence against a pinned revision. A second agent can review it.
- [ ] Local-only jobs make no external connections. Unsupported restrictions block dispatch.
- [ ] A job that exceeds limits stops with no orphan processes or credentials in logs.

## 4. Pair two machines on separate networks

Add owner authentication, device enrollment, mutual TLS, restricted network grants, heartbeats, certificate renewal and revocation. Exercise reconnects with different account aliases.

- [ ] Reject reused pairing codes, unknown certificates and revoked devices. Verify direct worker-to-worker access fails.
- [ ] Unplug one worker during a task. Its lease expires, execution stops and stale results are refused.
- [ ] Reassign a safe task only after policy checks. Uncertain external effects require reconciliation.

## 5. Ship the operator dashboard and routing controls

Expose the plan, selected context, cost limits, account aliases, device status, review evidence and stop controls. Add manual and bounded autonomous modes. Compare routing decisions against a fixed benchmark of representative tasks.

- [ ] All modes enforce identical policy checks. An offline preferred agent never causes an unauthorized fallback.
- [ ] Reject out-of-budget jobs when a hard cap cannot be enforced. Distinguish measured usage from estimates.
- [ ] Global pause blocks new jobs. Show pending stop acknowledgements separately from confirmed stops.

## 6. Validate recovery before daily use

Package workers, verify update signatures, generate a dependency inventory and test encrypted backup restoration. Document supported platforms, recovery steps and known limitations.

- [ ] Restore onto a clean host and verify artifact hashes, project isolation and revocation state.
- [ ] Rehearse a stolen worker and compromised hub. Demonstrate independent worker denials.
- [ ] Review the threat model, upstream licenses and provider policies before using sensitive projects.
