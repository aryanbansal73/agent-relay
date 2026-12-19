# Handoff: state of the phase-3 branch (2026-12-19)

This note is for the next session that picks up the work. Branch `phase-3` is stacked on PR #8 (`codex/scoped-handoffs`), which is stacked on PR #7 (`codex/local-task-loop`). No pull request is open for `phase-3` yet.

## Done and tested

- **Phase 3**: Rust worker supervisor in `worker/` (Linux sandbox with user, mount, PID and network namespaces, allowlisting egress proxy, adapters for Claude Code, Codex, a local OpenAI-compatible model and the mocks), hub heartbeats, quota-aware routing, lease artifacts. Contract: [worker-protocol.md](worker-protocol.md).
- **Phase 4**: hub CA, pairing codes, device certificates, mutual TLS worker listener, renewal, revocation, safe reassignment and reconciliation on the hub; enrollment, mTLS client, renewal, lease-loss stop and memory forwarder on the worker. Contract: [pairing-protocol.md](pairing-protocol.md).
- **Phase 5**: contract only, [operator-protocol.md](operator-protocol.md). No code.

Checks, from the repo root:

```sh
cargo test --manifest-path worker/Cargo.toml        # 92 tests
python -m pytest -q                                 # 116 tests, includes the real sandbox end to end
python scripts/validate_examples.py
```

The end-to-end tests need Linux with unprivileged user namespaces (`sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0` on Ubuntu 24.04), a system `python3` with pytest, and full git history (revision `d9a1dca`).

## Not proven yet

- No run with a real Claude Code or Codex CLI. Only fake CLIs in `tests/fixtures/`.
- Phase 4 now runs end to end, hub against worker, in `tests/test_phase4_e2e.py` (see [pairing-protocol.md](pairing-protocol.md#testing-notes)). Still unproven: two machines on separate networks, a hub restart while a lease runs, a worker offline for longer than its certificate lifetime, and rotating the hub CA.
- Two machines on separate networks.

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

1. Fix C1, H1, H2, then the rest of the table, each with a regression test.
2. Run phase 4 end to end: real hub `serve --worker-listen` plus real `relay-worker enroll`, heartbeat and run-once over mutual TLS, unplug mid-task, revoke mid-task, renewal with a short certificate lifetime, two workers with different account aliases.
3. Build phase 5 from [operator-protocol.md](operator-protocol.md): modes and policies, budgets, pause and stop, pipelines and costs; steering, triggers and traces; the dashboard, sessions and passkey approvals.
4. Test with real Claude Code and Codex CLIs on dedicated test accounts.
