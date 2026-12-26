# Set up and use Agent Relay

This guide takes you from a fresh checkout to a dashboard where you hand tasks to Claude Code, Codex or a local model on your own machines, either by picking an agent yourself or letting Auto routing choose one.

**Status:** the hub, the dashboard, the routing logic and the sandboxed worker are tested against mock agents and fake CLIs. No run with a real Claude Code or Codex account has been tested yet, and the dashboard has been checked in headless Chrome, not on a phone. Keep real secrets and important repositories out of it until you have tried it on a throwaway project.

## 1. What runs where

| Piece | Where | What it does |
| --- | --- | --- |
| **Hub** (`python -m relay serve`) | One always-on machine you own | Holds tasks, plans them, enforces policy, serves the dashboard on `127.0.0.1:8765` |
| **Dashboard** | Your browser, on the hub machine or over a private network | Tasks, machines, agents, routing, costs and settings in one place |
| **Worker** (`relay-worker serve`) | Every machine that runs agents (Linux) | Heartbeats, claims approved tasks, runs one agent per task in a sandbox, returns a patch |
| **Built-in mock worker** | Inside the hub | Lets you try everything with no worker and no accounts |

## 2. Install the hub

You need Python 3.12 and git.

```sh
git clone https://github.com/aryanbansal73/agent-relay.git
cd agent-relay
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m relay serve
```

State goes into `.relay/` in the checkout (SQLite, tokens, the hub CA). It is ignored by git.

**On macOS you can keep the owner token in the Keychain** instead of `.relay/owner`, so other programs running as you can't read it from a file. Stop the hub, then:

```sh
python -m relay owner-token to-keychain
```

The file is replaced by `.relay/owner.keychain`, which only names the Keychain item. The hub, the CLI and `doctor` read the token from there, also when the hub runs as a launchd service, without a prompt. To go back: `python -m relay owner-token to-file`. Off macOS the token stays in the file.

## 3. Open the dashboard

In a second terminal on the hub machine:

```sh
source .venv/bin/activate
python -m relay dashboard
```

It prints a link like `http://127.0.0.1:8765/dashboard/login?code=…`. Open it. The link works once, for 5 minutes, and the session lasts 12 hours. Run the command again whenever you need a new one.

The tabs:

| Tab | Use it to |
| --- | --- |
| **Tasks** | See everything at a glance, approve or reject, and create tasks with **New task** (shortcut: `n`) |
| **Machines** | See which machines are online, add one with **Add machine**, approve joins, revoke a machine |
| **Agents** | See which agents (Claude Code, Codex, local models) are ready on which machine, and clear rate limits |
| **Routing** | Choose which agent and model each type of task prefers, set effort bounds, and try the classifier |
| **Costs** | Spend by project, agent, account or task, measured versus estimated |
| **Settings** | Pause all dispatch, register passkeys, see standing policies, sign out |

## 4. Try it with the mock agents

1. Click **New task**. Project `parser-demo`, objective `Fix the off-by-one in src/parser.py`. Watch the preview: it shows the detected type, difficulty, effort ladder and which agent would take it.
2. Leave Type and Effort on **Auto** and mode on **Assisted**, and click **Create task**.
3. On the task page, read the **Routing decision** card, then click **Approve**. (Tasks marked *restricted* need a passkey, see step 8. Use *standard* for this test.)
4. In a terminal run `python -m relay work` once to let the built-in mock worker take it. The task moves to **In review**.

## 5. Choose agents per type of task, or let Auto decide

Every task gets a **type** (docs, tests, bugfix, review, refactor, feature, investigate, ops), a **difficulty** from 0 to 100 and an **effort ladder** such as `low › high › xhigh`. How it decides, and the research behind it, is in [effort routing](effort-routing.md).

- **Auto (default).** Leave Type and Effort on Auto. The hub starts at the lowest effort that fits. If the agent reports it could not finish, the hub retries one rung higher, up to the profile's cap, without asking again, because you approved the whole ladder.
- **Pick per task.** In New task, set Type or Effort yourself. A fixed effort pins every attempt.
- **Pick per type.** On **Routing**, for each type set:
  - *Preferred agents*: for example `codex, claude-code` for bugfixes. The first eligible one wins. A task's own allowed agents still limit the choice.
  - *Models*: for example `claude-code=claude-sonnet-5-5, codex=gpt-6.1-sol`. Claude Code receives `--model`, Codex `-m`.
  - *Min and max effort*: for example reviews between `medium` and `high`.
