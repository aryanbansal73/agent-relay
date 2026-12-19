# Architecture and execution contract

## Components

| Component | Proposed implementation | Responsibility |
| --- | --- | --- |
| Hub | Python, FastAPI, PostgreSQL | Authenticate the owner, authorize requests, schedule tasks and persist events |
| Worker | Python prototype in phases 1 and 2, then a Rust supervisor under a dedicated OS identity ([ADR 0002](adr/0002-python-worker-until-phase-3.md)) | Advertise capabilities, enforce local rules, supervise isolated jobs and report results |
| Agent adapters | One per provider or CLI, see the [adapter contract](adapters.md) | Translate a typed job into a supported invocation and normalize output, errors and usage |
| Memory service | PostgreSQL full-text search, optional pgvector, scoped MCP tools | Retrieve project evidence and accept proposed updates |
| Artifact store | Encrypted local storage with per-project authorization | Store immutable patches, logs and reports by digest |
| Dashboard | React web UI, optional Tauri shell later | Show eligibility, cost estimates, approvals, diffs, device health and stop controls |
| Notifier | Small hub module with pluggable channels | Send approval requests and results to the owner's phone or chat |

Start with a single database and transactional job claims. Add a separate message broker only if measured contention warrants it. Run the hub on an always-on owner device when moving beyond localhost.

## Dispatch

