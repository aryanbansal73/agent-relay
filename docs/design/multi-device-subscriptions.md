# Design: many devices on plan sign-ins (OAuth), not API keys

The main document for devices on plan sign-ins is [docs/oauth-devices.md](../oauth-devices.md). This one is the longer design note behind it: the comparison with other projects, the evidence and the failure modes, as of 25 Dec 2026. This file is plain Markdown so it reads offline, in any editor, GitHub or Obsidian. The full architecture (diagrams, every component) is in [agent-relay-architecture.html](agent-relay-architecture.html), which also opens offline in a browser.

## The answer first

Two or more devices, each signed in to a Claude or ChatGPT plan, work with one hub today, and a new end-to-end test proves it for two devices on one Claude plan. Three rules make it safe:

1. **Every device signs in for itself.** Run `claude setup-token` or `codex login` on each machine. Never copy a token or `auth.json` between machines.
2. **Every sign-in is used only by the official CLI on that machine.** The worker runs Claude Code or Codex itself; the hub never sees or forwards a token.
3. **Same plan, same alias; different plan, different alias.** The hub then treats all devices on one plan as one account with one limit, and never moves work to another account to get around a limit or a ban.

## How it works

```
             ┌──────────────── Hub (one, on the always-on machine) ────────────────┐
             │ accounts = (owner, agent, account_alias)  →  one shared limit       │
             │ routing: fewest open tasks per account → fewest tokens in 5 h       │
             │          → least busy machine of that account                       │
             └───────▲──────────────────────────▲──────────────────────────▲───────┘
      heartbeat:     │ alias, state, login      │                          │  mutual TLS
      never a token  │                          │                          │  (device cert)
             ┌───────┴────────┐        ┌────────┴───────┐         ┌────────┴───────┐
             │ Device A       │        │ Device B       │         │ Device C       │
             │ claude.token A │        │ claude.token B │         │ codex/auth.json│
             │ alias: claude  │        │ alias: claude  │         │ alias: chatgpt │
             │ Claude Code    │        │ Claude Code    │         │ Codex          │
             │ in a sandbox   │        │ in a sandbox   │         │ in a sandbox   │
             └────────────────┘        └────────────────┘         └────────────────┘
```

- **Connecting a device.** The hub listens for workers with `--worker-listen` on a private address (Tailscale). `relay pair <id>` prints a code; on the device, `relay-worker enroll` sends a fresh key; the owner approves; the device then talks mutual TLS 1.3 with a certificate from the hub's CA, renewed automatically and revocable.
- **Signing in a device.** On each device: `claude setup-token` into `~/.relay-worker/claude.token` (mode 600, a year), or `CODEX_HOME=~/.relay-worker/codex codex -c cli_auth_credentials_store='"file"' login`. The worker reads the file at job time only and redacts it from everything it sends.
- **What the hub learns.** Per device and agent: `login: "subscription"`, the `account_alias`, `ready` or why not, and after each run the token counts. That is enough to group devices into accounts and balance them.
- **Placing work.** Devices with the same alias form one account (max 3 tasks at once across all of them). A second task goes to the device of that account that is not busy. Two different plans compete by open tasks, then by tokens used in the last 5 hours.
- **Limits and bans.** A limit holds the account on every device until the reset, then one task at a time for a day. A suspension stops every account at that provider and waits for the owner; work never moves to a second account at the same provider.
- **Keeping the token out of the agent's reach (Claude only).** With `"broker": true`, Claude Code inside the sandbox holds a random placeholder; the worker's proxy swaps in the real token on the way to `api.anthropic.com`. Anthropic documents gateways for subscription logins that forward `Authorization` and `anthropic-beta`, which is all the broker does. Codex can't: its ChatGPT sign-in must be a real file in the job that Codex renews itself.

## Per provider

| | Claude (Pro/Max) | ChatGPT (Plus/Pro) for Codex |
| --- | --- | --- |
| Sign-in per device | `claude setup-token` → `CLAUDE_CODE_OAUTH_TOKEN` | `codex login` (or `--device-auth` on a headless box) → `auth.json` |
| Same plan on two devices | Fine: each device gets its own token | Fine only with a separate login per device; one `auth.json` must never be used by two machines or parallel jobs, because Codex renews it as it runs |
| Who refreshes | Long-lived token, no refresh | Codex, after each run; the worker keeps the renewed file only if it is the same account |
| Token kept out of the sandbox | Yes, opt-in broker | No |
| Concurrency on one device | One job per worker slot | One job at a time per `auth.json`; run Codex as its own worker with 1 slot |

