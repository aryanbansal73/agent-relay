# Put the team hub on a server

A team needs a hub that stays on and that every member can reach. This guide moves it from your computer to a Linux server with HTTPS, PostgreSQL and backups. For only your own devices, [always-on.md](always-on.md) is shorter.

These steps were written from the code and the tests. They have not been run on a rented server yet.

## What it needs

- A Linux server with 2 GB of memory or more, and Python 3.12. The hub runs no agents. Members' machines do.
- An address: a domain name that points at the server, or [Tailscale](https://tailscale.com) if everyone in the team is on one Tailscale network. Tailscale is the safer choice, because the hub is then not on the internet at all.
- One hub only. Two copies on the same data are not supported.

The hub has no provider sign-in. It does hold the team's roles, tasks and logs, and requests pass through it, so treat the server as you would a source code host.

## 1. Install

As a user that is not root:

```sh
git clone YOUR-COPY agent-relay && cd agent-relay
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-postgres.txt
```

## 2. PostgreSQL

SQLite is enough for a small team. Choose PostgreSQL if you want backups while the hub runs, or already look after one.

```sh
sudo apt install postgresql
sudo -u postgres createuser relay
sudo -u postgres createdb --owner relay --encoding UTF8 --template template0 relay
```

If the hub's user is also called `relay`, `postgresql:///relay` connects through the local socket and needs no password. Keep PostgreSQL closed to the network. Moving the data is step 3; [database.md](database.md) has the details.

## 3. Move the hub

Follow [Move an existing hub to another computer](always-on.md#move-an-existing-hub-to-another-computer), up to starting it. Copy the whole state folder. It holds `session-signing.pem`, without which every machine of the team has to join again. Then, with the hub stopped, move the data:

```sh
.venv/bin/python -m relay --state .relay database to-postgres postgresql:///relay
```

For a new team, skip this step: an empty state folder is filled on the first start.

## 4. HTTPS

The hub listens on `127.0.0.1` only. Something in front of it takes HTTPS and passes requests on. Relay Code refuses to join a hub over plain HTTP, except on the same computer or a Tailscale network.

**Tailscale.** `python -m relay --state .relay service --tailscale` writes the service and prints the `tailscale serve` command. Go to step 5.

**A domain name, with [Caddy](https://caddyserver.com).** It gets and renews the certificate by itself. `/etc/caddy/Caddyfile`:

```
hub.example.com {
    reverse_proxy 127.0.0.1:8765
}
```

Open ports 80 and 443 in the firewall and no others. Leave the hub's own port and the worker port closed.

With nginx, turn buffering off, or live sessions and connected machines stall. It also needs a longer read timeout than its default minute for sessions that are quiet, and room for larger requests:

```
location / {
    proxy_pass http://127.0.0.1:8765;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_buffering off;
    proxy_request_buffering off;
    proxy_read_timeout 1h;
    client_max_body_size 64m;
}
```

## 5. Run it as a service

```sh
.venv/bin/python -m relay --state .relay service -- --origin https://hub.example.com --rp-id hub.example.com
```

It writes a systemd service and prints the commands that start it. The hub answers only to `127.0.0.1` and that one name. Run `loginctl enable-linger` once, so that it starts without anyone signing in.

Passkeys and phone pairings belong to an address. If the address changed, people sign in with a link from **Team → Sign-in link** and add a new passkey.

## 6. Point the machines at it

In Relay Code, on each machine that had joined at the old address: leave the team under **Settings → Teams**, join with a new code and the new address, and share again. The address is part of what a machine keeps, and it never follows a redirect with its token.

## 7. Backups

Back up two things, and keep them off the server:

- **The database.** `pg_dump --format=custom relay > relay.dump`, daily, from a timer. With SQLite, use [`relay.recovery backup`](recovery.md).
- **The state folder.** It holds the hub's identity, the owner token, `session-signing.pem` and `database-url`. Whoever has it can act as the hub, so encrypt it, for example with `age` or `restic`.

Try a restore before you depend on it: into an empty database, on another computer, with the server's hub untouched. After `relay.recovery restore`, dispatch is paused and every machine must join again and be shared again. This is on purpose, because a stolen archive must not bring back old access.

## 8. Updating

Pause dispatch, back up, `git pull`, install the requirements again and restart the service. The databases upgrade themselves. Team sessions that run on members' machines go on while the hub restarts.

## Check it

1. From another network, `https://hub.example.com/dashboard` opens and asks for a sign-in.
2. `http://` to the server's IP address, and ports 8765, 8766 and 5432, do not answer.
3. Two members join from two computers. One shares a project, the other starts a session there and sees it work live. If it only appears at the end, buffering is still on.
4. Stop the hub during a session. The session goes on, and the app says the hub does not answer. Start the hub, and it reconnects within a minute or so.
5. Remove a test member who has a session running. They can start nothing more.
