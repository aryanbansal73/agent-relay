# relay-worker

The phase 3 worker supervisor for Agent Relay, in Rust. It heartbeats to the hub, claims leases, checks them against its own local policy, runs one agent per lease inside a Linux sandbox, streams progress, renews the lease, enforces the wall-clock deadline, collects a patch and scoped test evidence in separate no-network sandboxes, and sends exactly one terminal event. The contract is [docs/worker-protocol.md](../docs/worker-protocol.md).

Adapters: `claude-code` (Claude Code headless stream-json), `codex` (`codex exec --json`), `local` (an OpenAI-compatible model on loopback, driven by `relay-worker local-agent`) and `mock` (`relay/mock_agent.py`, no model).

## Build and test

```sh
cd worker
cargo build --release
cargo test
```

The unit tests run the supervisor against a fake hub with a test-only host launcher, so they pass before the sandbox exists. That launcher is compiled only under `cfg(test)`. The real binary always uses `sandbox::spawn` and never falls back to host execution.

The Python side of the mock adapter is tested from the repository root with `python -m pytest -q tests/test_mock_agent.py`.

`python -m pytest -q tests/test_rust_worker.py` runs the worker against the real hub through the real sandbox: the phase 1 and 2 exit tests, and the phase 3 checks that fake `claude` and `codex` CLIs (`tests/fixtures/fake_claude.py`, `tests/fixtures/fake_codex.py`) can prove. It builds the debug binary with cargo (or uses `RELAY_WORKER_BIN`) and skips when cargo or user namespaces are unavailable; `RELAY_REQUIRE_SANDBOX=1` turns those skips into failures, as in CI.

## Configuration

`relay-worker <command> --config worker.json`. The format is in [Worker configuration](../docs/worker-protocol.md#worker-configuration). Parsing is strict:

- Unknown fields are rejected, and each adapter name may appear once.
- `hub_url` must be `http://127.0.0.1:<port>` or `http://localhost:<port>` in phase 3.
- `local` endpoints must be loopback. `claude-code` and `codex` need `binary`, `tested_versions`, `egress` and `credential`.
- `credential.file` is read only when a job starts. Its value goes into the agent's environment as `credential.env` and is redacted from every event, artifact and log line. The worker token and lease memory tokens are redacted the same way.
- `keep_jobs: true` keeps `state_dir/jobs/<attempt_id>/` for debugging.
- A `mock` entry may set `relay_root`, the agent-relay checkout mounted read-only at `/opt/relay`. It defaults to the checkout the binary was built from.

Adapter state that must outlive one run, such as a rate limit until its reset or an auth failure, is kept in `state_dir/adapter-state.json`. Delete that file to clear it early. An auth failure also clears when the credential file changes.

## Commands

| Command | What it does |
| --- | --- |
| `probe --config FILE` | Probe the sandbox and adapter versions and print the heartbeat body. Sends nothing. |
| `heartbeat --config FILE` | Send one heartbeat and print the hub's answer. |
| `run-once --config FILE` | Heartbeat, claim at most one lease and run it. Prints the terminal event, or `null` when nothing was queued. |
| `serve --config FILE` | Heartbeat every 10 seconds and run leases up to `slots` at a time. SIGINT or SIGTERM stops new claims and waits for running jobs. |
| `local-agent` | The in-sandbox agent loop for `kind: local`. Not for direct use. |
| `sandbox-exec --spec FILE` | Run a sandbox spec directly, for debugging the sandbox. |

When `sandbox::probe()` fails, the worker reports `sandbox: none` and does not claim anything.

## Security limitations

- The provider credential is in the agent's environment, so a compromised agent can read it. The sandbox only lets it reach the configured provider endpoints, and the supervisor redacts the value from what it reports. Redaction only catches the literal value.
- Agent version checks run `binary --version` on the host, outside the sandbox, without credentials.
- The project checkout is cloned on the host with hooks and fsmonitor disabled and global and system git config ignored, before any agent code runs. Evidence commands (`git add`, `git diff`, `pytest`) then run on agent-modified files inside no-network sandboxes, so they are only as trusted as the agent's output.
- The supervisor starts the stop sequence `grace + 1` seconds before `wall_seconds`, each part capped at a quarter of `wall_seconds`, so the timeout report reaches the hub before the lease's own deadline. Short limits therefore get a short grace period.
- No seccomp filter, Linux only, and a shared worker token until phase 4. See [Limitations](../docs/worker-protocol.md#limitations).