## What others on GitHub do, and why we don't copy them

| Project | Approach | What we take | What we refuse |
| --- | --- | --- | --- |
| [claude-coordinator](https://pypi.org/project/claude-coordinator/) | Board plus an agent server on each machine over Tailscale; headless `claude -p` in worktrees; SQLite state | Same shape: per-machine agent, Tailscale, worktrees. We add a sandbox, approvals bound to a plan digest and account-level balancing | — |
| [Tailscale Aperture passthrough](https://tailscale.com/docs/aperture/how-to/use-passthrough-mode/codex-subscriptions) | Each user's own ChatGPT plan through a gateway that never sees the login, identity from Tailscale | Identity from the private network, one sign-in per person, gateway sees requests not logins | — |
| [TeamClaude](https://github.com/KarpelesLab/teamclaude), [shunt-proxy](https://docs.rs/crate/shunt-proxy/), [maxpool](https://cdn.jsdelivr.net/npm/maxpool@1.20.2/README.md) | One local proxy holding several Claude Max logins, rotating to the next when one nears its limit | Per-account usage tracking | Rotating accounts to get past limits. maxpool's own README warns this can break Anthropic's terms |
| [auth2api](https://github.com/AmazingAng/auth2api), [CLIProxyAPI](https://github.com/topics/proxy-codex), [vibeproxy](https://github.com/fi3ework/vibeproxy) | Turn subscription logins into an API that any client can call | Nothing | Using a plan sign-in outside the official CLI. Anthropic's terms limit plan OAuth to Claude Code and its own apps ([legal and compliance](https://code.claude.com/docs/en/legal-and-compliance)); third-party use was blocked in early 2026 ([The Register](https://www.theregister.com/2026/02/20/anthropic_clarifies_ban_third_party_claude_access)) |
| [codex-multi-auth](https://raw.githubusercontent.com/ndycode/codex-multi-auth/main/README.md) | Several ChatGPT logins for the official Codex CLI, rotated on one machine | — | Rotation across accounts; one `auth.json` shared by parallel jobs ([OpenAI CI auth](https://developers.openai.com/codex/auth/ci-cd-auth)) |

The line we hold: **one person, their own plans, the official CLI on each of their own devices.** Balancing between devices and between different plans is fine; hopping accounts to escape a limit or a ban is not, and the hub is built so it can't.

## Evidence

- `tests/test_phase4_e2e.py::test_two_devices_on_one_claude_plan_share_one_account_and_split_the_work`: two enrolled Rust workers over mutual TLS, each with its own subscription token for the same plan. Both report `login: subscription`; `/v1/accounts` lists one account on both machines; two tasks land on the two machines, both finish, the account shows 2 runs and their tokens, and neither token appears anywhere in the hub's state.
- `tests/test_accounts.py`: balancing over accounts, the 3-task cap across machines, limits held on every machine, suspensions.
- `test_two_enrolled_workers_with_different_account_aliases_stay_apart`: devices can't act for each other.
- Live on the Mac (25 Dec): one real task each on the Claude plan and the ChatGPT plan, both finished.
- Broker: real Claude Code 2.1.251 against a fake provider; every request carried the real token and none the placeholder.

## Failure modes and what happens

| What goes wrong | What the system does |
| --- | --- |
| A device sleeps or loses the network | No heartbeat for 30 s: it gets no new work; its lease expires after 60 s and the task becomes uncertain, then retried or reconciled |
| A token expires or is revoked | That device's agent reports `auth_failed` and is held until the token file changes; other devices keep working |
| The plan hits its limit | The account is held on every device until the reset |
| Someone copies `auth.json` to a second device | Not prevented by code: both would renew the same login and one breaks. Rule 1 and the setup docs say never to |
| The hub is offline | Workers keep retrying; nothing runs; nothing is lost (SQLite, and Postgres once that lands) |

## Open items

- Turn on Tailscale on the Mac and start the hub with `--worker-listen` so a second device can connect.
- Run Codex as its own worker (`mac-codex`, prepared) so both plans can run at the same time.
- Optional: refuse a heartbeat whose Codex sign-in was last seen on another device (needs a fingerprint of the account id, not the token).
