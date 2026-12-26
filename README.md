# Agent Relay

Give one task to a coordinator, review its proposed assignments, and let Claude Code, Codex or a local model pick up where another agent left off. Each machine uses its own accounts and tools.

**Phase 2 · Local shared memory.** Two simulated adapters can pass a failing input across separate approved tasks and reproduce a real bug in a bundled synthetic parser. They never call external providers or execute commands from memory. [Try the two-agent demo](docs/handoff-demo.md) after starting the hub below. Phase 3 is in progress: the same demo can [run in a sandboxed worker](#run-a-sandboxed-worker). It is tested with mock agents and fake CLIs, not yet with real Claude Code or Codex accounts. The architecture describes the wider plan.

**macOS** · [Run a text task with a ChatGPT or Claude subscription](docs/macos.md) and verify the bundled parser example.

**New here?** The [setup and usage guide](docs/setup.md) goes from install to a first real task, and `python -m relay doctor` checks a machine. Auto mode picks the agent and effort per task with a deterministic classifier ([effort routing](docs/effort-routing.md)).

## Run the local demo

From the checkout root, use Python 3.12 in two terminals. Start the hub in the first.

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m relay serve
```

In the second terminal, submit the example and inspect the proposed assignment.

```sh
source .venv/bin/activate
python -m relay submit examples/task.json --key demo-1
python -m relay work
```

On a fresh database the first worker poll prints `null`. Check the task, adapter and reason. Copy the returned task ID and full digest, including the `sha256:` prefix, into the next command.

```sh
python -m relay approve TASK_ID DIGEST
python -m relay work
python -m relay show TASK_ID
```

Expect `review` with a synthetic `no_change` result. Reusing the same key returns that task. Choose a new key for another run. To simulate Codex first, submit a copy of the example with the adapter order reversed. Use `reject` or `cancel` in place of `approve` to stop a pending task.

Stop the server with Ctrl+C. The loopback hub keeps SQLite state and separate CLI tokens in the ignored `.relay/` directory. Both tokens are readable by the same OS user. This is a single-user demo with no isolation against local processes running as you. Keep real repositories, credentials and sensitive data out of it.

Run `python -m pytest -q` for the prototype tests. See [benchmark instructions](benchmarks/README.md) for the deliberately failing inputs.

## Run a sandboxed worker

Phase 3 adds `relay-worker`, a Rust supervisor that runs each agent in a Linux sandbox (user, mount, PID and network namespaces) with a fresh clone of the project and an allowlisting egress proxy. It needs Linux with unprivileged user namespaces, Rust, `git` and a system `python3` with `pytest` for scoped tests (`sudo apt-get install python3-pytest` on Debian and Ubuntu). On Ubuntu 24.04, first allow user namespaces:

```sh
sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0
```

Build the worker, and start the hub as in the demo above if it is not running.

```sh
cargo build --release --manifest-path worker/Cargo.toml
python -m relay serve
```

In a second terminal, describe this machine to the worker. The two adapters are the deterministic mocks under the names the bundled examples ask for. Check that the sandbox works, which prints `"sandbox": "os_native"`, then start serving.

```sh
cat > .relay/worker.json <<EOF
{
  "worker_id": "desktop-a",
  "hub_url": "http://127.0.0.1:8765",
  "token_file": "$PWD/.relay/worker",
  "state_dir": "$PWD/.relay/worker-state",
  "tools": ["git", "python"],
  "projects": {"parser-demo": {"checkout": "$PWD"}},
  "adapters": [
    {"adapter": "claude-code", "kind": "mock", "account_alias": "personal"},
    {"adapter": "codex", "kind": "mock", "account_alias": "personal"}
  ]
}
EOF
worker/target/release/relay-worker probe --config .relay/worker.json
worker/target/release/relay-worker serve --config .relay/worker.json
```

In a third terminal, run the two-agent handoff through the sandbox. Each submission proposes `desktop-a`, because sandboxed workers rank ahead of the built-in mock worker while their heartbeat is fresh. The examples pin revision `d9a1dca`, so the checkout needs full history rather than a shallow clone.

```sh
source .venv/bin/activate
python -m relay submit examples/diagnose.json --key sandbox-1
python -m relay approve TASK_ID DIGEST
python -m relay show TASK_ID
python -m relay submit examples/reproduce.json --key sandbox-2
python -m relay approve TASK_ID DIGEST
python -m relay show TASK_ID
```

Each task reaches `review` within a few seconds of approval. The second shows `Parser reproduced the failure on 'red,green,'`, found by the Codex mock through the hub's memory API, which it reaches only through the sandbox's egress proxy. Stop `serve` with Ctrl+C. Configuration, adapters and security limitations are in [worker/README.md](worker/README.md) and the [worker protocol](docs/worker-protocol.md). If you run the worker as root, agents run as uid 65534, so the state directory and checkouts must be readable by that uid.

`python -m pytest -q tests/test_rust_worker.py` runs the end-to-end tests: the real hub and worker, the real sandbox, and fake `claude` and `codex` CLIs from `tests/fixtures/`. They skip when cargo or user namespaces are unavailable. No real Claude Code or Codex run is tested yet.

## Pair a second machine

A worker on another machine connects to a separate mutual TLS listener and gets its own device certificate. See the [pairing protocol](docs/pairing-protocol.md). On the hub, start both listeners. Use an address the worker can reach, ideally on a private network such as a tailnet, and grant workers only that port.

```sh
python -m relay serve --worker-listen 100.64.0.5:8766
```

The first `serve` creates the hub CA in `.relay/ca/` and prints the hub fingerprint. In a second terminal, create a pairing code for the worker's ID. It is valid for 10 minutes and works once.

```sh
python -m relay pair desktop-b
```

On the worker, set `hub_url` in `worker.json` to the printed `worker_url` and run the command `pair` printed:

```sh
relay-worker enroll --config worker.json --code CODE --hub-fingerprint FP
```

The worker prints a device fingerprint and an enrollment ID. Back on the hub, check that the fingerprint matches before you approve:

```sh
python -m relay devices
python -m relay devices approve ENROLLMENT_ID DEVICE_FINGERPRINT
```

Use `devices reject ENROLLMENT_ID` to refuse an enrollment and `devices revoke desktop-b` to cut a device off. Revocation expires its running leases at once. Safe tasks are re-planned and need approval again if their worker changes. A task that may have written project memory waits as `uncertain` until you resolve it with `python -m relay reconcile TASK_ID` (shows its handoffs and a digest) and `python -m relay reconcile TASK_ID DIGEST retry` or `fail`.

## A task from start to finish

Suppose you ask, “Investigate the failing parser test, fix it and have another agent review the patch.”

1. The coordinator checks which workers can read the project, run the test suite and use an approved provider. It proposes Claude Code for diagnosis and Codex for the fix. You can change either assignment.
2. Claude records a failing input, a hypothesis and the source revision. Codex retrieves that handoff and reproduces the failure in an isolated checkout.
3. Codex returns a patch and test evidence. A reviewer checks the diff against the original brief and flags any gaps. You decide whether to merge.
4. A future task can retrieve the accepted decision and its supporting evidence. Raw conversations stay on the originating machine by default.

For a local-only project, cloud agents are ineligible. If no suitable worker is online, the task waits and the dashboard explains why.

## System design

```mermaid
flowchart TD
  U[Owner dashboard or CLI] -->|Submit and approve| H[Hub on an owner-controlled machine]
  H --> P[Policy checks and scheduler]
  P --> Q[(Task queue and event log)]
  H --> M[(Project memory and artifacts)]
  A[Worker A] -->|Outbound authenticated session| H
  B[Worker B] -->|Outbound authenticated session| H
  A --> X[Local policy and sandbox]
  B --> Y[Local policy and sandbox]
  X --> C[Claude Code with account A]
  Y --> D[Codex with account B or local model]
```

**Manual** lets you pick an eligible worker. **Assisted** shows the assignment and waits for approval, which you can give from your phone. **Autonomous** dispatches within a policy you have already approved. All three modes enforce the same restrictions on data and actions.

Tasks can also start from a GitHub label, a pull request comment or a schedule, follow a reusable pipeline such as diagnose, fix and cross-provider review, and take short steering messages while they run.

| Where to start | What it covers |
| --- | --- |
| [Architecture](docs/architecture.md) | Routing, worker protocol, storage, memory and recovery |
| [Setup and usage guide](docs/setup.md) | Install, pair machines, sign in to agents, run tasks and troubleshoot |
| [Two devices on OAuth](docs/oauth-devices.md) | Why each device signs in for itself, how similar projects do it, and how to add a second device |
| [Always on](docs/always-on.md) | Keep the hub running, reach it from other devices, or move it to another computer |
| [Telemetry](docs/telemetry.md) | Chart task times, tokens and cost in Grafana or another OpenTelemetry tool |
| [SQLite or PostgreSQL](docs/database.md) | Move the hub's data to PostgreSQL, and back |
| [Many machines on subscriptions](docs/subscriptions.md) | How the hub balances plans, waits out limits and reacts to suspensions |
| [Working as a team](docs/team.md) | Members and roles, shared machines, the board, shared context and budgets |
| [Team sessions](docs/team-sessions.md) | Sharing a Relay Code machine for live sessions, and how each request is checked |
| [Put the team hub on a server](docs/team-hub-server.md) | HTTPS, PostgreSQL, backups |
| [Effort routing](docs/effort-routing.md) | How Auto classifies a task, picks the agent and effort, and climbs the effort ladder on failure |
| [Dashboard and phone approvals](docs/dashboard.md) | The console layout, shortcuts, browser login, passkeys, approval requests and notifier channels |
| [Security model](docs/security.md) | Device pairing, credentials, network boundaries and incident response |
| [Implementation plan](docs/roadmap.md) | Work packages, dependencies and release tests |
| [Adapter contract](docs/adapters.md) | How Claude Code, Codex and local models are run headless, failure categories and quota-aware routing |
| [Schemas](schemas/) and [examples](examples/) | Task, handoff, worker heartbeat, lease event and pipeline formats, validated in CI |
| [Benchmark](docs/benchmark.md) | The fixed task set and metrics used to judge routing and handoffs |
| [Decisions](docs/adr/README.md) and [open questions](docs/open-questions.md) | What has been decided, and what still needs a decision |
| [Reuse assessment](docs/reuse.md) | Candidate upstream projects and licensing checks |

The proposed v1 serves one owner across their own devices. Public hosting, multi-tenant access, automatic merging and account pooling are outside the first release.

## Checks

```bash
pip install "jsonschema[format]>=4.18"
python scripts/validate_examples.py   # every example matches its schema
scripts/check_mermaid.sh             # every Mermaid diagram renders
```
