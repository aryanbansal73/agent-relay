# Many machines on subscriptions

One hub hands out the tasks. Each machine runs them on a Claude or ChatGPT plan it is signed in to. The tokens stay on the machines: the hub sees only the account's name, its state and the token counts of finished runs.

Set each machine up with the [Claude](setup.md#use-your-claude-subscription) or [Codex](setup.md#use-your-chatgpt-plan-for-codex) steps, and give the login an `account_alias` (the [two-device design](oauth-devices.md) explains why each machine signs in for itself):

- **Same plan on two machines: same alias.** They share one limit, so the hub treats them as one account.
- **Different plans: different aliases.** Otherwise the hub thinks they share a limit.

## How a task finds a machine

1. The usual checks come first: project, tools, sandbox, data class, consent and budget.
2. If the routing profile for that kind of task prefers an agent, that agent goes first.
3. Among the subscriptions that are left, the one with the fewest open tasks wins. A tie goes to the one that used the fewest tokens in the last 5 hours, then to its least busy machine. The order of the task's allowed agents only decides what is still equal, or when an API key is also in the running.

A subscription runs at most 3 tasks at once over all its machines. Token counts include cached input for both Claude Code and Codex, so the two are compared alike.

## When a plan runs out

| What the provider says | What the hub does |
| --- | --- |
| Limit reached | Holds the account on every machine until the reset, then gives it one task at a time for 24 hours |
| Sign-in failed | Holds that machine's agent until you fix its token |
| Account suspended or disabled | Stops all your accounts with that provider, notifies you, and waits for you to press **Resume** on the Agents page |

Tasks in autonomous mode under a [standing policy](operator-protocol.md) move to another allowed provider by themselves, or wait for the reset and then continue. They do not move to a second account with the same provider, also when it has room. A plan you approved by hand names one machine, so it waits there. If its run had already started when the limit came, the new plan asks for your approval again.

After a suspension, too, work does not move to a second account with the same provider. Anthropic's [usage policy](https://www.anthropic.com/legal/aup) rules out using another account to get around a ban. Another provider's accounts keep working.

## Codex on macOS

Codex wraps each command in its own sandbox, which macOS refuses to start inside the worker's Seatbelt sandbox. Inside Seatbelt the worker therefore runs Codex with `--sandbox danger-full-access` and `--disable plugins` (plugins sync from github.com, which the proxy refuses). Checked with Codex 0.180.0 and a fake model: commands could read the job's files, edit the checkout and run its tests, but could not read `~/.ssh` or list your home folder, write outside the job's folders, or reach a host off the allowlist, directly or through the proxy. They could read the job's copy of the sign-in, and could reach `chatgpt.com` and `auth.openai.com`. On Linux and without a working sandbox Codex keeps `workspace-write`.

## What the hub cannot know

- How much of a plan is left. Providers tell the CLI only when a limit is reached, so balancing uses the hub's own counts. Your own use outside Relay is not counted.
- Whether a provider is about to act on an account. There is no such signal. The hub slows down after limits; it does not disguise or spread out usage to avoid being noticed.

A subscription runs only its owner's tasks, whoever else uses the hub. For team work use an API key.
