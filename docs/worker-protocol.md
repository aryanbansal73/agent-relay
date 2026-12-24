# Phase 3 worker protocol

This is the contract between the hub, the Rust worker supervisor (`worker/`) and the agent processes it runs. It refines the [architecture](architecture.md) and [adapter contract](adapters.md) for one Linux worker on the same machine as the hub. Phase 4 replaces the shared worker token with per-device certificates.

## Hub API additions

All worker routes use the worker bearer token. Owner routes use the owner token. Bodies are JSON.

### POST /v1/workers/heartbeat

Body: a [worker heartbeat](../schemas/worker-capabilities.schema.json). The hub validates it against the schema.

- `worker_id` must be a slug and must not be `local-mock`, which is the built-in Python mock worker.
- An adapter entry may carry `login: "subscription"` when it runs on a signed-in plan. The hub then treats every machine with the same owner, adapter and `account_alias` as one account: see [Many machines on subscriptions](subscriptions.md).
- The hub stores the latest heartbeat per worker with its receive time. A worker is *live* for 30 seconds after its last heartbeat (`HEARTBEAT_TTL`).
- A worker whose `sandbox` is missing or `none` is recorded but never eligible. Unsupported isolation blocks dispatch.
- Adapter `state` other than `ready` makes that pair ineligible. `rate_limited` with `quota.resets_at` also records a limit until that time.
- An invalid body, a non-slug `worker_id` or `local-mock` gets `422`.
- Response: `{"accepted": true, "limits": [{"adapter": "codex", "until": "2026-12-19T08:00:00+00:00", "reason": "..."}]}` listing active hub-side limits for this worker.
- Receiving a heartbeat re-plans tasks that wait with no eligible worker (see Re-planning).

### POST /v1/leases/claim

Body `{"worker_id": "<id>"}`. The id must be `local-mock` or a live worker. Response is unchanged from phase 2: `lease_id`, `attempt_id`, `task_id`, `task`, `plan`, `expires_at`, and `memory_token` for leases whose task uses the `parser-handoff` pipeline. A lease may also carry `effort` (one of `low`, `medium`, `high`, `xhigh`, `max`: the current rung of the plan's effort ladder) and `model` (from the owner's routing profile). The worker drops any `effort` outside that list and any `model` that is not 1 to 64 characters of letters, digits and `. _ : / -` starting with a letter or digit. Claude Code receives `--effort` and `--model`; Codex receives `-c model_reasoning_effort="…"` (`max` becomes `xhigh`) and `-m`; local and mock adapters ignore both. Each claim increments the task's attempt count. An unknown worker gets `403` and a worker whose last heartbeat is 30 seconds old or more gets `409`. Before handing out an approved task the hub re-checks its pair, so a limited, non-ready or full pair gets no lease and the task stays `queued` with its approval. The response is `null` when nothing is claimable.

### POST /v1/leases/{lease_id}/artifacts

Body `{"kind": "patch" | "test_log" | "report", "content": "<UTF-8 text, at most 1,000,000 bytes>"}`. Accepted only while the lease is running and unexpired. Returns `{"digest": "sha256:<hex>", "bytes": <n>}`. Re-uploading identical content is idempotent.

Refusals: `404` for an unknown lease, `409` once the lease is not running or has expired, or when the same content was already uploaded on the attempt with another kind, `413` above the size limit, `422` for another kind or non-UTF-8 content.

A `result` event with `patch_digest` is refused with `409` unless that digest was uploaded on the same attempt with kind `patch`. Once a task is dispatched again, events and uploads on the earlier lease get `409`, except an exact replay of an event already stored.

### GET /v1/tasks/{task_id}/artifacts and GET /v1/tasks/{task_id}/artifacts/{digest}

Owner only. The list returns `[{"digest", "kind", "bytes", "attempt_id"}]`. The item returns `{"digest", "kind", "content"}`.

### Lease events

Unchanged schema. New behavior for `failure` events:

- `rate_limited`: the hub records a limit on the (worker, adapter) pair until `resets_at`, or for 300 seconds when absent.
- `auth_failed`: the hub records a limit on the pair for 3600 seconds. The worker's next heartbeat should report `auth_failed` too.
- If `retryable` is true, the category is `rate_limited` or `timeout` (only when every allowed action is read-only), and the task has attempts left (`attempts < limits.max_attempts`), the task re-enters dispatch. The hub re-runs planning with every policy check. A new pair gets a new plan version and digest and waits in `awaiting_approval`, because a fallback needs approval. If nothing is eligible the task waits in `queued` with no worker and a reason that names the reset time. Separately, an `agent_error` failure on a task whose approved plan has a higher effort rung, attempts left and only sandbox-local actions moves the task one rung up the ladder and queues it again under the same plan digest ([effort routing](effort-routing.md)).
- Otherwise the task becomes `failed`, as before.

