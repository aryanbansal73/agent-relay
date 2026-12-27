# Working as a team

One hub is one organization. If nobody is invited, the hub works as it did before: you create, claim and approve everything yourself.

## Reaching the hub

Teammates need an address they can open. Put the hub behind HTTPS on a private network, for example with `tailscale serve`, and start it with that address:

    python -m relay serve --origin https://hub.example.ts.net --rp-id hub.example.ts.net

The hub still listens on 127.0.0.1 only. It accepts requests for that one extra host name. [Put the team hub on a server](team-hub-server.md) has the whole setup.

## People

Invite someone under **Team**. The link works once, for 7 days, and its code never reaches a server log. After joining, they add a passkey under **Settings** and use it to sign in. If they lose it, an owner can make a 5-minute sign-in link, which is recorded in the audit log.

| Role | Can |
|---|---|
| viewer | look at the projects they were given |
| member | also create, claim, approve and run tasks, share their own machines, add notes |
| maintainer | also manage every project, invite viewers and members, set budgets, pause dispatch |
| owner | everything, including roles, standing policies and triggers |

The full table of routes and roles is `relay/access.py`. A route that is not in it is for owners only.

## Projects

A project is private until you open it to the org. Standard work is visible to everyone in an open project. Restricted and local-only work always needs access given by name.

## Machines and accounts

- A machine belongs to whoever paired it. It runs other people's tasks only while its owner shares it, and only with a sandbox.
- A login counts as **personal** until the machine's owner marks it as an org API key. Personal logins run only their owner's tasks. If the login on the machine changes, it counts as personal again.
- A Claude or ChatGPT [subscription](subscriptions.md) is always personal: the hub refuses to mark it as an org account.
- The hub cannot verify what kind of account a login is. It relies on the machine's owner to say so.
- Work goes only to machines whose owner may see that project and data class.
- Pulling a machine out plans the waiting tasks again. It can also stop the ones running.

## Sessions

Members can also connect their own Relay Code and share its machine for live sessions, with the same roles, projects and budgets. See [team sessions](team-sessions.md).

## Tasks

A task moves through inbox, claimed, needs approval, approved, running, review and done. Creating a task claims it, unless you put it in the inbox.

- Whoever claimed a standard task approves it. A restricted task needs the passkey of a project maintainer, and a project can ask for two different people.
- A handover needs a note, which the next agent also gets. The plan needs a new approval. A task cannot change hands while an agent is running it, because the run may be on its claimant's own subscription.
- "Ask for changes" opens a follow-up task with the reviewer's words. The first task keeps its history.

## Shared context

Decisions, conventions and notes go into each new plan, so the approval covers exactly what the agent is told: at most 12 entries and 6,000 characters. A restricted entry only goes to restricted or local-only tasks. Only project maintainers add decisions and conventions. What an agent writes is not shared by itself: a reviewer's note joins the context when they accept the result.

A new entry does not undo approvals. Removing an entry makes plans that carry it, and have not started, again.

## Budgets

A member's daily budget and a project's daily budget hold back the next task once reached. Both count reserved plus reported spend per UTC day. A project's budget can only lower the hub's own cap.

## Not built yet

- Google or GitHub sign-in. Sign-in is by passkey.
- Team screens in the Android app. The app shows your own tasks and approvals, filtered by your access.
