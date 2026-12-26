# Relay Mesh: machines that ask each other for coding sessions

Status: draft for discussion, 26 December 2026. Nothing here is built yet.

## 1. Goal

Run coding-agent sessions across several machines. Each machine has its own
subscriptions. Any machine can be both the one asking and the one doing the work.

- **Who may ask whom is a directed graph.**
  - A↔B: A may ask B, and B may ask A.
  - A→C: A may ask C, but C may not ask A.
- **The unit of work is a session, not a one-shot task.** A session is a Claude
  Code (or Codex) conversation you watch live, steer and follow up on later.
- **Daily use must be easy.** One app on desktop and phone, as quick as
  starting a chat, so the friction of today's build goes away.
- **It stays as secure as today.** Every session is sandboxed, tokens never
  leave their machine, and approval is still needed for anything risky.

Non-goals:

- Reselling tokens or exposing a plan as an API.
- Rotating between one person's accounts on the same plan to get around usage limits.
- A central cloud server that every machine depends on.

## 2. What already exists (the base layer)

| From | What we keep |
| --- | --- |
| Agent Relay (this repo) | Hub (FastAPI, PostgreSQL or SQLite); Rust worker with macOS Seatbelt or Linux namespaces; allowlisting egress proxy; the sign-in broker, so the Claude token never enters the sandbox; accounts and balancing; pairing; the phone app; OpenTelemetry |
| t3code (MIT), forked as **Relay Code** | The app: threads, live activity log, diffs with line comments, terminal, usage page, command palette, phone and desktop clients; drives agents through ACP |
| claude-swap (MIT), ideas only | Several sign-ins per machine; real 5-hour and 7-day usage per account; detecting a dead sign-in; safe sign-in rules (never `/logout`, add accounts in a private window, lock the credential file while Claude Code uses it) |

We do **not** take claude-swap's automatic switching between one person's
Claude accounts. See section 11.

## 3. Why the current UX does not fit

- You write a JSON task spec, then approve a plan digest for every task.
- The dashboard is a separate page from where you work.
- Setup takes about 10 manual steps: tokens, `worker.json`, plists, CODEX_HOME.
- Only one subscription per worker can run at a time, so the Mac needs two workers.
- The result is a text report or a patch. You can't follow up, and there's no
  diff view or PR button.

This design replaces those parts. The sandbox, proxy, broker, hub storage and
pairing stay.

## 4. Concepts

| Term | Meaning |
| --- | --- |
| **Node** | One machine running a hub and a worker. It has an identity key and a set of accounts. |
| **Account** | One sign-in to one plan on one node (Claude plan, ChatGPT plan, API key, local model). |
| **Grant** | A signed permission from the node that does the work: "node X may ask me for sessions, within this scope". |
| **Session** | A conversation with an agent, in its own worktree, on one node, under one account. It can be resumed. |
| **Request** | A signed message from one node asking another to start a session, or to send it a follow-up. |
| **Escalation** | Something a session wants to do that is outside its grant (push, new host, secret). It needs a person's yes. |

## 5. Architecture

```
 Relay Code app (desktop / web / phone)
        |  ACP + session API (local, or over Tailscale to your own node)
        v
 +------------------- Node A -------------------+        +---------- Node C ----------+
 | Hub: sessions, grants, accounts, audit, usage| <----> | Hub                        |
 | Worker(s): sandbox + proxy + broker          |  mTLS  | Worker(s)                  |
 | Accounts: Claude (A), ChatGPT (A)            |  over  | Accounts: Claude (C)       |
 +----------------------------------------------+  Tail- +----------------------------+
        ^                                          scale
        | mTLS                                     
        v                                          
 +------------------- Node B -------------------+
 | Hub, worker(s), accounts                     |
 +----------------------------------------------+
```

- Every node is the same software. There is no master node. "Master" or
  "worker" is only a role in one request.
- Nodes talk directly over Tailscale (or a LAN) with mutual TLS. Each side proves
  who it is with its node key.
- The app talks only to the node it belongs to. That node forwards requests to
  other nodes and mirrors their events back.

## 5a. Two ways to connect: direct links and a team hub

Decision (Aryan, 26 Dec 2026): build both. Use them for personal work and for team work.