### Re-planning

Planning is a pure function of the task, the live fleet and active limits. The hub re-plans every task that is `queued` with no worker when it receives a heartbeat, a claim or a plan read. An identical plan keeps its version and digest. A changed plan bumps the version. When a retry picks the same pair again, the task returns to `queued` with its approval and digest.

## Routing

`plan(task, fleet, limits, now)` returns `{"worker_id", "adapter", "reason"}`, with `worker_id` and `adapter` null when nothing is eligible.

Candidates are the built-in mock worker (`local-mock`, sandbox `none`, adapters `claude-code` and `codex`, projects `parser-demo` and `parser-alt`, tools `git` and `python`, always ready) plus every live heartbeat. A pair is eligible when all of these hold:

1. The task's project is in the worker's projects, its account scope is `personal`, its mode is `assisted`.
2. The task's `required_tools` are all in the worker's tools.
3. The adapter is in the task's `allowed_adapters`, its state is `ready`, it has no active hub limit and the worker has a free slot.
4. Non-mock workers report a sandbox other than `none`.
5. `local_only` tasks need an adapter with `egress: none` on a sandboxed worker. `standard` and `restricted` tasks need `egress: provider_only` or `none`.

Rank eligible pairs by the position of the adapter in `allowed_adapters`, then prefer sandboxed workers over the mock worker, then by worker ID. The reason names the pair and why. When nothing is eligible the reason names the first failing check, including any reset time.

## Worker configuration

`relay-worker --config worker.json`. Only the owner edits it. Paths are host paths.

```json
{
  "worker_id": "desktop-a",
  "hub_url": "http://127.0.0.1:8765",
  "token_file": "/home/me/agent-relay/.relay/worker",
  "state_dir": "/home/me/.local/state/relay-worker",
  "slots": 1,
  "tools": ["git", "python"],
  "projects": {"parser-demo": {"checkout": "/home/me/agent-relay"}},
  "sandbox": {
    "host_uid": null,
    "ro_paths": ["/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc/ssl", "/etc/ca-certificates", "/etc/alternatives"],
    "max_procs": 512,
    "file_size_mb": 512,
    "memory_mb": null
  },
  "adapters": [
    {"adapter": "claude-code", "kind": "claude-code", "account_alias": "relay-test-claude",
     "binary": "/usr/local/bin/claude", "tested_versions": ["2.1.12"], "ro_paths": ["/usr/local/lib/node_modules"],
     "egress": ["api.anthropic.com:443"], "credential": {"env": "ANTHROPIC_API_KEY", "file": "/etc/relay/claude.key"}},
    {"adapter": "codex", "kind": "codex", "account_alias": "relay-test-codex",
     "binary": "/usr/local/bin/codex", "tested_versions": ["0.80.0"],
     "egress": ["api.openai.com:443"], "credential": {"env": "OPENAI_API_KEY", "file": "/etc/relay/openai.key"}},
    {"adapter": "ollama", "kind": "local", "account_alias": "local", "model": "qwen2.5-coder:7b",
     "endpoint": "127.0.0.1:11434"},
    {"adapter": "claude-code", "kind": "mock", "account_alias": "personal", "simulate": null}
  ]
}
```

- `kind` is one of `claude-code`, `codex`, `local`, `mock`. One entry per adapter name.
- `credential.file` holds the secret. The supervisor reads it, passes it only in the agent's environment as `credential.env`, and redacts its value from every event, artifact and log line. With `credential.broker: true` (a `claude-code` adapter with `CLAUDE_CODE_OAUTH_TOKEN` only) the agent gets a per-job placeholder instead, plus `ANTHROPIC_BASE_URL=http://anthropic.broker.relay`. The egress proxy serves that one plain-HTTP name: the request must carry exactly one `Authorization: Bearer <placeholder>` and no `x-api-key`; the proxy sets `Host: api.anthropic.com`, swaps in the real token, leaves every other header as sent and forwards over TLS (public web roots) to `api.anthropic.com:443`. Anything else to that name is refused and recorded, which fails the job like any other refusal. The real token never enters the sandbox.
- `tested_versions`: the supervisor runs `binary --version` outside the sandbox. A version not in the list makes the adapter `disabled`.
- `local` adapters require `endpoint` to be a loopback address and always report `egress: none`. Their only reachable destination is that endpoint.
- `mock` adapters run `relay/mock_agent.py` with the system Python. `simulate` can be `{"rate_limited": {"resets_in_seconds": 600}}` or `{"sleep_seconds": N}` for benchmark cases B09 and B11. Mock adapters report version `0.0.0-synthetic` and egress `none`. A lease with a memory token still gives a mock run the hub as its only destination, which only `parser-handoff` tasks get and those are never `local_only`.
- When the supervisor runs as root and `host_uid` is null, it maps the sandbox user to uid and gid 65534.

