# Adapter contract

An adapter turns one leased job into one headless agent run and turns whatever the agent prints back into [lease events](../schemas/lease-event.schema.json). The worker supervisor owns the sandbox, credentials and timers. The adapter never decides policy.

## What every adapter must do

| Step | Requirement |
| --- | --- |
| Probe | Report CLI version, account alias, egress needs and current state (`ready`, `rate_limited`, `auth_failed`, `disabled`) in each [heartbeat](../schemas/worker-capabilities.schema.json). Unknown versions are `disabled` until tested. |
| Prepare | Render the task objective, the scoped inputs and the latest accepted [handoff](../schemas/handoff.schema.json) into a prompt file. Never pass raw transcripts or tokens. |
| Invoke | Start the CLI non-interactively inside the sandbox with the narrowest permission flags it supports. Load no user or project config the owner has not pinned. |
| Stream | Parse the CLI's JSON stream into `progress` events. Forward at most one event per few seconds. |
| Steer | If the CLI supports it, deliver an owner [steering message](architecture.md#steering-a-running-job) and emit `steering_ack`. If not, report `unsupported` and leave the job running. |
| Stop | On cancel, send the CLI's graceful interrupt first, then terminate the sandbox at the deadline. |
| Finish | Emit exactly one `result` or `failure` event with normalized usage. Write the outgoing handoff with every claim marked `verified`, `likely` or `guess`. |

## Starting profiles

These are starting points to verify during phase 3, not tested commands. CLI flags change often, so pin a version per adapter and re-check the upstream docs on every upgrade.

### Claude Code

Based on the [headless mode docs](https://code.claude.com/docs/en/headless) as of December 2026.

```bash
claude --bare -p "$(cat prompt.md)" \
  --output-format stream-json --verbose \
  --permission-mode dontAsk --permission-prompts none \
  --allowedTools "Read,Edit,Bash(pytest *)" \
  --max-budget-usd "$MAX_COST_USD"
```

- `--bare` skips hooks, MCP servers and CLAUDE.md from the checkout, so a malicious repository cannot run code through them. Bare mode needs an API key rather than a subscription login, so decide per account alias which mode is allowed.
- Read the `result` message: check `is_error` before using `result`, and take `total_cost_usd` as a **client estimate**.
- `system/api_retry` events with `error: rate_limit` or a `usage_limit.resets_at` value map to the `rate_limited` failure category.
- Keep `session_id` so a follow-up step on the same worker can `--resume` instead of rebuilding context.

### Codex

Based on the [non-interactive mode docs](https://learn.chatgpt.com/docs/non-interactive-mode) as of December 2026.

```bash
codex exec --json --sandbox workspace-write --ephemeral \
  --output-schema handoff-out.schema.json \
  -o last-message.json "$(cat prompt.md)"
```

- Map `turn.started`/`item.*` to `progress`, `turn.completed` to `result`, and `turn.failed`/`error` to `failure`.
- `--output-schema` lets Codex fill the outgoing handoff fields directly. Still validate the output before storing it.
- The built-in sandbox is a second layer. The worker's own sandbox remains the boundary.

### Local model

Use a local runtime such as Ollama or llama.cpp behind an OpenAI-compatible endpoint on loopback, driven by a small agent loop in the adapter. This is the only adapter allowed for `local_only` projects, and its heartbeat must report `egress: none`.

## Normalized failure categories

| Category | Typical source | Retry? |
| --- | --- | --- |
| `rate_limited` | Provider 429, usage-limit reset time | Yes, on another eligible pair or after `resets_at` |
| `auth_failed` | Expired login, revoked key | No. Mark the adapter `auth_failed` until the owner fixes it |
| `budget_exhausted` | Adapter or hub cost cap reached | No, unless the owner approves a `budget_increase` |
| `timeout` | Wall clock or lease expiry | Only for read-only jobs, within `max_attempts` |
| `sandbox_violation` | Blocked path, socket or destination | No. Flag for review |
| `adapter_error` | Unparseable output, crash | Once, then disable the adapter version |
| `agent_error` | Agent reports it could not finish | Through normal reassignment |
| `cancelled` | Owner stop | No |

## Quota-aware routing

The scheduler only uses quota data that a provider or adapter actually reported (`quota.source`). When a pair reports `rate_limited`, the hub stops offering it new leases until `resets_at`, or for a fixed back-off when no reset time is known. A job that failed with `rate_limited` re-enters dispatch and must pass every policy check again. If the task does not allow fallback, or no other pair is eligible, it waits in `Queued` with the reset time shown as the reason. Never rotate accounts to get around a provider limit.
