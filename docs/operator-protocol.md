# Phase 5 operator protocol

This is the contract for the phase 5 work package in the [roadmap](roadmap.md): routing modes, budgets, pause and stop, pipelines, steering, triggers, traces, costs, the dashboard and phone approvals. It extends the [architecture](architecture.md), [worker protocol](worker-protocol.md) and [pairing protocol](pairing-protocol.md). All owner routes are on the owner listener and accept either the owner bearer token or a dashboard session (cookie plus CSRF header, see Dashboard). Responses are JSON. Errors are `{"detail": "..."}`.

## Modes and standing policies

All three modes run the same routing and policy checks. They differ only in who chooses the pair and who approves.

- **assisted** (phase 1 behavior): the hub proposes, the owner approves the digest.
- **manual**: the hub proposes nothing until the owner assigns. `GET /v1/tasks/{id}/plan` lists `eligible` pairs (`[{"worker_id", "adapter", "reason"}]`). `POST /v1/tasks/{id}/assign` `{"worker_id", "adapter", "digest"}` picks one. The pair must be eligible now. Assigning creates a new plan version and counts as the owner's approval of that new digest, so the task moves to `queued`.
- **autonomous**: dispatch without a per-task approval only within a standing policy the owner approved earlier. `POST /v1/policies` `{"project", "allowed_adapters", "classifications", "allowed_actions", "max_cost_usd", "expires_at"}` returns `{"policy_id", "digest"}`; `POST /v1/policies/{id}/decisions` `{"digest", "decision": "approve" | "revoke"}`. An autonomous task whose plan is covered by an approved, unexpired policy (project equal, adapter in the list, classification in the list, actions a subset, task `max_cost_usd` at most the policy's) goes straight to `queued` and records `approved_by: "policy:<id>"`. Otherwise it waits in `awaiting_approval` like assisted. A re-plan to a pair the policy does not cover, including a fallback because the preferred adapter is offline or rate limited, needs owner approval. Tasks with a `trigger` other than `owner` always wait for approval.

## Budgets

- The hub has a hard cap per task (`--max-task-usd`, default 25) and a daily cap per project (`--max-project-usd-per-day`, default 50). A submission above the task cap is refused with 422. A claim that would push the project's reserved plus measured spend for the UTC day above its cap is not granted, and the task waits with that reason.
- A task with `max_cost_usd > 0` may only be routed to adapters that can enforce a hard cap. In v1 those are `claude-code` (`--max-budget-usd`), local adapters (no spend) and mocks. A pair that cannot enforce the cap is ineligible with the reason "cannot enforce a hard budget cap". Tasks with `max_cost_usd: 0` may use any eligible adapter only if it is local or mock.
- Usage from `result` events is stored per attempt with its `source`. The cost view never adds estimates to measured figures.
- `GET /v1/costs?group_by=task|project|adapter|account_alias&since=ISO` returns `[{"key", "measured_usd", "estimated_usd", "unknown_count", "tasks"}]`. `measured_usd` sums `provider_reported` usage, `estimated_usd` sums `client_estimate` usage, and `unknown_count` counts results whose usage had no cost.

## Pause and stop

- `POST /v1/control/pause` `{"paused": true | false}` and `GET /v1/control`. While paused, no claim is granted and submissions are accepted but not dispatched. Running jobs continue unless stopped.
- `POST /v1/tasks/{id}/stop` `{"digest"}` on a running task records a stop request and sets `stop: {"requested_at", "state": "pending"}`. The next renew or event response for that lease carries `"stop": true` and the hub refuses further renewals with 409 `Lease no longer active`, which the phase 3 worker already treats as a stop. The stop becomes `"confirmed"` when the worker reports `stopped` or a `failure` with category `cancelled`, or when the lease expires, and the task becomes `cancelled`. A stop on a task that is not running cancels it at once with state `confirmed`. Stop pending and stop confirmed are separate fields in the task read so the dashboard shows them apart.

## Pipelines

- Templates follow [pipeline.schema.json](../schemas/pipeline.schema.json). `POST /v1/pipelines` registers one (owner), `GET /v1/pipelines` lists them. The id `parser-handoff` is reserved for the phase 2 handoff demo and cannot be registered.
- Submitting a task with `pipeline` set to a registered template creates a parent task with status `pipeline` and one child task per step, each with `parent_task_id` and `step_id`. Each step's envelope is the parent's envelope narrowed by the step (adapters, actions, limits): a step can narrow permissions but never widen them. Steps whose dependencies are complete are planned and dispatched like normal tasks. A step whose dependencies are not complete waits in `blocked` with the reason naming them.
- `must_differ_from: [step_id]` makes every adapter that ran a named step ineligible for this step. If nothing else is eligible the step waits.
- `gate: tests_pass` completes a step only when its latest `test_log` artifact ends with `[exit 0]`; otherwise the pipeline stops with the step `failed`. `gate: owner_approval` makes the step wait in `awaiting_approval` after its result until the owner approves its digest.
- The parent completes when every step is complete (`review` or later accepted) and fails when any step fails.
- Registration errors: a schema violation, an unknown or self `after` or `must_differ_from` reference, a duplicate step id, a dependency cycle or the reserved id `parser-handoff` is `422`; a duplicate `pipeline_id` is `409`. A submission naming a pipeline that is neither registered nor `parser-handoff` is `422`, as is one whose steps would widen the task (a step action or `prefer_adapters` entry the parent does not allow); nothing is created in either case. A step's `prefer_adapters` replaces the parent's adapter allowlist for that step, `actions` replaces its allowed actions, and limits are copied from the parent.
- Reads: the parent has `steps: [{step_id, task_id, status}]` and status `pipeline` while steps run. A child has `parent_task_id` and `step_id`, and no `pipeline` field in its envelope. A step waiting on dependencies has status `blocked` and `waiting: "Waiting for steps: <ids>"` naming the incomplete ones.
- A step is complete when its result arrives (`review`) and its gate, if any, passes. A `tests_pass` step with no `test_log`, or one not ending in `[exit 0]`, becomes `failed`. An `owner_approval` step moves to `awaiting_approval` with a new digest; approving it completes the step without dispatching it again, rejecting it cancels the step. Autonomous policies never approve a gate.
- When a step fails or is cancelled the parent becomes `failed` or `cancelled` and every other live step is stopped (`blocked`, `queued` and `awaiting_approval` steps are cancelled at once, a running step gets a pending stop). `POST /v1/tasks/{id}/stop` and a `cancel` decision on the parent do the same; the parent shows a pending stop until each running step confirms.
- Owner CLI: `python -m relay pipelines add FILE` and `python -m relay pipelines list`.

## Steering

- `POST /v1/tasks/{id}/steer` `{"message"}` (1 to 500 characters, not blank) on a running task returns `{"steering_message_id", "state"}` (`state` is `pending`, or `awaiting_approval` below); any other task status, or a task with a stop requested, answers 409. Steering never changes permissions, budgets or destinations. At most 20 messages may wait undelivered per task.
- If the task's `requires_approval` includes `steering_message` and the task is autonomous, the message waits for the owner instead (state `awaiting_approval`; nothing is delivered). `POST /v1/tasks/{id}/steering/{steering_message_id}/decisions` `{"decision": "approve" | "reject"}` returns `{"steering_message_id", "state"}` with state `pending` or `rejected`. Only a message awaiting approval can be decided (409 otherwise), and approving needs the task to still be running. The dashboard shows approve and reject buttons next to such a message.
- Renew and progress event responses for the lease include `"steering": [{"steering_message_id", "message"}]` with every approved message that is not yet acknowledged, oldest first, repeated until acknowledged (an empty list when there are none). On these two responses the key replaces the task read's own `steering` list.
- The worker delivers messages through adapters that support it (the supervisor appends each message as a JSON line `{"steering_message_id", "message", "received_at"}` to `job/steering.jsonl` on the host, which the agent sees read-only at `/job/steering.jsonl`; the mock adapter polls that file) and sends a `steering_ack` event with `steering_message_id` and `steering_status: "delivered"`. Adapters that cannot take mid-run input (Claude Code `-p`, Codex `exec`, local) answer `steering_status: "unsupported"` and the job keeps running. The supervisor acknowledges each message exactly once however often the hub repeats it, and opens the file with `O_NOFOLLOW | O_APPEND` (a symlink, hard link or non-regular file is refused and answered `unsupported`; the file is capped at 256 KiB). The schema adds the optional `steering_status` field to lease events, required with `steering_message_id` on a `steering_ack`. The hub refuses an ack for a message of another task, an unknown message or one that was never approved (409), and a repeated ack never changes a settled state.
- Task reads list steering messages as `"steering": [{"steering_message_id", "message", "state"}]`, oldest first, with `state` `pending` (approved, not yet acknowledged), `delivered` or `unsupported`, plus `awaiting_approval` and `rejected` for the approval case.

## Triggers

- `POST /v1/triggers/github` on the owner listener, with no bearer token. The hub verifies `X-Hub-Signature-256` with the secret in `state/github-webhook-secret` (created on first serve, 0600) using a constant-time comparison, and refuses unsigned or badly signed requests with 401. It accepts:
  - `issues` with action `labeled`, a label starting with `relay:`, `sender.login` equal to the configured owner login (`--github-owner`), and a repository enrolled with `python -m relay triggers add-repo OWNER/REPO TEMPLATE_FILE` where the template is a task envelope.
  - `issue_comment` with action `created` on a pull request, a body whose first line is `/relay review` or `/relay fix`, from the owner login.
  Everything else returns 202 with `{"ignored": "<reason>"}` and creates nothing. The created task uses the enrolled template, sets `trigger: {"kind", "source_ref": "OWNER/REPO#N"}`, and never copies issue or comment text into the objective; that text is stored as untrusted context only.
- `python -m relay triggers schedule add CRON TEMPLATE_FILE` stores a schedule. A hub thread creates a task when a schedule is due (5-field cron in UTC, minute resolution). Duplicate firings for the same minute are suppressed with the idempotency key `schedule:<id>:<minute>`.
- Every trigger-created task waits in `awaiting_approval` in v1 whatever its mode.

## Traces

- Each task gets a random 32-hex `trace_id` at submission. Claims include `trace_id` and `traceparent` (`00-<trace_id>-<16 hex span>-01`).
- The worker sends `trace_id` on every lease event and passes `TRACEPARENT` to the agent environment.
- The hub records spans locally (`submit`, `plan`, `decision`, `claim`, each event, `artifact`) with start, end, worker and attempt. `GET /v1/tasks/{id}/trace` returns them ordered. Nothing is exported to a third party. Export over OTLP to a local collector is left for later.

## Dashboard

- Served at `/dashboard/` on the owner listener as static HTML, CSS and vanilla JavaScript with no build step and no third-party packages (see ADR 0004).
- **Sessions.** `python -m relay dashboard` prints a one-time login URL (`/dashboard/login?code=...`, valid 5 minutes, single use). Visiting it sets an `HttpOnly`, `SameSite=Strict` session cookie scoped to `/` and returns a CSRF token. Every state-changing request from the dashboard must send `X-CSRF-Token`. Requests with an `Origin` header other than the hub's own origin are refused. Sessions expire after 12 hours.
- **Views.** Tasks (status, plan, rationale, exclusions, approvals, stop pending or confirmed, pipeline steps), task detail (envelope, selected inputs and what leaves the machine, cost limit and spend split by measured and estimated, account alias, events, artifacts with diff and test log, trace, steering), devices (last heartbeat, adapters with state and account alias, certificate expiry, revocation), costs, control (pause).
- **Actions.** approve, reject, cancel, stop, steer, assign (manual mode), pause, revoke device. Restricted-project approvals require a passkey (see below) even on the dashboard.

## Phone approvals

- **Passkeys.** The owner registers a passkey from a dashboard session: `POST /v1/passkeys/register/begin` and `/finish` (WebAuthn, ES256 only, `none` attestation, user verification required). The relying party ID is the hub's hostname, configured with `--rp-id` and `--origin`.
- **Approval requests.** When a task enters `awaiting_approval`, the notifier creates an approval request `{"request_id", "task_id", "digest", "expires_at"}` (15 minutes) and sends a pointer through each configured channel. The message holds only the task title, project, assignment and spend cap and a link to `/dashboard/approve/<request_id>`. Channels in v1: `dashboard` (always) and `webhook` (POST to an owner-configured URL). Telegram and Slack are delivery-only stubs. Anything received back through a channel never counts as approval.
- **Approving.** The approval page asks for a passkey assertion whose challenge is `SHA-256(request_id ‖ digest ‖ nonce)`. `POST /v1/approvals/{request_id}` with the assertion verifies the signature, the challenge, the origin, the RP ID hash, user presence and verification, and an increasing sign count, then records the decision against that digest. A changed plan or an expired request invalidates it.
