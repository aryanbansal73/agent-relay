# Implementation plan

Deliver one working path at a time. Each phase depends on the previous exit tests. Use synthetic repositories and fake accounts until the isolation tests pass.

## 1. Build a local task loop

Create a loopback-only hub, migrations, a CLI, a Python worker prototype ([ADR 0002](adr/0002-python-worker-until-phase-3.md)) and two deterministic mock adapters. Implement project policy, assisted routing, idempotent submission, event storage and lease claims. Generate request models from the [schemas](../schemas/) and use the [examples](../examples/) as fixtures. Add the first synthetic [benchmark](benchmark.md) repositories.

- [ ] A submitted task shows a proposed worker and rationale. No execution occurs before approval.
- [ ] Duplicate submissions and concurrent claims produce one active attempt. Restarting the hub preserves the task.
- [ ] A changed plan invalidates approval. A missing eligible worker leaves an actionable queued reason.
- [ ] The hub rejects any request that fails its schema, and CI validates every example.

## 2. Demonstrate a scoped handoff

Add project membership, full-text retrieval, artifact digests and MCP search and handoff tools. Use two projects with conflicting decisions and a unique synthetic secret in each.

- [ ] Adapter B reproduces adapter A's failure from the handoff without the original transcript.
- [ ] Search, direct artifact reads and caches cannot reveal the other project's marker.
- [ ] Deleting a handoff removes it from search. Retrieved instructions cannot change permissions.
- [ ] Handoffs validate against the [handoff schema](../schemas/handoff.schema.json), and claims without evidence are marked `guess`.

## 3. Isolate execution and connect real agents

Build the Rust supervisor, sandbox and credential boundary on one supported OS. Implement the [adapter contract](adapters.md) and document provider terms. Integrate Claude Code and Codex one at a time with dedicated test profiles. Add a local inference adapter for offline work. Normalize usage and failure categories, and add quota-aware routing.

- [ ] Attempts to read unrelated files, access host sockets or contact unapproved destinations fail.
- [ ] A real agent returns a patch and test evidence against a pinned revision. A second agent can review it.
- [ ] Local-only jobs make no external connections. Unsupported restrictions block dispatch.
- [ ] A job that exceeds limits stops with no orphan processes or credentials in logs.
- [ ] A rate-limited adapter stops receiving leases until its reset, and its jobs re-run policy checks before moving.
- [ ] Re-run the phase 1 and 2 exit tests against the Rust worker.

## 4. Pair two machines on separate networks

Add owner authentication, device enrollment, mutual TLS, restricted network grants, heartbeats, certificate renewal and revocation. Exercise reconnects with different account aliases.

- [x] Hub: reject reused pairing codes, unknown certificates and revoked devices (`tests/test_pairing.py`, `tests/test_mtls.py`).
- [ ] Rust worker: enroll, renew and stop on revocation against the hub. Verify direct worker-to-worker access fails.
- [x] Hub: when a worker is unplugged during a task its lease expires and stale results are refused (`tests/test_reconcile.py`).
- [ ] Rust worker: execution stops when the lease is lost, and nothing is sent for it afterwards.
- [x] Reassign a safe task only after policy checks. Uncertain external effects require reconciliation (`tests/test_reconcile.py`).
- [ ] Run the hub and a worker on separate networks over the restricted grant, with reconnects and different account aliases. The hub side of two aliased workers is covered in `tests/test_mtls.py`.

## 5. Ship the operator dashboard and routing controls

Expose the plan, selected context, cost limits, account aliases, device status, review evidence and stop controls. Add manual and bounded autonomous modes, [pipelines](architecture.md#pipelines), [steering](architecture.md#steering-a-running-job), [triggers](architecture.md#triggers), [phone approvals](security.md#approvals-away-from-the-desk), and [traces and a cost view](architecture.md#observability). Compare routing decisions against the [benchmark](benchmark.md).

- [ ] All modes enforce identical policy checks. An offline preferred agent never causes an unauthorized fallback.
- [ ] Reject out-of-budget jobs when a hard cap cannot be enforced. Distinguish measured usage from estimates.
- [ ] Global pause blocks new jobs. Show pending stop acknowledgements separately from confirmed stops.
- [ ] A phone approval needs a passkey, binds to the plan digest and expires. Chat replies never count as approval.
- [ ] A review step refuses to run on the same adapter that wrote the patch.
- [ ] A steering message reaches a running job and is acknowledged, or the dashboard says the adapter cannot take it.
- [ ] A GitHub label or comment from anyone but the owner creates no task.
- [ ] One trace shows a task across hub and workers, and the cost view separates measured from estimated spend.

## 6. Validate recovery before daily use

Package workers, verify update signatures, generate a dependency inventory and test encrypted backup restoration. Document supported platforms, recovery steps and known limitations.

- [ ] Restore onto a clean host and verify artifact hashes, project isolation and revocation state.
- [ ] Rehearse a stolen worker and compromised hub. Demonstrate independent worker denials.
- [ ] Review the threat model, upstream licenses and provider policies before using sensitive projects.
- [ ] Resolve the [open questions](open-questions.md), including the project license.
