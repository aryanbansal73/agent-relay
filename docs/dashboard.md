# Dashboard and phone approvals

The dashboard is static HTML, CSS and JavaScript served by the owner listener at `/dashboard/` ([ADR 0004](adr/0004-dashboard-static-no-build.md)). The contract is in the [operator protocol](operator-protocol.md#dashboard).

## Signing in

```bash
python -m relay dashboard          # prints http://127.0.0.1:8765/dashboard/login?code=...
```

The code is valid 5 minutes and works once. Opening the link sets an `HttpOnly`, `SameSite=Strict` cookie (path `/`, 12 hours) and redirects to the dashboard, which fetches its CSRF token from `/dashboard/session`. Use `--origin` to print another origin in the link. Codes and sessions are stored hashed in `hub.sqlite.dashboard.sqlite`, next to the hub database.

Every owner route accepts the owner bearer token or a session. A session request that changes state must carry `X-CSRF-Token`, and an `Origin` header, if sent, must be the hub's own origin. Bearer requests with an `Origin` header are still refused.

## Layout

One console with six tabs, styled after the Tailscale admin console. It follows the system light or dark theme; the command palette can switch it.

| Tab | What it does |
| --- | --- |
| Tasks | Counts, search and status filters, inline Approve and Reject, and each task's routing decision, pipeline, activity, artifacts, trace, cost, manual agent pick and steering |
| Machines | Live heartbeats, paired devices, machines waiting to join (check the fingerprint, then approve), Revoke, and Add machine with a pairing code |
| Agents | Each adapter, the machines that offer it, and usage limits you can clear |
| Routing | The per-type profiles (preferred agents, model, effort floor and cap), a classifier you can try, and how Auto decides ([effort routing](effort-routing.md)) |
| Costs | Measured and estimated spend by project |
| Settings | Pause all work, passkeys, standing policies, sign out |

**New task** (`n`) opens a composer with a live routing preview. Access presets (Read only, Edit and test, Full) set the allowed actions in one click, and Ctrl or Cmd+Enter creates the task. The Activity card can show all events, only problems, or only the final result; the choice is kept in the browser.

Keyboard: Ctrl or Cmd+K (or `/`) opens the command palette to jump to any tab or recent task, `n` starts a task, `g` then `t`, `m`, `a`, `r`, `c` or `s` jumps to a tab, and Escape closes a drawer. Live pages refresh every 5 seconds unless you are typing, a drawer is open, or you opened a section yourself.

The palette, access presets and activity filter are borrowed from [t3code](https://github.com/pingdotgg/t3code), as is the idea behind `python -m relay doctor`, which checks a machine for hub state, a reachable hub and installed agent CLIs.

## Passkeys and phone approvals

Start the hub with the relying party and origin the browser sees:

```bash
python -m relay serve --rp-id relay.example.ts.net --origin https://relay.example.ts.net --webhook-url https://hooks.example/relay
```

1. In the dashboard open Passkeys and register one (`POST /v1/passkeys/register/begin` and `/finish`). ES256 only, `none` attestation, user verification required. Registration needs a dashboard session.
2. When a task enters `awaiting_approval` the hub records an approval request (15 minutes) for its current digest. The `dashboard` channel always shows it. The `webhook` channel POSTs a pointer: `{"type", "request_id", "title", "project", "assignment", "max_cost_usd", "url"}`. Telegram and Slack are stubs that send nothing. Nothing received back through a channel counts as approval.
3. The link opens `/dashboard/approve/<request_id>`. The page fetches the summary and a one-time nonce (`GET /v1/approvals/<request_id>`), asks the passkey to sign the challenge `SHA-256(request_id || digest || nonce || decision)`, and posts the assertion to `POST /v1/approvals/<request_id>`.
4. The hub checks the signature (over `authenticatorData || SHA-256(clientDataJSON)`), challenge, origin, RP ID hash, user presence and verification, and the sign count (it must increase; a credential that always reports 0 is accepted only while it stays at 0). Then it records the decision against the request's digest. If the plan changed or the request expired, the decision is refused with 409. `POST /v1/tasks/<id>/approval-requests` issues a fresh request for the current digest.

Approving a task with classification `restricted` is refused from a dashboard session (403): use the approval page. The CLI with the owner token is unchanged.

The challenge includes the decision, so an approve signature cannot be replayed as a reject or the other way round. Still serve the hub over TLS to phones, so the page and its nonce cannot be tampered with in transit.