## Job lifecycle

1. **Heartbeat** every 10 seconds while serving, and once before each claim. `sandbox` is `os_native` only if `sandbox::probe()` succeeds, otherwise `none`.
2. **Claim.** `POST /v1/leases/claim` with the configured `worker_id`. A claim whose `attempt_id` is already running in this supervisor is never started: a replay of the same lease is skipped without any event, and the same attempt under another lease gets a non-retryable `sandbox_violation` failure for that lease.
3. **Local policy.** The supervisor refuses, with a non-retryable `sandbox_violation` failure, any lease whose plan names another worker, an unconfigured adapter or project, an adapter that is not `ready`, a `local_only` task on an adapter that is not `local` or a `mock` adapter without a memory token (the only two that run with no external egress), or an allowed action outside `read_inputs`, `edit_sandbox`, `run_scoped_tests`, `return_patch`, `propose_handoff` and `review_patch`.
4. **Prepare** `state_dir/jobs/<attempt_id>/`:
   - `work/` is a fresh `git clone --no-hardlinks` of the project checkout at `base_commit`, or an empty directory when the project has no checkout. The clone runs on the host with hooks disabled and before any agent code runs.
   - `job/job.json` holds `task_id`, `attempt_id`, `lease_id`, `task`, `plan`, and `hub_url` when a memory token exists.
   - `job/prompt.md` is rendered from the objective, inputs, allowed actions and limits. It never contains tokens.
   - `home/` becomes `$HOME`.
   - Modes are 0700 for the job tree (files 0600). When the supervisor is root and maps the agent to another host uid, the tree is chowned to that uid and `state_dir` and `jobs/` are 0711 (traverse only).
