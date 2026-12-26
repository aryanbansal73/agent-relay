# relay-worker

The worker supervisor for Agent Relay, in Rust (phase 3, plus the worker side of phase 4 pairing). It heartbeats to the hub, claims leases, checks them against its own local policy, runs one agent per lease inside a Linux sandbox, streams progress, renews the lease, enforces the wall-clock deadline, collects a patch and scoped test evidence in separate no-network sandboxes, and sends exactly one terminal event. The contract is [docs/worker-protocol.md](../docs/worker-protocol.md).

Adapters: `claude-code` (Claude Code headless stream-json), `codex` (`codex exec --json`), `local` (an OpenAI-compatible model on loopback, driven by `relay-worker local-agent`) and `mock` (`relay/mock_agent.py`, no model).

## Build and test

```sh
cd worker
cargo build --release
cargo test
```

The unit tests run the supervisor against a fake hub with a test-only host launcher, so they pass before the sandbox exists. That launcher is compiled only under `cfg(test)`. The real binary always uses `sandbox::spawn` and never falls back to host execution.

The Python side of the mock adapter is tested from the repository root with `python -m pytest -q tests/test_mock_agent.py`.

`python -m pytest -q tests/test_phase4_e2e.py` runs the real hub with its mutual TLS listener against the real binary (enrollment, renewal, revocation, unplug, two workers). `python -m pytest -q tests/test_rust_worker.py` runs the worker against the real hub through the real sandbox: the phase 1 and 2 exit tests, and the phase 3 checks that fake `claude` and `codex` CLIs (`tests/fixtures/fake_claude.py`, `tests/fixtures/fake_codex.py`) can prove. It builds the debug binary with cargo (or uses `RELAY_WORKER_BIN`) and skips when cargo or user namespaces are unavailable; `RELAY_REQUIRE_SANDBOX=1` turns those skips into failures, as in CI.

## Configuration