| | Direct links (personal mesh) | Team hub (central) |
| --- | --- | --- |
| Who | Your own machines, or a few people who trust each other | An org: owners, maintainers, members, viewers ([team.md](../team.md)) |
| Permissions come from | Signed grants between two nodes (section 7) | Team roles plus per-project rules, held by the hub; the hub issues the grants |
| Path of a request | Node to node over Tailscale | Node to hub to node; the hub queues, routes and keeps the audit log |
| Works when | The two nodes can reach each other | Any node can reach the hub; nodes may be behind NAT |
| Typical use | A↔B on your Mac and desktop; A→C on a spare box | A shared fleet for a team's projects |

One node can do both at once. It can be in your personal mesh and also joined to
one or more team hubs. Every session records which one it came through, and the
app shows them as separate spaces: "Personal" and each team.

### How team permissions map to grants

- A team hub is a node with no workers of its own, unless you give it some. It
  holds the team roster, the projects, the machines shared with the team, and the
  team's policies.
- When a member shares a machine with a team, the machine gives the hub a grant
  whose subject is the team, not one person. The trust level, projects, accounts
  and budget are the most the team may use.
- The hub then hands out narrower **delegated grants** by role:
  - **viewer:** sees sessions, starts nothing
  - **member:** starts Read and Edit sessions on projects they belong to
  - **maintainer:** may also allow Edit and PR, set budgets, and approve escalations
  - **owner:** manages roles and policies
- Every delegated grant is signed by the hub and traces back to the machine's own
  grant. The machine checks the whole chain, so the hub can never give out more
  than the machine allowed.
- Restricted projects keep today's rules: access by name, a maintainer's passkey
  to approve, and optionally two people.
- Directional rules work the same way inside a team. Example: the team's CI box C
  accepts work from members, but its own sessions may not ask anyone else
  (`redelegate: false`, no outgoing grants).

### Personal and team accounts

- **Personal work** may use your own consumer plans, but only on your own
  machines (section 11).
- **Team work** runs only on accounts the machine's owner has marked as team
  accounts: Team or Enterprise seats, or API keys. A consumer Claude or ChatGPT
  login stays personal, and the hub refuses to use it for anyone else's session,
  as it does today.
- The routing order in section 9 applies within the space a request belongs to.
  A team session never falls back to a personal account.

### Where the team hub runs

- **Now, for testing:** on Aryan's Mac, as a second hub separate from the live
  one. It gets its own state folder, port and database, and listens on
  127.0.0.1 only. Two or three local test nodes play A, B and C, so nothing is
  opened to the network.
- **Later:** a small always-on server, such as a Linux VM, with PostgreSQL,
  TLS and backups. Team members reach it over Tailscale, or over the internet
  behind TLS. Moving to it is the existing `database to-postgres` step plus
  re-pointing the nodes. Grants stay valid, because they are tied to node keys,
  not addresses.

### Failure behaviour

- **The team hub goes down:** running sessions keep going on their nodes. New team
  sessions wait in each node's outbox. Personal direct links are not affected.
- **A direct peer goes down:** follow-ups wait, or the thread can be forked to
  another node (section 8.3).

## 6. Identity and pairing

- **Node key:** an Ed25519 key pair made at install and stored in the Keychain
  (macOS) or Secret Service (Linux). The node id is the key's fingerprint, shown
  as a short name plus 8 characters.
- **Pairing,** a new screen built on the existing pairing protocol:
  1. On A: Settings → Machines → Add. A shows a QR code and a 6-word code. They
     hold A's address and key fingerprint and expire after 10 minutes.
  2. On B: Add → Scan, or type the code. B shows A's name and fingerprint, then asks:
     - "Let A ask this machine for sessions?" with a trust level (section 7)
     - "Ask A for sessions?", which sends a request that A's owner approves on A
  3. Both sides store each other's key. Each side signs the grants it gives.
- Result: A↔B is two grants, one signed by each side. A→C is one grant, signed by C.

## 7. Grants

A grant is a small signed document. The node giving it stores it and enforces it.
The node receiving it keeps a copy only to show it in the app.

```json
{
  "grant_id": "g_7f3c…",
  "issuer": "node:C…",          // the node that will do the work
  "subject": "node:A…",         // the node allowed to ask
  "trust": "edit",              // read | edit | edit_pr
  "projects": ["agent-relay"],  // or ["*"]
  "accounts": ["claude", "chatgpt"],
  "max_concurrent": 2,
  "budget": {"sessions_per_day": 20, "usd_api_equivalent_per_month": 50},
  "redelegate": false,
  "expires": "2027-06-26T00:00:00Z",
  "signature": "ed25519:…"
}
```

Trust levels replace today's six checkboxes:

