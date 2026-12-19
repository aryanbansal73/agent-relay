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

- [x] Attempts to read unrelated files, access host sockets or contact unapproved destinations fail.
- [ ] A real agent returns a patch and test evidence against a pinned revision. A second agent can review it.
- [x] Local-only jobs make no external connections. Unsupported restrictions block dispatch.
- [x] A job that exceeds limits stops with no orphan processes or credentials in logs.
- [x] A rate-limited adapter stops receiving leases until its reset, and its jobs re-run policy checks before moving.
- [x] Re-run the phase 1 and 2 exit tests against the Rust worker.

How these were checked: tests/test_rust_worker.py runs the real hub and the Rust worker through the real Linux sandbox, with deterministic mock agents and with fake `claude` and `codex` CLIs from tests/fixtures/ that print the documented stream formats. Nothing in it talks to a model or a provider.

- Isolation: a fake agent tries to read a planted host file and the host home directory, connect to a host Unix socket and an abstract socket, and reach an unapproved loopback server through the proxy (absolute-form and `CONNECT`) and directly, plus an external address. Every attempt fails inside, the host listeners see no connection, and the job fails as `sandbox_violation` naming the refused destination. Only proxy refusals are detected and reported; a failed file or socket access just fails. The sandbox's own tests in worker/tests/sandbox.rs cover the namespaces in more detail.
- Local-only (B08): a `local_only` task allowing a provider adapter and a local adapter routes only to the local one, its single request reaches the fake OpenAI-compatible endpoint, and a second host server is never contacted. A provider-only allowlist waits in `queued` with the egress reason. A worker whose sandbox probe fails reports `sandbox: none`, gets no plan and claims nothing.
- Limits: a job over `wall_seconds` whose agent ignores SIGINT and leaves a detached grandchild is stopped and reported as `timeout`, and no process with its marker survives on the host. A reported cost over `max_cost_usd` is `budget_exhausted`. Memory, process and file size limits are covered only by worker/tests/sandbox.rs. The credential appears in no event, artifact, hub database, job file or worker log, including when the fake agent prints it.
- Rate limits (B09): a mock adapter that returns `rate_limited` stops receiving leases, its task is re-planned to the other adapter with a new digest that needs approval, the worker's next heartbeat reports `rate_limited`, a task that allows only that adapter waits with the reset time, and after the reset the pair is eligible again.
- Phase 1 and 2: proposal and approval, `no_change` with the derived handoff ID, idempotent submission, two concurrent `run-once` processes producing one attempt, a changed plan invalidating the old digest, actionable queued reasons and a hub restart all hold against the Rust worker. So do the B01 handoff through the sandbox's egress proxy, the other project seeing nothing through search or a direct artifact read with a lease token, and reproduction failing after the handoff is deleted. Schema rejection, handoff validation and retrieved instructions not changing permissions are hub properties, still covered by the hub's own tests rather than re-run through the worker.

Still open: the patch and review exit test needs real Claude Code and Codex runs on dedicated test accounts. A fake Claude Code CLI already returns a patch and a passing test log against a pinned revision, and a fake Codex CLI reviews the committed patch. That review is only a second adapter running against a checkout where the owner committed the first patch, reporting text with `outcome: review`. The hub does not yet pass a patch artifact to a review task, a review has no structured verdict, and nothing stops the same adapter from reviewing its own patch (a phase 5 exit test).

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
- [x] A review step refuses to run on the same adapter that wrote the patch (`tests/test_pipelines.py`).
- [ ] A steering message reaches a running job and is acknowledged, or the dashboard says the adapter cannot take it.
- [ ] A GitHub label or comment from anyone but the owner creates no task.
- [ ] One trace shows a task across hub and workers, and the cost view separates measured from estimated spend.

## 6. Validate recovery before daily use

Package workers, verify update signatures, generate a dependency inventory and test encrypted backup restoration. Document supported platforms, recovery steps and known limitations.

- [ ] Restore onto a clean host and verify artifact hashes, project isolation and revocation state.
- [ ] Rehearse a stolen worker and compromised hub. Demonstrate independent worker denials.
- [ ] Review the threat model, upstream licenses and provider policies before using sensitive projects.
- [ ] Resolve the [open questions](open-questions.md), including the project license.
