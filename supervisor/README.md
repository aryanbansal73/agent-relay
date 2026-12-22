# Offline macOS supervisor

Build with `cargo build --release --locked` from this directory. On Apple Silicon macOS with Homebrew Python 3.12, run `cargo test --locked`. The tests use synthetic private files, live loopback and Unix listeners and child PID checks. The Linux build rejects invocation. The macOS binary requires [sandbox-exec](https://keith.github.io/xcode-man-pages/sandbox-exec.1.html), a deprecated system tool. Re-run the tests after OS or runtime upgrades.

```sh
job=$(mktemp -d)
target/release/relay-supervisor "$job" 5 /opt/homebrew/bin/python3.12 -IS -c 'print("offline")'
rmdir "$job"
```

Pass a fresh worker-owned private directory, a wall timeout in whole seconds from 1 to 3600, an absolute executable and its arguments. The trusted caller must select the executable, check all input digests, copy only approved regular files and prevent concurrent workspace changes. Supply pipes or /dev/null as standard streams. Never include credentials in arguments, files or streams. Treat output as untrusted, including paths created during a run. Use a new directory per step.

The embedded default-deny Seatbelt profile grants workspace read/write, read access to named system and Homebrew runtime trees, and execution of the selected program (including the Python framework launcher). Network, host socket access, fork and spawning children are denied. The supervisor clears the child environment, closes extra descriptors on exec, redirects HOME and TMPDIR to the workspace and preserves standard streams. No fallback runs a command outside Seatbelt.

The supervisor enforces a wall deadline and sets CPU seconds equal to the requested timeout, 128 file descriptors, zero core file size and a 64 MiB limit per output file. It samples resident memory every 20 ms and kills the child above 4 GiB. Timeout returns 124, setup errors 125, handled cancellation 130 and excess RSS 137. Otherwise the child exit code or 128 plus its terminating signal is returned. Codes can overlap. Child stderr passes through. Only trusted calls may choose what is logged.

## Prototype limits

- This prototype runs as the current non-root account. A dedicated worker identity, a trusted host and a clean private job directory are deployment responsibilities.
- RSS polling can overshoot. There is no hard aggregate disk, RAM, thread or pipe output quota. Decline workloads that depend on those guarantees. This profile is for the pinned synthetic demo.
- SIGINT, SIGHUP and SIGTERM trigger child termination and reaping. SIGKILL of the supervisor or host failure can interrupt cleanup. A service manager must handle that case.
- The default profile supports CPU inference. There is no network-enabled mode or credential broker. Revalidate the runtime paths and tests before supporting another platform.