| Level | The session may | Always asks |
| --- | --- | --- |
| **Read** | Read the repo, run read-only commands | Any edit, push, new host, secret |
| **Edit** (default) | Edit and run tests in its sandbox worktree; return a branch or patch | Push, PR, new host, secret |
| **Edit and PR** | Also push its own branch and open a draft PR | Merge, new host, secret, another project |

- Revoking a grant takes effect immediately on the node that gave it. Running
  sessions under it are stopped.
- Budgets are counted by the node that gave the grant.
- A node always applies its own local limits as well, such as quiet hours and
  per-account caps. A grant can narrow them, but never widen them.

## 8. Sessions

### 8.1 Starting one

In Relay Code you type a prompt and pick:

- **Run on:** This Mac, B, C or Auto.
- **Account:** Auto, Claude or ChatGPT.
- **Project and branch:** filled in from the open repo.

If the session runs locally, the node starts it straight away.

If it runs remotely, A sends a request:

```json
{
  "request_id": "r_…",
  "from": "node:A…", "to": "node:C…", "grant_id": "g_7f3c…",
  "project": "agent-relay", "repo": "github.com/aryanbansal73/agent-relay",
  "base_commit": "a5dd757…",
  "prompt": "…", "account": "claude", "model": "default", "effort": "medium",
  "limits": {"wall_seconds": 3600},
  "chain": ["node:A…"],
  "signature": "ed25519:…"
}
```

C checks, in this order:

1. The signature.
2. The grant: it exists, isn't expired, and covers this project and account.
3. Concurrency and budget.
4. The chain (section 10).
5. Its own local policy.

If every check passes, the session starts with no person in the loop. If any
check fails, C answers with a clear reason, for example "C's Claude account is at
its 5-hour limit until 14:30".

### 8.2 Running

- The worker creates a git worktree at `base_commit`. It fetches the repo with
  C's own read access, or A sends a git bundle if C has none.
- The agent runs inside the existing sandbox with the egress allowlist:
  - Claude Code runs in `stream-json` mode through the sign-in broker.
  - Codex runs through `codex exec --json`, or the Codex app server.
  - Either agent can also be driven over ACP.
- Events stream back to A over a WebSocket and A stores a mirror: messages,
  commands, edits, tool calls, usage and limit events.
- **Steering:** a message typed while the agent is working goes in as the agent's
  next user input.

### 8.3 Follow-ups and resume

- The session lives on C. C keeps the agent's session id (`claude --resume <id>`,
  or the Codex thread id) and the worktree for 7 days by default.
- A follow-up from A is a new signed request with the same session id, checked
  against the grant again.
- If C is offline, the follow-up waits in A's outbox. A can fork the thread to
  another node instead. The new node gets a summary of the history, as t3code's
  portable handoffs do.

### 8.4 Results

- **Edit:** C commits the work on a branch in the worktree. A pulls it as a git
  bundle and shows the diff in Relay Code. You click "Apply to my repo" or
  "Open PR". The PR is opened from A with A's credentials.
- **Edit and PR:** C may push its own branch and open a draft PR with C's
  credentials, but never merge.
- No node ever writes to another node's checkout.

## 9. Accounts, usage and choosing a node

- A node may have several accounts, each with its own slot count (Claude 2,
  ChatGPT 1). One worker process serves all of them, replacing today's one
  worker per account.
- **Real usage.** The worker reads Claude Code's `rate_limit_event` (5-hour and
  7-day utilization and reset times) and Codex's rate-limit snapshot (primary and
  secondary used %). Nodes share these numbers in heartbeats, so every node sees
  how full each account is.
- **Dead sign-in.** A 401 or a refresh failure marks the account "needs sign-in"
  and sends a phone alert. No tasks fail silently.
- **Signing in from the app.** Settings → Accounts → Add runs the official
  sign-in (`claude setup-token`, or `codex login --device-auth`) in a terminal on
  that node. The token goes straight into the node's store, and the person never
  sees it.
- **Auto routing** picks among this node and the nodes that granted it, in order:
  1. allowed by the grant
  2. online
  3. a free slot on a matching account
  4. lowest real usage
  5. your preference (Prefer, Normal, Less often, Manual)
  6. data locality (the node already has the repo)
- **At a limit,** the composer shows the options: "waits until 14:30", "run on
  ChatGPT", or "run on B", if B is another machine of yours with its own account.

## 10. Delegation chains and loops

- Every request carries `chain`, the list of nodes it has passed through.
- A node refuses a request if:
  - it is already in the chain, or
  - the chain would be longer than 2, or
  - any grant along the chain has `redelegate: false`.