5. **Run** the adapter inside the sandbox. The environment is exactly `PATH=/usr/local/bin:/usr/bin:/bin`, `HOME=/home/agent`, `LANG=C.UTF-8`, `TMPDIR=/tmp`, `RELAY_JOB=/job/job.json`, the proxy variables when egress is allowed, `RELAY_LEASE_TOKEN` when the lease has a memory token, the adapter credential, and the adapter's telemetry opt-outs.
6. **Stream.** Parse adapter output into `progress` events, at most one every 3 seconds, at most 500 characters, redacted. Renew the lease every 20 seconds. If a renew or progress event is refused because the lease is no longer active, interrupt the agent, wait 5 seconds, kill the sandbox and send nothing more.
   While the agent runs, steering messages in a renew or progress answer are delivered as in [operator-protocol.md](operator-protocol.md#steering): written to `job/steering.jsonl` for the mock adapter, answered `unsupported` for the other adapters, each acknowledged once with a `steering_ack` event.
7. **Deadline.** The hub's lease deadline is the claim time plus `limits.wall_seconds`, so the supervisor stops early enough for the report to arrive first: it interrupts at `wall_seconds` minus a margin after it received the claim, waits a grace period, kills, and reports `timeout`. The grace period is 5 seconds and the margin is the grace plus 1 second, each capped at a quarter of `wall_seconds`. Timeouts are retryable only when the allowed actions are all read-only (`read_inputs`, `run_scoped_tests`, `review_patch`).
8. **Evidence.** The lease keeps being renewed (and its loss noticed) while evidence runs, until the terminal event is sent. After a clean exit, run `git diff --binary <base>` inside a sandbox with no network. A non-empty diff is uploaded as a `patch` artifact when `return_patch` is allowed. When `run_scoped_tests` is allowed and some task input is a test file (`tests/...` or `test_*.py`), run `python3 -m pytest -q <those inputs>` inside a sandbox with no network and upload the redacted output as a `test_log` artifact.
9. **Finish** with exactly one `result` or `failure` event. Outcome is `patch` when a patch was uploaded, `review` when `review_patch` is allowed and the agent produced a report, `report` when the agent produced text, else `no_change`. `handoff_id` is the agent's own when it supplied one, otherwise `ho_` plus the SHA-256 of `<adapter>:<attempt_id>`. Any refused egress during the run makes the job fail with `sandbox_violation` and the refused destinations in the detail.
10. **Clean up** the job directory unless `keep_jobs` is true in the config.

## Adapter output

### Claude Code (`kind: claude-code`)

Command: `<binary> --bare -p <prompt> --output-format stream-json --verbose --permission-mode dontAsk --allowedTools Read,Edit,Write,Glob,Grep,Bash(python3 -m pytest *) --max-budget-usd <max_cost_usd>`, with `DISABLE_TELEMETRY=1`, `DISABLE_ERROR_REPORTING=1`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`, `CLAUDE_CODE_TMPDIR=/tmp`.

**Signing in with a Claude subscription instead of an API key.** Run `claude setup-token` once on the worker machine, save the token it prints to the credential file, and set `"credential": {"env": "CLAUDE_CODE_OAUTH_TOKEN", "file": ...}`. `--bare` only accepts `ANTHROPIC_API_KEY`, so with this credential the worker drops `--bare` and passes `--safe-mode --strict-mcp-config --setting-sources "" --tools Read,Edit,Write,Glob,Grep,Bash --no-session-persistence` instead: nothing from the checkout or the home folder loads (no `CLAUDE.md`, skills, plugins, hooks, MCP servers or settings files), only built-in tools are available, and no session is saved. A subscription is personal: use it only for your own tasks (see [team.md](team.md)).

| Stream line | Becomes |
| --- | --- |
| `{"type":"assistant","message":{"content":[{"type":"text","text":...}]}}` | progress |
| `{"type":"system","subtype":"api_retry","error":"rate_limit",...}` or any `usage_limit.resets_at` | remembered; becomes `rate_limited` if the run fails |
| `{"type":"result","is_error":false,"result":...,"total_cost_usd":...,"usage":{"input_tokens","output_tokens"}}` | agent report text and usage, `source: client_estimate` |
| `{"type":"result","is_error":true,...}` | failure, categorized by message text |

`total_cost_usd` above `max_cost_usd` is `budget_exhausted`.

### Codex (`kind: codex`)

Command: `<binary> exec --json --sandbox workspace-write --ephemeral --skip-git-repo-check -o /home/agent/last-message.txt <prompt>`, with `CODEX_HOME=/home/agent/.codex`. `/job` is read-only, so the last message goes to `$HOME`.

| Event | Becomes |
| --- | --- |
| `item.completed` with `item.type` `agent_message` and `text` | progress, and the latest agent text |
| `turn.completed` with `usage.input_tokens`, `usage.output_tokens` | usage, `source: client_estimate` |
| `turn.failed` `{"error":{"message"}}` or `error` `{"message"}` | failure, categorized by message text |

### Failure text categories

Match case-insensitively: `429`, `rate limit`, `usage limit` or `quota` give `rate_limited` (retryable). `401`, `403`, `invalid api key`, `authentication`, `not logged in` or `unauthorized` give `auth_failed`. `budget` gives `budget_exhausted`. Anything else from the agent is `agent_error`. Unparseable output or a crash with no result is `adapter_error`.

### relay-jsonl (`kind: mock` and `kind: local`)

One JSON object per line on stdout:

```json
{"type": "progress", "text": "..."}
{"type": "result", "outcome": "report", "handoff_id": "ho_...", "evidence": "...", "usage": {"source": "client_estimate", "input_tokens": 0, "output_tokens": 0, "cost_usd": 0}}
{"type": "failure", "category": "rate_limited", "retryable": true, "detail": "...", "resets_at": "2026-12-19T08:00:00Z"}
```

`evidence` becomes the `progress` field of the final result event. The supervisor still computes the patch and test evidence itself.

### Local model (`kind: local`)

`relay-worker local-agent` runs inside the sandbox as the agent. It reads `/job/job.json` and `/job/prompt.md` and the task inputs from `/work` (64 KB per file), calls `POST http://<endpoint>/v1/chat/completions` through the proxy with the configured `model`, applies at most one fenced `diff` block with `git apply`, retries once with the `git apply` error when the patch does not apply, and prints relay-jsonl. Usage comes from the response `usage` (`prompt_tokens`, `completion_tokens`) with `source: provider_reported` and `cost_usd: 0`. The model endpoint and model name come from `job.json` field `local_model`, which the supervisor adds.

## Sandbox

`sandbox::spawn(&SandboxSpec)` starts `init_exe __sandbox-init` as PID 1 in new user, mount, PID, network, IPC and UTS namespaces. Inside:

| Path | Contents |
| --- | --- |
| `/` | tmpfs |
| `/usr`, `/lib`, ... | read-only binds from `ro_binds`, same path inside |
| `/work` | `work_dir`, read-write |
| `/job` | `job_dir`, read-only |
| `/home/agent` | `home_dir` read-write, or tmpfs |
| `/tmp` | tmpfs |
| `/proc` | new procfs for the PID namespace |
| `/dev` | `null`, `zero`, `full`, `random`, `urandom`, `tty` only |
| `/etc` | generated `passwd`, `group`, `hosts`, plus any `/etc/...` read-only binds |
| `/.relay/init` | the init binary, read-only |

The program runs as uid and gid 1000 (`agent`) with no capabilities and `no_new_privs`. Home directories, SSH agents, host sockets (including abstract Unix sockets, which are per network namespace) and other repositories are not mounted. The network namespace has only loopback. With `Egress::Allow`, init forwards `127.0.0.1:3128` inside to a Unix socket served by the supervisor, which accepts `CONNECT host:port` and absolute-form `http://` requests only to the listed destinations, answers `403` to anything else and records each refusal. `HTTPS_PROXY`, `HTTP_PROXY` and their lowercase forms point there and `NO_PROXY` is empty.

Init forwards SIGINT and SIGTERM to the program's process group, reaps orphans, and exits with the program's status. When init exits the kernel kills everything left in the PID namespace, so nothing outlives the job. Resource limits use cgroup v2 when a writable delegated cgroup exists, otherwise rlimits. `Running::enforced_limits()` reports which.

`sandbox::probe()` returns an error if any of this cannot be set up. The supervisor then reports `sandbox: none` and the hub dispatches nothing to it.

### macOS sandbox

On macOS the same contract is implemented with Seatbelt (`/usr/bin/sandbox-exec`, `worker/src/sandbox/macos.rs`). The heartbeat says `"os": "macos", "sandbox": "os_native"`, and the hub's routing reason shows it as "macOS Seatbelt".

- There is no mount namespace, so `/work`, `/job`, `/home/agent`, `/tmp` and each read-only bind's inside path are rewritten to the job's host directories in argv, environment, working directory and the job's `job.json` and `prompt.md`. The agent and the model therefore see real host paths of the job directories.
- The profile denies by default. Reads: system paths (`/usr`, `/bin`, `/sbin`, `/System`, `/Library`, `/private/etc`, dyld and timezone data), Homebrew and `/usr/local`, the job directories and the read-only binds. Writes: the job's work, home and temporary directories and `/dev/null`. Nothing else in your home folder (`~/.ssh`, `~/.aws`, Keychains, Desktop) can be read. File metadata (names, sizes) is readable everywhere so runtimes can stat parent directories.
- Network: with `Egress::None`, no outbound connections. With `Egress::Allow`, outbound TCP only to a per-job port on 127.0.0.1 that fronts the same allowlisting proxy; `HTTP(S)_PROXY` point there. Binding and accepting on loopback is allowed, so test runners work; connecting to other local services is not.
- Limits: rlimits for file size, CPU and open files (not `RLIMIT_NPROC`, which macOS counts per user); a new process group; a tracker that records the job's descendants every 100 ms; and a reaper (`relay-worker __sandbox-init <pid>`, outside the sandbox) that kills the group and every recorded descendant when the supervisor drops the job or dies.

## Limitations

- The provider credential is in the agent's environment, so a compromised agent can read it. The sandbox only lets it reach the provider's endpoint, and the supervisor redacts it from everything it reports.
- No seccomp filter yet. Kernel attack surface is the usual user-namespace surface.
- macOS is weaker than Linux: the agent runs as the worker's own user (no user namespace); there is no PID namespace, so a process that detaches and loses its parent within one 100 ms sample can outlive the job; file metadata is visible everywhere; the prompt contains the job's host paths; and `sandbox-exec` is deprecated by Apple, although it still ships and other agent CLIs use it. Run the macOS worker under a dedicated macOS user for stronger separation, or use a Linux worker for untrusted repositories.
- Linux only. macOS and Windows workers report `sandbox: none` and receive no work.
