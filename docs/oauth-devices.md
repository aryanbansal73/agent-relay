# Two devices on OAuth: design

Written 25 December 2026. Sources were read that day, and the projects are cited at the commit we read.

## Summary

Every device signs in to its own Claude or ChatGPT plan with the provider's official command line tool. The sign-in stays on that device. The hub never receives it. Devices prove who they are to the hub with a certificate instead of an API token.

Relay already worked this way. What was missing was an easy way to sign a device in, and proof that two devices run together. Both are now built:

- `relay-worker login` signs a device in with one command and shows when a sign-in is about to end.
- A test enrolls two devices, signs one in to a Claude plan and the other to a ChatGPT plan, and has both work at the same time. It uses stand-ins for the two CLIs, so it proves our side, not the providers'.

One thing still blocks a real second device: the hub on the Mac listens only to the Mac itself. See [What is left](#what-is-left).

## Three connections, not one

"Connected through OAuth" covers three separate things. Mixing them up is where most designs go wrong.

![Two devices, each with its own sign-in, connected to one hub](img/oauth-two-devices.svg)

| Connection | Proves | How Relay does it |
| --- | --- | --- |
| Device to Anthropic or OpenAI | Whose plan pays for the run | OAuth, done by the official CLI on that device |
| Device to hub | Which machine is asking for work | A one-time pairing code, then a certificate that lasts 24 hours and renews itself |
| You to the dashboard | Who may approve | A one-time sign-in link, then a session, with passkeys for approvals |

Only the first one is the provider's OAuth. A Claude or ChatGPT login cannot serve as the login to our hub: Anthropic [does not let](https://code.claude.com/docs/en/legal-and-compliance) other apps offer it.

## How similar projects do it

We read the code or docs of seven open source projects.

| Project | Where the plan sign-in lives | How a second device connects | Take or avoid |
| --- | --- | --- | --- |
| [t3code](https://github.com/pingdotgg/t3code/tree/0401315) | On each host, through `claude auth login` or `codex login` | One-time pairing link, or a request with a code that you approve on a device you already use | **Take** both ideas. Closest to Relay |
| [Orbis](https://github.com/WGooold/Orbis/tree/4382389) | On each host, one config folder per account | QR pairing | **Take** the separate folder per account |
| [groundcrew](https://github.com/ClipboardHealth/groundcrew/tree/546913b) | On the host. One of its sandboxes keeps the key outside and adds it on the way out | Single machine | **Watch** the outside-the-sandbox part |
| [amux](https://github.com/mixpeek/amux/tree/bbdd58a) | On the host. It also reads Claude's token from the Keychain to ask how much of the plan is used | Its own server | **Avoid** using the token outside the official CLI |
| [Paradev](https://github.com/ParadevAI/Paradev/tree/b3a1953) | Its cloud stores the sign-in and renews ChatGPT's itself | Its cloud account | **Avoid** the storage. **Take** its rule: one ChatGPT sign-in, one holder |
| [Happy](https://github.com/slopus/happy/tree/ec72c10) | On the host. An optional `connect` command runs its own Claude OAuth and stores the result in its cloud | Key exchange by QR code, end-to-end encrypted | **Take** the QR idea. **Avoid** `connect` |
| [codex-orchestrator](https://github.com/christianreiss/codex-orchestrator/tree/2fe7a70) | A central server holds the sign-ins and hands them to machines | Install link per machine | **Avoid**. Much of its code exists to stop machines from signing each other out |

A fourth kind turns subscriptions into a shared API that rotates between accounts, such as CC-Router. We did not read these closely. That design routes requests through plan credentials, which Anthropic's rules exclude, so it is not an option for Relay.

### What we learned

1. **Do not share one sign-in between devices.** A ChatGPT refresh token works once. When one device renews it, every other copy stops working. OpenAI says the same: ["Do not share the same file across concurrent jobs or multiple machines."](https://learn.chatgpt.com/docs/auth/ci-cd-auth)
2. **The projects that share sign-ins pay for it.** codex-orchestrator warns that a reused Claude refresh token gets the whole sign-in revoked. It needs locks, leases and a single process allowed to renew.
3. **Let the official CLI do OAuth.** Happy and Paradev copy the CLIs' client IDs and run the flow themselves. That breaks when a provider changes it. Anthropic also says developers "may not collect, store, or intermediate" these credentials.
4. **Connecting a device should need no typing of secrets.** The best flow prints a short code on the new device, and you approve it on one you already use.

## The design

**One sign-in per device and plan.** The same plan on two devices means signing in twice, with the same `account_alias` on both, so the hub knows they share one limit.

**Claude.** `claude setup-token` opens the browser and prints a token that [lasts one year](https://code.claude.com/docs/en/authentication). The worker passes it to the unmodified Claude Code for each run.

**ChatGPT.** `codex login` writes a sign-in file that Codex renews as it runs. The worker gives each run a copy and saves the renewed one before reporting the result. It takes one task at a time (`slots: 1`), so two runs never renew the same sign-in.

**The hub knows names, not tokens.** It sees `claude-plan` or `chatgpt-plan`, whether the sign-in works, and token counts. It uses these to [spread the work](subscriptions.md).

| If this happens | Then |
| --- | --- |
| A device goes offline | Its running task is stopped and marked for you. Waiting tasks that may move go to the other device |
| A sign-in ends | That device's agent shows as signed out and gets no work. Run `relay-worker login` there |
| You lose a device | Revoke it on the hub, which cuts it off at once. **Also sign it out at Anthropic and OpenAI**: the hub cannot do that |
| You sign in again while a task runs | The new sign-in wins. The old run cannot overwrite it |
| The hub is offline | Devices get no new work. A running task stops when its lease cannot be renewed |

### What we chose not to do

- **No central token store.** It would be more convenient, and it would put every plan behind one break-in, against Anthropic's wording.
- **No proxy that shares a plan.** The same rules exclude it.
- **No second account to get around a limit or a ban.**

### Limits to know about

- **The agent can read its own device's sign-in.** Claude's token is in the run's environment and Codex's file is in its home folder. The sandbox only lets it reach the provider, which limits what a hostile repository could do with it. For Claude, the opt-in sign-in broker (`"broker": true`, see [setup](setup.md#use-your-claude-subscription)) keeps the token out of the sandbox; Codex has no such option. The longer design note, with how other projects on GitHub do this, is [design/multi-device-subscriptions.md](design/multi-device-subscriptions.md).
- **These plans are meant for you, personally.** Anthropic describes OAuth as for "ordinary use of Claude Code" and the limits as assuming "ordinary, individual usage". Your own tasks on your own devices with the official CLI fit that better than anything else here, but the provider decides, and can act without notice. OpenAI recommends API keys for automation.
- **We don't know how many sign-ins per plan a provider accepts.** Neither publishes a number that we found.

## Set up a second device

Do this once the hub is reachable from it. You need Rust, git and the CLI you want to use on that device.

1. **On the hub:** open **Machines**, click **Add machine**, name it, and click **Create pairing code**.
2. **On the new device:** write `worker.json` as in the [setup guide](setup.md#7-add-another-machine-tailscale-style). For the plan, use one of:

   ```json
   "credential": {"env": "CLAUDE_CODE_OAUTH_TOKEN", "file": "/home/you/.config/relay/claude/token"}
   "credential": {"env": "CODEX_AUTH_JSON", "file": "/home/you/.config/relay/codex/auth.json"}
   ```

3. **Connect it:** run the `relay-worker enroll` command the dashboard shows, compare the fingerprint, and approve it.
4. **Sign in:**

   ```sh
   relay-worker login --config worker.json --adapter claude-code
   relay-worker login --config worker.json --adapter codex            # opens a browser
   relay-worker login --config worker.json --adapter codex --device   # no browser here: shows a code
   ```

   Some ChatGPT workspaces must allow device codes first.
5. **Check and start:**

   ```sh
   relay-worker login --config worker.json --status
   relay-worker serve --config worker.json
   ```

Tokens are never typed as arguments, and `login` never prints them. Claude's own command does print its token once, so clear that terminal afterwards.

## What is tested

`tests/test_phase4_e2e.py::test_two_devices_signed_in_with_oauth_work_at_the_same_time` uses the real hub, the real worker and the real Linux sandbox. The Claude and Codex CLIs are stand-ins. It checks that:

- both devices enroll and work without an API key or hub token;
- both tasks are running at the same moment, and both finish;
- a pasted API key is refused, and a cancelled sign-in changes nothing;
- the renewed ChatGPT sign-in is saved on its own device;
- neither plan's tokens appear in the hub's databases or in any output.

Separately, one real Claude task and one real ChatGPT task have run on the Mac. **Not tested yet:** two physical devices, and the new `login` command against the real providers.

## What is left

1. **Make the hub reachable.** Put both devices and the hub on one private network such as Tailscale, and start the hub with `--worker-listen`. [Always on](always-on.md) does this with one command. Until then no second device can connect.
2. **Try it on two real devices**, one on each plan.
3. **Approve instead of pasting.** Let a new device show a short code that you approve on the dashboard or phone, as t3code does. This follows the OAuth device flow ([RFC 8628](https://www.rfc-editor.org/rfc/rfc8628)) for our own hub. Pairing codes work today, so this is comfort, not a blocker.
4. **Show sign-in end dates on the Machines page**, so a year-old Claude token does not run out unnoticed.