- So C can never pass A's work on to D unless both grants allow it. A cycle such
  as A → B → A is refused.

## 11. Terms of service (a design constraint)

- Consumer Claude and ChatGPT plans are for the account holder's own use. A mesh
  of your own machines, each with your accounts, is fine.
- If C belongs to someone else, running A's work on C's plan is account sharing.
  A grant to a node with a different owner must therefore use a Team or Enterprise
  seat, or an API key. The app marks such grants and refuses consumer plan
  accounts for them.
- One person's several accounts on the same plan are not pooled or rotated to get
  around limits. Routing at a limit waits, or picks a different plan.

## 12. Security model

| Threat | Defence |
| --- | --- |
| A peer sends a hostile prompt | The session runs sandboxed with only allowed hosts; the grant limits projects and trust; escalations need a person |
| A stolen app session | Pairing is per device; risky steps need a phone approval; the node can revoke devices |
| A compromised peer node | The giving node enforces the grant; you revoke it in one click; the budget caps the damage; the audit log shows what it did |
| Token theft from the sandbox | The broker keeps the real Claude token outside; Codex auth stays per node, mode 600 |
| Replay of a request | Each request has an id and a timestamp, and is signed; nodes reject duplicates and requests older than 5 minutes |
| A loop or fan-out | Chain checks and budgets |

Every request, grant change, escalation and session is written to an
append-only audit log on both nodes.

## 13. Data model (new tables)

| Table | Holds |
| --- | --- |
| `nodes` | id, name, public key, address, owner, last seen, preference |
| `grants` | grant JSON, issuer, subject, revoked_at |
| `accounts` | node, kind, alias, slots, state, usage snapshot, needs_sign_in |
| `sessions` | id, node, account, project, base_commit, agent session id, status, trust, grant_id, chain |
| `session_events` | session id, sequence number, type, payload (mirrored on the asking node) |
| `escalations` | session id, what, decided_by, decision |
| `outbox` | requests waiting for an offline node |
| `audit` | append-only log |

## 14. APIs

- **Node to node** (mTLS, signed bodies):
  - `POST /mesh/v1/requests`: start a session, or send a follow-up
  - `GET /mesh/v1/sessions/{id}/events?after=n`: a WebSocket stream
  - `POST /mesh/v1/sessions/{id}/stop`
  - `POST /mesh/v1/heartbeat`: live status, accounts and usage
  - `POST /mesh/v1/grants` (offer) and `DELETE /mesh/v1/grants/{id}` (revoke)
- **App to node:** ACP for the session itself, plus a small REST API for machines,
  grants, accounts and usage.

## 15. What gets replaced

| Today | After |
| --- | --- |
| JSON task spec and a plan-digest approval per task | A prompt in a thread; one approval per grant; escalations only when needed |
| The hub's task lease protocol for local workers | Kept inside a node, with sessions on top |
| One worker per subscription | One worker with slots per account |
| The dashboard | Relay Code; the dashboard stays as an admin page |
| Reports and patches | A live thread, a diff view, Apply and Open PR, follow-ups |

## 16. Build plan

1. **Sessions on one node.** Add the sessions and events tables and a session
   runner for Claude and Codex, with resume and steering. Expose them to Relay
   Code over ACP and keep the sandbox.
2. **Accounts.** Slots per account in one worker, real usage from limit events,
   dead sign-in alerts, signing in from the app, and pausing at a set threshold.
3. **Mesh identity and grants.** Node keys, pairing by QR code, signed grants,
   the trust levels, revocation and the audit log.
4. **Remote sessions.** Signed requests, the event stream, follow-ups, the outbox,
   and results as git bundles with Apply and Open PR.
5. **Routing and app.** Auto routing, a machines view, usage bars, and choices
   when an account is at its limit.
6. **Team hub.** Hub-issued delegated grants by role, team spaces in the app,
   team accounts only for team work, and an outbox while the hub is down.
7. **Hardening.** Budgets, replay protection tests, chaos tests (a node goes
   offline mid-session), and the terms check for grants across owners.

Each phase ends with end-to-end tests on two local nodes. Phase 4 also gets a
three-node test: A↔B, and A→C where C must refuse a request from A's peers.

## 17. Open questions

1. Answered: both personal direct links and team hubs (section 5a).
2. Answered: a request inside a grant runs right away. Escalations still ask.
3. Should a session at "Edit and PR" push and open draft PRs without asking?
4. Should results go back as a branch via GitHub, or as a git bundle to the
   asking node (the design's default)?
5. How long should the working node keep sessions and worktrees (default 7 days)?
