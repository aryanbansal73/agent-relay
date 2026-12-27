# Team sessions

Members can connect their own Relay Code to the hub and share the machine it runs on. Others in the project can then watch sessions there, start them, and continue them. The people, roles, projects, budgets and the pause switch are the [team's own](team.md): there is no second set of permissions.

## Connect and share a machine

1. On the hub, open **Team** and choose **Connect Relay Code**. The code works once, for 10 minutes, and stands for you.
2. In Relay Code, open **Settings → Teams**, enter the hub's address and the code, and choose **Join**. Joining shares nothing.
3. Still there, switch on a project of the team. Pick which project on your machine it is, whether the team may work or only watch, how many sessions run at once, and which accounts they may use.

Your machine connects out to the hub, so it needs no open port. You need the Member role in a project to share a machine with it. A viewer can connect Relay Code to watch.

| Role in the project | Sessions |
|---|---|
| viewer | watch |
| member | also start and continue them, and stop their own |
| maintainer | also stop anyone's, answer what a session asks (for example whether code may be pushed), and set the project's budget |
| owner | everything a maintainer may, in every project, plus roles and policies |

No role gives full access to somebody else's machine. The most a machine can be shared for is Work, in a sandbox, on a copy of the project.

**Accounts.** Only a team or business seat, or an API key, can be shared. A personal subscription is for its owner's own work, so Relay Code does not offer it. The machine's owner says what an account is when Relay Code cannot tell.

**Budgets.** What sessions cost on an API key counts towards the person's and the project's daily budget, together with tasks. It is an estimate from public prices, and a running session can go over. A seat has no price for each message and counts as nothing. Once a budget is spent, or dispatch is paused, nothing new starts. Watching goes on.

**Restricted and local-only work** stays with the hub's tasks, which ask for a passkey approval. Sessions have no data class, so do not share a machine with a project whose content must not leave certain machines.

## Stopping

- **Unshare a project or leave the team** in Relay Code: new work is refused from that moment. You are asked whether running sessions finish or stop.
- **Remove a person** under **Team**: they and their machines are out at once, with the same question.
- **Disconnect a machine** under **Team**: its owner or a maintainer.
- **The hub is off**: running sessions go on. New requests wait in the app that asked. Direct links between a person's own machines do not use the hub and do not notice.

## What the hub knows

It keeps who started which session, its title, project, machine, state and cost. Requests and answers pass through it on their way between machines, so whoever runs the hub could read them. They are not stored. The hub never sees a provider sign-in.

## How a request is checked

1. The hub checks the person, the project and what is shared, then signs a permission for this one request. It names the person, project, accounts and level, and lasts one minute.
2. The machine checks the signature against the key it got when it joined, that the permission is for this machine and exactly this request, that it is in date, and that it was not used before.
3. The machine then holds the request to its owner's own share and to the short list of tools a team may use. It does this whatever the hub says, so a hacked hub gets no more than was shared.

The key is `session-signing.pem` in the state folder. Anyone who has it can speak for the hub to every joined machine, up to what each one shares. If it leaks, stop the hub, delete the file, start the hub, and join each machine again.

## For developers

`relay/team_sessions.py` holds the rules and `relay/team_sessions_api.py` the routes under `/v1/team-sessions`. A machine keeps `GET /inbox` open and gets one JSON object per line; it answers each request with a `POST /answers/{id}`. The other half is `apps/server/src/team` in Relay Code.

[Put the hub on a server](team-hub-server.md) once more than one computer should reach it.
