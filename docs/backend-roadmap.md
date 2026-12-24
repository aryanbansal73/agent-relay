# Backend roadmap

Status: accepted 2026-12-23. The status column is current as of 2026-12-25.

Agent Relay serves one owner with a handful of machines. One hub process handles that load, and
the core flow (plan, approve the exact digest, lease, run) is safest as one transaction in one
database. So this plan does **not** split the hub into many microservices. It pulls out a piece
only when a separate process buys a concrete security or reliability gain, and otherwise makes the
single hub sturdier.

Priority is value to the owner divided by effort and risk.

| # | Step | Why | Effort | Status |
|---|------|-----|--------|--------|
| 1 | Live updates stream (`GET /v1/stream`, server-sent events) | The dashboard and phone see changes in about a second instead of polling every 5 s | Small | Done |
| 2 | Instant phone push (UnifiedPush endpoint per phone) | Approval requests reach the phone in seconds, not up to 15 minutes, without a Google account | Small (hub), medium (app) | Done (app 0.2.0, with ntfy or another UnifiedPush app) |
| 3 | Certificate signer in its own process | A bug in the web-facing hub can no longer read the CA private key or mint worker certificates | Medium | Done (opt-in: `relay signer`) |
| 4 | Owner token in the macOS Keychain | Other programs running as you can't read the token from a file | Small | Done (opt-in: `relay owner-token to-keychain`) |
| 5 | Provider credential broker | The agent gets a short-lived proxy token, never the real API key | Medium (Rust worker) | Done for Claude subscription tokens (opt-in `credential.broker`); not possible for Codex's ChatGPT sign-in |
| 6 | One storage layer, then a Postgres option | One transaction across tasks, devices and memory, real backups, many workers at once | Large | Done (opt-in): [SQLite or PostgreSQL](database.md) |
| 7 | OpenTelemetry export | Traces and cost per agent and effort level in Grafana or similar; data for smarter routing | Medium | Done (opt-in): [telemetry](telemetry.md) |
| 8 | macOS sandbox | Lets a Mac run code tasks | Large | Seatbelt backend done; VM per job later |
| 9 | Hosted hub on an always-on box over Tailscale | Keeps running when the laptop sleeps | Small (docs, service files) | Done (setup only, needs a computer that stays on): [always on](always-on.md) |

## 1. Live updates stream

`GET /v1/stream` is an owner route (session cookie, phone token or owner token) that returns
`text/event-stream`. It sends pointers only, never plan or task content:

```
event: task
data: {"task_id": "...", "status": "running", "version": 2, "seq": 7}
```

The hub compares a small snapshot of the newest 200 tasks (status, plan version, attempts, latest
event number) whenever the store commits a write, and at least every 2 seconds so writes from other
processes are seen too. A comment line every 15 seconds keeps proxies from closing the connection.
The dashboard opens it with `EventSource` and re-renders on each event; if the stream drops it
falls back to polling every 5 seconds until it reconnects.

## 2. Instant phone push

A paired phone can register one [UnifiedPush](https://unifiedpush.org) endpoint with
`PUT /v1/mobile/push`, and remove it with `DELETE /v1/mobile/push`. UnifiedPush works with ntfy
(self-hosted or ntfy.sh) and other distributors, so no Google account or Firebase project is needed.

When an approval request is created, or a task reaches `review`, the hub POSTs a pointer to every
registered endpoint: `{"type": "approval_request", "task_id": "...", "request_id": "..."}`. No
title, project or plan goes through the push provider. The app then fetches details over its
authenticated connection.

Endpoint rules, to keep the hub from being used to reach your own network: `https` only, no
credentials in the URL, a host name (not an IP literal), and every address it resolves to must be
public or in Tailscale's 100.64.0.0/10 range. Loopback, link-local and private LAN addresses are
refused. Redirects are not followed, the timeout is 5 seconds and the response is ignored.

## 3. Certificate signer

`python -m relay signer --state .relay` runs a small process that owns `ca/` and listens on a
Unix socket (`.relay/signer.sock`, mode 0600). It answers three requests: the CA certificate,
sign a device CSR for a given worker ID, and sign the hub's server certificate. It refuses
anything else, and it logs every certificate it issues to `.relay/signer.log`.

Start it before the hub and run the hub with `--signer .relay/signer.sock`. The hub then never
opens the CA key. Run the signer as a different OS user (and give that user alone read access to
`ca/`) to get the full benefit. Without `--signer` the hub keeps today's in-process CA.

Chat channels sit beside phone push: `--ntfy-url`, `--telegram-token-file` with
`--telegram-chat-id`, and `--slack-webhook-file` send each approval request as a short pointer
(title, project, agent, spend cap, link). They read nothing back. Tokens come from files so they
never show in the process list or shell history.

## 9. Always-on hub

`python -m relay service [-- SERVE OPTIONS]` writes `~/Library/LaunchAgents/dev.agentrelay.hub.plist`
on macOS or `~/.config/systemd/user/agent-relay-hub.service` on Linux. Either starts `relay serve`
from this checkout at login, restarts it after a crash (not after a clean stop), sets umask 077 and
logs to `STATE/hub.log`. It writes the file and prints the load command; it starts nothing itself.
On an always-on Mac mini or Linux box on your tailnet, this is the whole deployment.

## Later steps

- **Keychain (4):** `relay/macos.py` already talks to `security`; store the owner token as a
  generic password and read it at start-up, with the file as a fallback on Linux.
- **Credential broker (5):** the worker's egress proxy injects the provider key into requests to
  the provider host, and the agent's environment gets a random placeholder.
- **Storage (6):** done as one interface over SQLite or PostgreSQL. Memory search uses Postgres
  full-text there. Vector search (pgvector) is not built.
- **macOS sandbox (8):** done first as a native Seatbelt backend (`worker/src/sandbox/macos.rs`,
  see "macOS sandbox" in the worker protocol): no access to your home folder, network only through
  the allowlisting proxy, a reaper that kills the job if the worker dies. It runs as your own user
  with no PID namespace, so it is weaker than Linux. The stronger option, a small Linux VM per job
  with Apple's Virtualization framework reusing the Linux sandbox inside, stays on the roadmap.