`relay-worker <command> --config worker.json`. The format is in [Worker configuration](../docs/worker-protocol.md#worker-configuration). Parsing is strict:

- Unknown fields are rejected, and each adapter name may appear once.
- `hub_url` is either `http://127.0.0.1:<port>` or `http://localhost:<port>` with `token_file` (the hub on this machine), or `https://<host>:<port>`, the hub's worker listener, with no `token_file` (another machine, mutual TLS; see [Enroll on another machine](#enroll-on-another-machine)). No path, query or user info is allowed in either form.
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
| `enroll --config FILE --code CODE --hub-fingerprint sha256:HEX` | Pair with a hub over TLS. Options: `--wait-seconds N` (default 600), `--force` (set an existing identity aside), `--resume` (keep waiting for a pending enrollment, no `--code`). |
| `local-agent` | The in-sandbox agent loop for `kind: local`. Not for direct use. |
| `session --spec FILE -- PROGRAM` | Run one interactive agent CLI in the sandbox. Relay Code uses it for linked work ([docs](../docs/linked-sessions.md)). |
| `sandbox-exec --spec FILE` | Run a sandbox spec directly, for debugging the sandbox. |

When `sandbox::probe()` fails, the worker reports `sandbox: none` and does not claim anything.

## macOS

The worker builds and runs on macOS with a Seatbelt sandbox (`src/sandbox/macos.rs`): no reads of your home folder outside the job, writes only in the job's directories, network only through the allowlisting proxy, and a reaper that kills the job if the worker dies. It is weaker than the Linux sandbox (same user, no PID namespace, metadata visible); details and limits are in [docs/worker-protocol.md](../docs/worker-protocol.md#macos-sandbox). `cargo test` runs `tests/sandbox_macos.rs` there, which checks those properties against temporary fixtures. Enrollment uses `/usr/bin/openssl` (LibreSSL) as is; the test CA uses Homebrew's OpenSSL 3 when installed.

## Enroll on another machine

A worker on another machine talks to the hub's worker listener over mutual TLS with its own device certificate. The protocol is [docs/pairing-protocol.md](../docs/pairing-protocol.md).

1. On the hub, the owner runs `python -m relay pair WORKER_ID`. It prints a pairing code (valid 10 minutes, usable once), the hub fingerprint (`sha256:...`) and the worker URL.
2. On the worker, set `"hub_url": "https://HUB:8766"` (the worker URL) in `worker.json` and remove `token_file`. The hub must be reachable on that port only, for example through a Tailscale grant.
3. Run

   ```sh
   relay-worker enroll --config worker.json --code ABCD-EFGH-IJKL-MNOP-QRST --hub-fingerprint sha256:...
   ```

   The worker creates `state_dir/identity/` (mode 0700), generates an EC P-256 key there (`key.pem`, mode 0600, made with `/usr/bin/openssl` and never sent anywhere), and sends a CSR with CN = `worker_id`. It trusts the hub only if the hub's TLS chain contains the CA with the pinned fingerprint and the server certificate verifies against that CA for the name `relay-hub`. It then prints the device fingerprint, `sha256:` of the CSR's public key.
4. On the hub, the owner checks that `python -m relay devices` shows the same device fingerprint and approves it with `python -m relay devices approve ENROLLMENT_ID DEVICE_FINGERPRINT`.
5. The worker picks up its certificate and the hub CA (`cert.pem`, `ca.pem`) and exits 0. If approval takes longer than `--wait-seconds`, it exits 3; run `relay-worker enroll --config worker.json --resume` to keep waiting. A rejected or expired enrollment exits 1 and removes the key; ask for a new code.

The pairing code, the enrollment ID and the key are never printed or logged. `enrollment.json` (mode 0600) records the worker ID, hub URL, both fingerprints and the state; it holds the enrollment ID only while the enrollment is pending.

After enrollment, `heartbeat`, `run-once` and `serve` use mutual TLS for every hub call: the device certificate and key from `state_dir/identity/`, the stored CA as the only trust anchor, server name `relay-hub` whatever host the URL names, TLS 1.3 only. On start the worker checks that `ca.pem` still has the pinned fingerprint and that `cert.pem` matches `key.pem` and names `worker_id`.

- **Renewal.** Before each heartbeat, when less than a third of the certificate's lifetime remains (8 hours of a 24 hour certificate), the worker generates a new key and CSR and sends `POST /v1/devices/renew`. The answer must carry the same CA and a certificate for the new key and `worker_id`. The new pair is written next to the old one, fsynced and renamed into place; an interrupted swap is completed or discarded on the next start. A failed renewal keeps the old pair, is logged without key material and is retried a minute later. An expired certificate cannot be renewed: enroll again.
- **Lost leases.** A lease that cannot be renewed before its `expires_at` (transport errors) is lost, and so is one the hub refuses at once: a 409 "lease no longer active" or, over mutual TLS, any 403 on an event or artifact request (revoked device): the agent is interrupted, killed after the grace period, its results are discarded and nothing more is sent for that lease, even when the hub becomes reachable again. Expiry is tracked from the claim's `expires_at`, so the worker's clock must agree with the hub's to within a few seconds (use NTP).
- **Memory access.** When a lease has a memory token, the supervisor starts a forwarder on a random `127.0.0.1` port for the job. It accepts only plain HTTP/1.1 `POST` requests to `/v1/memory/search`, `/v1/memory/artifact` and `/v1/memory/handoffs` carrying that lease's token, bounded in size (1 MiB requests, 4 MiB answers) and time, and forwards them over mutual TLS. Everything else gets 403. Its address is the agent's only egress destination and the `hub_url` in `job.json`; it stops with the job and refuses requests once the lease is lost.
- **No listening ports.** The worker opens outbound connections only. The memory forwarder is its only TCP listener and binds loopback; the sandbox's egress proxy uses a Unix socket.

To re-enroll (after revocation or to change the hub CA), get a new pairing code and run `enroll --force`, which moves the old identity to `identity.replaced-<time>`.

## Security limitations

- The provider credential is in the agent's environment, so a compromised agent can read it. The sandbox only lets it reach the configured provider endpoints, and the supervisor redacts the value from what it reports. Redaction only catches the literal value.
- Agent version checks run `binary --version` on the host, outside the sandbox, without credentials.
- The project checkout is cloned on the host with hooks and fsmonitor disabled and global and system git config ignored, before any agent code runs. Evidence commands (`git add`, `git diff`, `pytest`) then run on agent-modified files inside no-network sandboxes, so they are only as trusted as the agent's output.
- The supervisor starts the stop sequence `grace + 1` seconds before `wall_seconds`, each part capped at a quarter of `wall_seconds`, so the timeout report reaches the hub before the lease's own deadline. Short limits therefore get a short grace period.
- No seccomp filter and Linux only. See [Limitations](../docs/worker-protocol.md#limitations).
- Workers on the hub machine still use the shared worker token over loopback HTTP. Remote workers use device certificates whose keys are files with mode 0600, not OS keystore entries.
- Lease expiry is judged by the worker's own clock against the hub's `expires_at`, so large clock skew makes the worker stop late (clock behind) or early (clock ahead).
- Evidence collection (git diff, scoped tests) runs after the agent exits and sends no renewals, so evidence that takes longer than the lease loses the lease (the hub refused such uploads in phase 3 too).
