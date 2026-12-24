# Keep the hub running, and reach it from your other devices

By default the hub runs on one computer, only that computer can reach it, and it stops when that computer sleeps. This guide fixes both. It uses [Tailscale](https://tailscale.com), a private network between your own devices, so nothing is opened to the internet.

## Pick a computer

| Computer | Good for | Watch out for |
| --- | --- | --- |
| A small Linux box, an old laptop or a home server | Staying on all day | You look after it |
| A rented Linux server | Staying on without hardware at home | Your task history is on someone else's machine. Costs a few dollars a month |
| Your Mac | Trying it today | Other devices lose the hub when the Mac sleeps |

The hub does little work itself. The agents run on the worker machines, and each keeps its own Claude or ChatGPT sign-in. The hub computer never needs one.

## Set it up

1. Install Tailscale on the hub computer and on every device that should reach it, and sign in to the same account on each. In the Tailscale admin console, turn on MagicDNS and HTTPS certificates (DNS page). The computer's Tailscale name then appears in public certificate logs, so pick a name that gives nothing away.
2. On the hub computer, [install the hub](setup.md), then write its service. The command changes nothing that is running, and prints the commands that start it:
   ```sh
   python -m relay --state .relay service --tailscale
   ```
   Add more `serve` options after `--`, for example `-- --otlp-endpoint http://127.0.0.1:4318`. `--print` shows the file without writing it. If a service file already exists and differs, it is left alone.
3. Run the commands it prints. The service restarts the hub after a crash or a reboot. On a Mac it starts when you log in.
4. Open the address it prints on another device and [sign in](dashboard.md). Get the sign-in link on the hub computer: `python -m relay --state .relay dashboard --origin https://YOUR-HUB.ts.net`.
5. [Add your other machines](setup.md#7-add-another-machine-tailscale-style) and pair your phone.

What this opens, to your Tailscale network only: the dashboard over HTTPS (port 443, still behind its own sign-in) and the worker port 8766, which accepts only approved machines with a certificate. If other people share your Tailscale network, limit who can reach the hub with a [grant](pairing-protocol.md#network-grants).

## Move an existing hub to another computer

The state folder is the whole hub: tasks, machines, its identity and the owner token. Treat a copy like a password. Never run two copies at the same time, because both would hand out the same tasks.

1. Pause dispatch in Settings and let running tasks finish. Stop the hub and the workers.
2. Copy the state folder over the private network, readable only by you: `rsync -a --chmod=D700,F600 .relay/ you@NEW-HUB:agent-relay/.relay/`. If the hub uses [PostgreSQL](database.md), first run `python -m relay database to-sqlite`, and switch back on the new computer.
3. On the new computer, set up the service as above and start it. Check that your tasks and machines are there.
4. On each paired machine, change `hub_url` in `worker.json` to the new worker address and start the worker. It keeps its certificate and recognizes the hub by its identity, not its address. A worker that ran on the old hub computer with a `token_file` has to be [added as a machine](setup.md#7-add-another-machine-tailscale-style).
5. Register passkeys and pair phones again if the dashboard's address changed, because both belong to an address.
6. Resume dispatch. Remove the old hub's service, and delete its state folder once you are sure.

## Go back

`tailscale serve --https=443 off` closes the dashboard to other devices. Remove the service with `systemctl --user disable --now agent-relay-hub` on Linux, or `launchctl bootout gui/$(id -u)/dev.agentrelay.hub` on a Mac, and delete the file.
