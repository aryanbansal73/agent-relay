> Update after PR #9 merged into main. The notes below describe the earlier branch. See [recovery](recovery.md) for the current restore and signing workflow. The passkey challenge now includes the approve or reject decision.

# Handoff: state of the phase-3 branch (2026-12-19)

This note is for the next session that picks up the work. PRs #7 and #8 are merged into `main`. Branch `phase-3` is PR #9 against `main`.

## Done and tested

- **Phase 3**: Rust worker supervisor in `worker/` (Linux sandbox with user, mount, PID and network namespaces, allowlisting egress proxy, adapters for Claude Code, Codex, a local OpenAI-compatible model and the mocks), hub heartbeats, quota-aware routing, lease artifacts. Contract: [worker-protocol.md](worker-protocol.md).
- **Phase 4**: hub CA, pairing codes, device certificates, mutual TLS worker listener, renewal, revocation, safe reassignment and reconciliation on the hub; enrollment, mTLS client, renewal, lease-loss stop and memory forwarder on the worker. Contract: [pairing-protocol.md](pairing-protocol.md).
- **Phase 5**: everything in [operator-protocol.md](operator-protocol.md), on the hub (`relay/policies.py`, `budgets.py`, `control.py`, `modes.py`, `operator_api.py`, `pipelines.py`, `steering.py`, `triggers.py`, `traces.py`, `dashboard_api.py`, `sessions.py`, `passkeys.py`, `approvals.py`, static UI in `relay/dashboard/`) and on the worker (trace propagation, steering delivery through `/job/steering.jsonl`). The dashboard and passkey ceremonies are tested only with a software authenticator, never in a real browser.

Checks, from the repo root:

```sh
cargo test --manifest-path worker/Cargo.toml        # 118 tests
python -m pytest -q                                 # 319 tests, includes the real sandbox and phase 4 end to end
python scripts/validate_examples.py
```

The end-to-end tests need Linux with unprivileged user namespaces (`sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0` on Ubuntu 24.04), a system `python3` with pytest, and full git history (revision `d9a1dca`).

## Not proven yet

- No run with a real Claude Code or Codex CLI. Only fake CLIs in `tests/fixtures/`.
- Phase 4 now runs end to end, hub against worker, in `tests/test_phase4_e2e.py` (see [pairing-protocol.md](pairing-protocol.md#testing-notes)). Still unproven: two machines on separate networks, a hub restart while a lease runs, a worker offline for longer than its certificate lifetime, and rotating the hub CA.
- The dashboard in a real browser, and passkeys with a real authenticator.

## Open security findings (from a review with working proofs of concept)

**Status:** every finding in this table is fixed on `phase-3`, each with a regression test (see `git log`): sandbox `setsid`, no `/dev/tty` and a seccomp filter (C1, M1, L4), `O_NOFOLLOW` bounded reads of agent files (H1), host uid/gid 0 refused and `/proc/sys` read-only (H2), narrow mock binds (M2), resets clamped to 24 h plus `relay limits` / `relay clear-limits` (M3), per-worker tokens from `relay worker-token` (M4), proxy and forwarder connection caps and a whole-head deadline (M5), sized tmpfs and read-only `/dev` (M6), strict request framing (L1), `lstat`-based sweep (L2), private job directories (L3). The worker now refuses git older than 2.45.1 unless `RELAY_WORKER_ALLOW_OLD_GIT=1`. The sandbox also forbids nested namespaces, so an agent CLI that builds its own sandbox will not work inside it.

| ID | Severity | Where | Problem | Fix |
| --- | --- | --- | --- | --- |
| C1 | Critical | `worker/src/sandbox/init.rs` (binds `/dev/tty`), `spawn.rs` (no `setsid`) | The sandbox keeps the supervisor's controlling terminal, so `ioctl(TIOCSTI)` injects commands into the host shell | `setsid()`, no `/dev/tty`, seccomp deny TIOCSTI and TIOCLINUX |
| H1 | High | `worker/src/supervisor.rs` (Codex report file read) | Host-side read follows an agent-made symlink in `$HOME`, uploading host files; a FIFO hangs the job | `openat` with `O_NOFOLLOW`, regular files only, bounded read; audit all host reads of agent-writable paths |
| H2 | High | `worker/src/sandbox/mod.rs`, `init.rs` | A sandbox mapped to host uid 0 can write `/proc/sys` (for example `core_pattern`) | Refuse uid and gid 0 in `spawn`, read-only or masked `/proc/sys` and friends |
| M1 | Medium | sandbox | Session keyring inherited | Join a fresh session keyring, seccomp deny keyctl |
| M2 | Medium | `worker/src/config.rs`, `adapters/mock.rs` | Mock adapter binds the whole checkout, exposing `.relay/` tokens | Bind only `relay/` and `benchmarks/` |
| M3 | Medium | `worker/src/util.rs`, `relay/store.py` | Agent-supplied `resets_at` can disable an adapter until year 4000, no way to clear | Clamp to now + 24 h on both sides, owner command to clear limits |
| M4 | Medium | `relay/api.py` | Shared worker token lets any holder act as any local worker | Per-worker tokens bound to a worker ID |
| M5 | Medium | `sandbox/proxy.rs`, `init.rs` | Unbounded proxy and forwarder threads, per-read rather than per-head timeouts | Connection caps, request-head deadline |
| M6 | Medium | `sandbox/init.rs` | tmpfs mounts unsized, `/dev` writable | `size=` on tmpfs, read-only `/dev` |
| L1 | Low | `sandbox/proxy.rs` | Pipelined requests and bare-LF headers forwarded | Reject bare CR/LF, one request per connection |
| L2 | Low | `sandbox/spawn.rs` | Stale runtime-dir sweep follows symlinks in `/tmp` | Fixed: `fstatat` without following, real directory owned by the euid (or the mapped agent uid), `O_NOFOLLOW` open plus fstat recheck, `unlinkat` relative to that fd |
| L3 | Low | `supervisor.rs` | Job directories world-readable | Fixed: job tree is 0700 and job files 0600; with a root supervisor the tree is chowned to the mapped uid and only `state_dir` and `jobs/` are 0711 (traverse, no listing) |
| L4 | Low | sandbox | No seccomp, nested namespaces allowed | Seccomp filter |

Also: redact or validate agent-supplied `handoff_id` and `resets_at`; drop `safe.directory=*` from the host clone and require git 2.45.1 or later; let a `ready` heartbeat lift a hub `auth_failed` limit. Done on `p3-security-rest`: a claim whose attempt ID matches a running job is refused (same lease: skipped silently; another lease: a non-retryable `failure` for that lease only, nothing launched), and the lease is renewed during evidence collection until the terminal event.

## Suggested next steps, in order

Steps 1 to 3 of the previous list (security fixes, phase 4 end to end, phase 5) are done.

1. Test with real Claude Code and Codex CLIs on dedicated test accounts.
2. Open the dashboard in a real browser and register a real passkey; approve a restricted task from a phone.
3. Two machines on separate networks (for example over Tailscale), including a hub restart while a lease runs and a worker offline longer than its certificate lifetime.
4. Decide on Codex and budgets: per the contract, only adapters that enforce a hard cap (`claude-code`, local, mocks) may take a task with `max_cost_usd > 0`, so a cloud `codex exec` adapter never receives a task in v1. If that is not intended, add a hard-cap capability to the heartbeat.
5. The passkey challenge covers request, digest and nonce but not the approve/reject choice (see docs/dashboard.md); consider binding the decision into the challenge.