- **Pick the agent yourself.** Choose **Manual** mode in New task. The task page then lists every agent and machine that passes the checks, and you click **Assign**.
- **No approval at all.** **Autonomous** mode runs tasks that fit a standing policy you approved. Create one with `POST /v1/policies` (see [operator protocol](operator-protocol.md)) and approve it.

## 6. Add a real worker on the hub machine

**On a Mac** the worker uses the built-in Seatbelt sandbox (see "macOS sandbox" in the [worker protocol](worker-protocol.md#macos-sandbox) for what it does and does not isolate). You need Rust and the agent CLIs. Build it the same way, point `projects` at a dedicated clone (not the copy you edit), and `relay-worker probe` should print `"sandbox": "os_native"` with `"os": "macos"`.

**On Linux** you need unprivileged user namespaces, Rust and the agent CLIs you want. On Ubuntu 24.04 first run `sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0`.

```sh
cargo build --release --manifest-path worker/Cargo.toml
```

Put each provider key in its own file readable only by you, for example `~/.config/relay/claude.key` with `chmod 600`. Claude Code runs in `--bare` mode, which uses an API key, not your subscription login. Then write `.relay/worker.json`:

```json
{
  "worker_id": "desktop-a",
  "hub_url": "http://127.0.0.1:8765",
  "token_file": "/path/to/agent-relay/.relay/worker",
  "state_dir": "/path/to/agent-relay/.relay/worker-state",
  "tools": ["git", "python"],
  "projects": {"my-project": {"checkout": "/path/to/my-project"}},
  "adapters": [
    {"adapter": "claude-code", "kind": "claude-code", "account_alias": "personal-claude",
     "binary": "/usr/local/bin/claude", "tested_versions": ["PUT `claude --version` HERE"],
     "ro_paths": ["/usr/local/lib/node_modules"], "egress": ["api.anthropic.com:443"],
     "credential": {"env": "ANTHROPIC_API_KEY", "file": "/home/you/.config/relay/claude.key"}},
    {"adapter": "codex", "kind": "codex", "account_alias": "personal-codex",
     "binary": "/usr/local/bin/codex", "tested_versions": ["PUT `codex --version` HERE"],
     "egress": ["api.openai.com:443"], "credential": {"env": "OPENAI_API_KEY", "file": "/home/you/.config/relay/openai.key"}}
  ]
}
```

Check and start it:

```sh
worker/target/release/relay-worker probe --config .relay/worker.json   # expect "sandbox": "os_native"
worker/target/release/relay-worker serve --config .relay/worker.json
```

The machine shows as **Connected** on the Machines tab, and its agents appear on Agents. The full configuration reference is in [worker/README.md](../worker/README.md).

### Use your Claude subscription

In `worker.json`, set the Claude credential's `env` and the file to keep the token in:

```json
"credential": {"env": "CLAUDE_CODE_OAUTH_TOKEN", "file": "/home/you/.config/relay/claude.token"}
```

Then sign in. This runs `claude setup-token`, which opens the browser and prints a token. Paste it when asked. It lasts a year, and `--status` shows how long is left:

```sh
relay-worker login --config worker.json --adapter claude-code
relay-worker login --config worker.json --status
```

- The token is yours alone. Only run your own tasks with it: leave the login marked personal, and never mark it as an org account. Anthropic [does not allow](https://code.claude.com/docs/en/legal-and-compliance) routing other people's requests through a subscription, so everyone brings their own login or API key.
- Tasks count against your plan's usage limits. The dollar cap still stops a run, but it is Claude Code's estimate, not a bill.
- The worker runs Claude Code in safe mode with no settings files and no MCP servers, because `--bare` ignores subscription tokens. Hooks, CLAUDE.md and skills in the checkout stay off either way.
- **Keep the token out of the sandbox (optional):** add `"broker": true` to that credential. Claude Code then gets only a random placeholder for the job and `ANTHROPIC_BASE_URL=http://anthropic.broker.relay`. The worker's egress proxy answers that name itself: it checks the placeholder, puts your real token in the `Authorization` header, changes nothing else, and sends the request over TLS to `api.anthropic.com` only. A wrong placeholder is refused and fails the job. Anthropic documents routing Claude Code through a gateway with a subscription login, as long as the gateway forwards `Authorization` and the `anthropic-beta` header ([LLM gateway](https://code.claude.com/docs/en/llm-gateway)); the broker does exactly that. Codex has no such option: its ChatGPT sign-in has to be a real file it renews itself, so it stays as it is.

### Use your ChatGPT plan for Codex

Codex keeps one sign-in file per machine, and renews it as it runs. Give the worker its own sign-in, apart from the one you use yourself:

```json
"egress": ["chatgpt.com:443", "auth.openai.com:443"],
"credential": {"env": "CODEX_AUTH_JSON", "file": "/home/you/.config/relay/codex/auth.json"}
```

**On macOS, Codex runs without its own sandbox.** Codex normally wraps each command it runs in a macOS sandbox of its own, and macOS cannot start one inside the worker's. So when the worker's Seatbelt sandbox is active, it starts Codex with `--sandbox danger-full-access`; on Linux, or anywhere the worker has no sandbox, Codex keeps `workspace-write`. The worker's sandbox still keeps Codex's commands out of your home folder (`~/.ssh`, keys, Desktop), lets them write only in the job's folders, and lets them reach only the allowlisted hosts through the proxy. What is lost is Codex's own per-command layer: a command can reach the plan's two OpenAI hosts and can change the job's copy of the sign-in, which the worker only keeps if it is for the same account. See [subscriptions](subscriptions.md#codex-on-macos).

```sh
relay-worker login --config worker.json --adapter codex   # add --device on a machine without a browser
```

Sign in again on every machine: OpenAI says not to [share one `auth.json`](https://learn.chatgpt.com/docs/auth/ci-cd-auth) between machines or jobs, so the worker needs `"slots": 1` with it. OpenAI recommends API keys for most automation, and this sign-in for trusted private use only.

**Codex and budgets:** the hub only gives a task with a dollar budget to an agent that can enforce a hard cap. Claude Code can (`--max-budget-usd`); the Codex CLI cannot, so in this version Codex takes tasks only on a ChatGPT plan, either as above or through the [macOS subscription route](macos.md). If you want Codex on paid API tasks with a soft cap, that is a policy change to make deliberately.

## 7. Add another machine, Tailscale style

Put the hub and your workers on one private network, such as a tailnet, and expose only the worker port to workers. [Always on](always-on.md) sets this up with one command and keeps the hub running.

1. Start the hub with the worker listener on its tailnet address:
   ```sh
   python -m relay serve --worker-listen 100.64.0.5:8766
   ```
2. On **Machines**, click **Add machine**, type a name such as `laptop-b` and click **Create pairing code**. The drawer shows the exact `relay-worker enroll` command, valid for 10 minutes.
3. On the new machine, build the worker, write a `worker.json` whose `hub_url` is the worker URL the drawer shows (no `token_file`), and run the command. It prints a device fingerprint.
4. Back on **Machines**, the machine appears under **Waiting to join**. Paste the fingerprint it printed and click **Approve**. A mismatch is refused.
5. Run `relay-worker serve --config worker.json` on the new machine. It renews its certificate automatically. **Revoke** cuts it off at once.

A sample tailnet policy is in the [pairing protocol](pairing-protocol.md).

**Keep the CA key out of the hub (recommended once other machines join).** Run the certificate
signer as its own process, ideally as a different OS user, and point the hub at its socket:

```sh
python -m relay --state .relay signer            # owns .relay/ca/, listens on .relay/signer.sock
python -m relay --state .relay serve --signer .relay/signer.sock --worker-listen 100.64.0.5:8766
```

The hub then keeps only its TLS server identity (in `.relay/tls/`) and asks the signer for every
certificate. The signer logs each one to `.relay/signer.log` and caps issuance at 60 device
certificates an hour. See the [backend roadmap](backend-roadmap.md#3-certificate-signer).

## 8. Approve from your phone

Serve the hub over HTTPS on a name your phone can reach (for example with `tailscale serve`), and start it with that name:

```sh
python -m relay serve --rp-id relay.your-tailnet.ts.net --origin https://relay.your-tailnet.ts.net --webhook-url https://your-notifier.example/hook
```

On **Settings**, click **Register a passkey**. When a restricted task needs approval, the hub posts a pointer-only message to the webhook. The link opens the approval page, which asks for your passkey. See [dashboard and phone approvals](dashboard.md).

The dashboard updates live over `GET /v1/stream`. A paired phone can also register a
UnifiedPush endpoint (from ntfy or another distributor) with `PUT /v1/mobile/push`, and the hub
then pushes a pointer the moment a task needs approval or reaches review. See the
[backend roadmap](backend-roadmap.md#2-instant-phone-push).

**Instant pushes without the app.** The hub can also send each approval request to ntfy, Telegram
or Slack. Messages carry only the title, project, agent, spend cap and the approval link, and
nothing sent back through them counts as approval. Put tokens in files only you can read:

```sh
python -m relay serve --origin https://relay.your-tailnet.ts.net \
  --ntfy-url https://ntfy.sh/relay-$(openssl rand -hex 12)            # subscribe to the same topic in the ntfy app
  # or: --telegram-token-file ~/.config/relay/telegram --telegram-chat-id 123456789
  # or: --slack-webhook-file ~/.config/relay/slack-webhook
```

On ntfy.sh the topic name is the only secret, so keep it long and random, or use a self-hosted
server with `--ntfy-token-file`.

**Keep the hub running.** `python -m relay service -- --worker-listen 100.64.0.5:8766` writes a
launchd agent on macOS (or a systemd user unit on Linux) that starts `relay serve` with those
options at login, restarts it if it crashes and logs to `.relay/hub.log`. It prints the one
command that loads it; stop any hub you started by hand first.

## 9. Day to day

- **Steer** a running task from its page: a short note such as "don't touch the lockfile". The agent acknowledges it, or the page says the agent cannot take mid-run input.
- **Stop** a task from its page, or **pause** all dispatch on Settings.
- **Rate limits** appear on Agents with their reset time. **Clear** lifts one early.
- **Costs** separates provider-measured spend from CLI estimates.
- **Ctrl or Cmd+K** opens the command palette to jump to any tab or recent task. `n` starts a task.
- The CLI still does everything: `python -m relay --help`.

## 10. Troubleshooting

Start with `python -m relay doctor` on the machine in question. It prints one line per check: Python version, hub state, whether the hub answers, whether `claude` and `codex` are on PATH and their versions, and whether `relay-worker` is built.

| You see | Do this |
| --- | --- |
| "No dashboard session" | Run `python -m relay dashboard` again and open the new link |
| A task stays **Queued** with "Pick an agent" or a reason | Read the reason on the task page. Usually no live machine serves the project, an agent is rate limited, or the budget cannot be enforced |
| Machine shows **Offline** | The worker has not sent a heartbeat for 30 seconds. Check `relay-worker serve` is running and can reach the hub |
| Agent chip is orange or red | Hover it: `rate_limited`, `auth_failed` (fix the key file) or `disabled` (add the CLI version to `tested_versions`) |
| Approve fails with "requires a passkey" | The task is restricted. Use **Send to phone** on its page, or set the task to standard data |
| `probe` says `sandbox: none` | User namespaces are blocked. See step 6 |

Run the tests with `python -m pytest -q` and `cargo test --manifest-path worker/Cargo.toml`.

## Use the hub from a chat app (ACP)

`python -m relay acp` makes the hub an agent for any app that speaks the
[Agent Client Protocol](https://agentclientprotocol.com). For Relay Code, run this once on the computer
the hub runs on, then restart the app:

```sh
python -m relay --state STATE acp --connect ~/.relay-code
```

It writes `agent-relay.json`, which holds the command to start the agent and never the owner token. In the
app, pick "Agent Relay" as the agent. Each message then becomes one task:

- The plan (agent, machine, project, access, limits) is asked in the chat. Nothing runs before you approve
  it there, on the dashboard or on your phone. The app's own "full access" mode does not answer this question.
- The run starts from the chat's folder as it is, with uncommitted files that Git does not ignore, and works
  on a copy in the sandbox. A finished patch is applied to the folder, whole or not at all.
- Closing the app stops the run it was waiting for.
- Every message is a new run. The agent gets a short note about the previous message, not the whole chat.

Limits: 2000 characters per message, no images, and the worker must run on the same computer as the chat's
folder, because its uncommitted state exists only there.