1. Validate the [task envelope](../examples/task.json) against its [schema](../schemas/task.schema.json). Resolve the caller's project access and intersect the requested permissions with owner policy. Treat model-generated plans as proposals.
2. Split independent steps into a directed acyclic graph. Reject cycles, excessive fan-out and tasks exceeding the parent's remaining budget or permissions.
3. Filter worker and adapter pairs by recent heartbeat, free slots, project, account scope, required tools, data classification and allowed destinations. Unknown required capabilities fail closed.
4. Rank eligible pairs by task-specific preferences, queue delay, estimated cost and observed success. Skip pairs that are rate limited until their reported reset ([quota-aware routing](adapters.md#quota-aware-routing)). Show the inputs and unknowns. Never invent quota data. Break ties by stable worker ID.
5. Apply the selected routing mode. A changed destination, account, payload or permission set invalidates prior approval. A fallback must pass the same checks.
6. Reserve capacity and budget in one transaction. A worker claims a time-limited lease, independently checks the request and fetches only its authorized inputs.

An initial planner can use simple rules. Later, a model may suggest decompositions and rankings within the eligible set. Keep policy decisions deterministic.

## Proposed interface

| Operation | Contract |
| --- | --- |
| POST /v1/tasks | Owner supplies an idempotency key and task envelope. Return a task ID and plan version. |
| GET /v1/tasks/{id}/plan | Return proposed steps, exclusions, estimated spend and required approvals. |
| POST /v1/tasks/{id}/decisions | Record approve, reject or cancel against a specific plan digest. Reject stale versions. |
| POST /v1/workers/heartbeat | Authenticate the device and accept capabilities, occupancy and health. Ignore any self-asserted access grants. |
| POST /v1/leases/claim | Long-poll for one authorized assignment. Return attempt ID, expiry and scoped input references. |
| POST /v1/leases/{id}/events | Renew, report progress or submit results with a monotonic sequence number. Deduplicate repeats. |
| POST /v1/leases/{id}/artifacts | Upload a patch, test log or report while the lease is active. Return its digest. |
| GET /v1/tasks/{id}/artifacts | Owner lists or reads a task's artifacts by digest. |
| POST /v1/memory/search | Derive scope from the authenticated task. Return authorized excerpts with source IDs. |

### Failure handling

```mermaid
stateDiagram-v2
  [*] --> Proposed
  Proposed --> AwaitingApproval
  Proposed --> Queued
  AwaitingApproval --> Queued
  AwaitingApproval --> Cancelled
  Queued --> Running
  Running --> Review
  Running --> Failed
  Running --> Cancelled
  Running --> Uncertain
  Uncertain --> Queued: safe retry
  Uncertain --> Review: reconcile side effects
  Review --> Complete
  Review --> Proposed: changes requested
```

Each dispatch increments an attempt number. Expired attempts cannot publish results or overwrite newer work. After a disconnect the worker stops at lease expiry. Retry a read-only job within a bounded retry count. If an external action might have happened, reconcile its receipt before any retry. Cancellation stops new claims and requests termination of the whole job sandbox.

## Wire formats

Every request and stored record has a versioned JSON Schema. CI validates each example against its schema.

| Record | Schema | Example |
| --- | --- | --- |
| Task envelope | [task.schema.json](../schemas/task.schema.json) | [task.json](../examples/task.json) |
| Handoff | [handoff.schema.json](../schemas/handoff.schema.json) | [handoff.json](../examples/handoff.json) |
| Worker heartbeat | [worker-capabilities.schema.json](../schemas/worker-capabilities.schema.json) | [worker-capabilities.json](../examples/worker-capabilities.json) |
| Lease event | [lease-event.schema.json](../schemas/lease-event.schema.json) | [lease-event.json](../examples/lease-event.json) |
| Pipeline template | [pipeline.schema.json](../schemas/pipeline.schema.json) | [pipeline.json](../examples/pipeline.json) |

Bump `schema_version` for any breaking change, and keep the hub able to read the previous version for one release.

## Shared context and files

Store projects, memberships, devices, adapter profiles, tasks, attempts, approvals, memory entries, artifact references and events separately. Each project record carries a classification and allowed provider list. Each memory entry carries source, author, revision, timestamp, sensitivity, status and expiry.

Expose narrow MCP operations for search, reading one authorized artifact and proposing a handoff. Apply access filters before retrieval, including vector search. Cache by project, identity and policy version. Purge derived indexes and caches on deletion. Track retention separately for encrypted backups.

A [handoff](../schemas/handoff.schema.json) includes the objective, base commit, observations, decisions, unanswered questions, test results, artifact digests and next steps. Each claim carries a confidence (`verified`, `likely` or `guess`) and its evidence. The whole handoff stays `provisional` until the owner accepts it. Keep a handoff small enough to fit the next agent's context: summarize older handoffs into one, and link artifacts by digest instead of inlining logs. Only owner-approved decisions become standing instructions. Keep personal preferences separate from work data.

Workers fetch a pinned revision from an authorized Git remote or a hub-provided snapshot. Parallel writers use separate checkouts. Return a patch tied to the base revision. Review conflicts explicitly if the target branch moved. A Git worktree alone provides no security isolation.

## Pipelines

A [pipeline template](../schemas/pipeline.schema.json) names a reusable sequence such as [diagnose, fix, review](../examples/pipeline.json). The hub expands a template into the task's step graph, and every step still goes through dispatch and policy checks. A template can narrow permissions but never widen them.

- `must_differ_from` forces a reviewer to use a different adapter, and ideally a different model family, than the step that wrote the patch. If no such pair is eligible, the review step waits instead of reviewing its own work.
- `gate: tests_pass` stops the pipeline when the step's scoped tests fail. `gate: owner_approval` waits for a decision.

## Steering a running job

The owner can send a short message to a running job, for example "ignore the flaky test" or "stop editing the lockfile". The hub records it as an event on the attempt and the worker delivers it through the adapter at the next safe point. The adapter acknowledges it with a `steering_ack` event, or reports that the CLI cannot take mid-run input, in which case the owner can stop and re-dispatch with an amended objective. A steering message is data for the agent, not a permission change, and cannot widen the task's allowed actions.

## Triggers

Tasks can start from sources other than the dashboard. Each trigger becomes a normal task envelope with a `trigger` field, and in v1 it always lands in `AwaitingApproval`, whatever the project's mode.

| Trigger | Source | Notes |
| --- | --- | --- |
| `github_label` | A label such as `relay:fix` on an issue in an enrolled repository | Verify the webhook signature. Only labels applied by the owner count. |
| `github_comment` | A comment such as `/relay review` on a pull request | Ignore comments from anyone but the owner. Treat the comment body as untrusted data. |
| `schedule` | A cron entry stored on the hub | Use for recurring reviews or dependency checks. |

## Observability

Give each task a trace ID and pass it to every attempt and adapter run as a W3C `traceparent`. Export spans with OpenTelemetry to a local collector, never to a third party by default. Lease events carry the `trace_id`, so one view can show a task across machines.

The cost view sums `usage` per task, project, adapter and account alias, and always labels each figure as provider-reported or estimated. Show the remaining budget against `max_cost_usd` while a job runs.

## Operator experience

The task view shows why each assignment was proposed, what leaves the machine, the provider account alias and the maximum approved spend. The device view shows last contact, capabilities and revocation state. The review view links every claim to a test result, diff or source, and distinguishes reported usage from estimates.
