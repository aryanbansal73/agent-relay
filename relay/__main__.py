"""Run from the checkout with python -m relay."""
import argparse
import asyncio
import json
import logging
import os
import re
from pathlib import Path
import secrets
import sys
from urllib.parse import urlsplit

import httpx
import uvicorn

from . import budgets, db as dbs, operator_cli, owner_token, pipelines
from .api import SLUG, create_app, worker_token_for
from .approvals import notifiers_from
from .triggers import ensure_secret
from .worker import run_once

DEFAULT_WORKER_LISTEN = "127.0.0.1:8766"


def _version(binary):
    import shutil
    import subprocess
    path = shutil.which(binary)
    if not path:
        return None
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=10)
        return (out.stdout or out.stderr).strip().splitlines()[0] if (out.stdout or out.stderr).strip() else path
    except (OSError, subprocess.TimeoutExpired):
        return path


def doctor(state, port):
    """Print one line per check, like t3code's provider health checks. Exit 1 if a required check fails."""
    rows, failed = [], False

    def check(name, ok, detail, required=True):
        nonlocal failed
        failed |= required and not ok
        rows.append(f"{'ok  ' if ok else ('FAIL' if required else 'warn')}  {name:<22} {detail}")

    check("python", sys.version_info >= (3, 11), sys.version.split()[0])
    hub = state / "hub.sqlite"
    try:
        made = dbs.exists(hub)
    except Exception as error:
        check("database", False, f"cannot reach it: {str(error).splitlines()[0]}")
        made = False
    kind = "SQLite" if dbs.url() in (None, "sqlite") else "PostgreSQL"
    check("hub state", made, f"{state} ({kind})" if made else f"none in {state} (run serve once on the hub)", required=False)
    if (state / "owner").exists() or owner_token.in_keychain(state):
        try:
            response = httpx.get(f"http://127.0.0.1:{port}/v1/fleet", timeout=3, trust_env=False,
                                 headers={"Authorization": f"Bearer {owner_token.read(state)}"})
            live = [w["worker_id"] for w in response.json().get("workers", []) if w.get("live") and not w.get("builtin")]
            check("hub reachable", response.status_code == 200,
                  f"127.0.0.1:{port}, live machines: {', '.join(live) or 'none'}" if response.status_code == 200
                  else f"HTTP {response.status_code}", required=False)
        except (httpx.HTTPError, ValueError) as error:
            check("hub reachable", False, f"127.0.0.1:{port}: {error.__class__.__name__}", required=False)
    agents = {"claude": "Claude Code (claude-code adapter)", "codex": "Codex CLI (codex adapter)"}
    found = 0
    for binary, label in agents.items():
        version = _version(binary)
        found += bool(version)
        check(binary, bool(version), f"{version} · {label}" if version else f"not on PATH · {label}", required=False)
    check("agent CLIs", found > 0, f"{found} of {len(agents)} found" if found
          else "none found: install Claude Code or Codex on worker machines (the mock agent still works)", required=False)
    worker = Path(__file__).resolve().parent.parent / "worker" / "target" / "release" / "relay-worker"
    check("relay-worker build", worker.exists(), str(worker) if worker.exists()
          else "not built here (cargo build --release in worker/ on each worker machine)", required=False)
    print("\n".join(rows))
    return 1 if failed else 0


def _listen(text):
    host, sep, port = text.rpartition(":")
    if not sep or not port.isdigit() or not host:
        raise argparse.ArgumentTypeError("expected HOST:PORT")
    return host.strip("[]"), int(port)


class _RedactIds(logging.Filter):
    """Keep enrollment IDs (bearer secrets for certificate pickup) out of the access log."""

    def filter(self, record):
        if isinstance(record.args, tuple):
            record.args = tuple(re.sub(r"(/enroll(?:ments)?/)[0-9a-f]{32}", r"\1<id>", a)
                                if isinstance(a, str) else a
                                for a in record.args)
        return True


def serve(args, app):
    from .ca import SERVER_NAME
    from .device_api import create_worker_app
    from .gateway import Gateway, reloader, server_context

    hub = app.state.hub
    ca = hub.devices.ca
    hosts = []
    if args.worker_listen:
        host, port = args.worker_listen
        hub.worker_url = args.worker_url or f"https://{f'[{host}]' if ':' in host else host}:{port}"
        hosts = [host, urlsplit(hub.worker_url).hostname or SERVER_NAME]
    ca.ensure_server(hosts)
    logging.getLogger("uvicorn.access").addFilter(_RedactIds())

    async def run():
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=args.port, proxy_headers=False,
                                                   timeout_graceful_shutdown=5))
        gateway = None
        if args.worker_listen:
            context = server_context(ca, hosts)
            gateway = await Gateway(create_worker_app(hub), context,
                                    reload=reloader(ca, context, hosts)).start(*args.worker_listen)
            print(f"Worker listener on {hub.worker_url} (TLS 1.3, mutual TLS). "
                  f"Hub fingerprint {ca.hub_fingerprint}", file=sys.stderr, flush=True)
        try:
            await server.serve()
        finally:
            if gateway:
                await gateway.close()

    asyncio.run(run())


def main():
    parser = argparse.ArgumentParser(prog="python -m relay")
    parser.add_argument("--port", default=8765, type=int)
    parser.add_argument("--state", type=Path, default=Path(".relay"))
    commands = parser.add_subparsers(dest="command", required=True)
    serve_parser = commands.add_parser("serve")
    serve_parser.add_argument("--worker-listen", type=_listen, nargs="?", const=_listen(DEFAULT_WORKER_LISTEN),
                              metavar="HOST:PORT", help=f"start the mutual TLS worker listener "
                                                        f"(default {DEFAULT_WORKER_LISTEN})")
    serve_parser.add_argument("--github-owner", metavar="LOGIN",
                              help="the only GitHub login whose labels and comments may trigger tasks")
    serve_parser.add_argument("--worker-url", help="worker listener URL advertised in pairing codes")
    budgets.add_arguments(serve_parser)
    serve_parser.add_argument("--rp-id", help="WebAuthn relying party ID (the hub's hostname) for passkeys")
    serve_parser.add_argument("--origin", help="WebAuthn origin, e.g. https://relay.example.com")
    serve_parser.add_argument("--webhook-url", help="URL that receives pointer-only approval notifications")
    serve_parser.add_argument("--signer", type=Path, metavar="SOCKET",
                              help="use the certificate signer on this Unix socket instead of opening ca/ (relay signer)")
    serve_parser.add_argument("--ntfy-url", metavar="https://SERVER/TOPIC",
                              help="send approval pushes through ntfy (use a long random topic)")
    serve_parser.add_argument("--ntfy-token-file", type=Path, help="file holding an ntfy access token")
    serve_parser.add_argument("--telegram-token-file", type=Path, help="file holding a Telegram bot token")
    serve_parser.add_argument("--telegram-chat-id", help="Telegram chat that receives approval pointers")
    serve_parser.add_argument("--slack-webhook-file", type=Path, help="file holding a Slack incoming webhook URL")
    moves = commands.add_parser("owner-token", help="move the owner token into the macOS Keychain or back to STATE/owner")
    moves.add_argument("move", choices=["to-keychain", "to-file"])
    serve_parser.add_argument("--otlp-endpoint", metavar="URL",
                              help="send task timings and token counts to this OpenTelemetry collector, e.g. http://127.0.0.1:4318")
    dashboard = commands.add_parser("dashboard", help="print a one-time dashboard login URL")
    dashboard.add_argument("--origin", help="origin to print in the URL (default http://127.0.0.1:PORT)")
    commands.add_parser("pair").add_argument("worker_id")
    devices = commands.add_parser("devices")
    device_commands = devices.add_subparsers(dest="device_command")
    approve = device_commands.add_parser("approve")
    approve.add_argument("enrollment_id")
    approve.add_argument("device_fingerprint")
    device_commands.add_parser("reject").add_argument("enrollment_id")
    device_commands.add_parser("revoke").add_argument("worker_id")
    reconcile = commands.add_parser("reconcile")
    reconcile.add_argument("task_id")
    reconcile.add_argument("digest", nargs="?")
    reconcile.add_argument("resolution", nargs="?", choices=("retry", "fail"))
    commands.add_parser("worker-token").add_argument("worker_id")
    acp_parser = commands.add_parser("acp", help="speak the Agent Client Protocol, so a chat app can use the hub as an agent")
    acp_parser.add_argument("--connect", type=Path, metavar="FOLDER",
                            help="write FOLDER/agent-relay.json, which tells the app there how to start this, and exit")
    commands.add_parser("limits")
    clear = commands.add_parser("clear-limits")
    clear.add_argument("--worker-id")
    clear.add_argument("--adapter")
    triggers = commands.add_parser("triggers")
    trigger_commands = triggers.add_subparsers(dest="trigger_command", required=True)
    add_repo = trigger_commands.add_parser("add-repo")
    add_repo.add_argument("repo", metavar="OWNER/REPO")
    add_repo.add_argument("template", type=Path)
    schedule = trigger_commands.add_parser("schedule").add_subparsers(dest="schedule_command", required=True)
    schedule_add = schedule.add_parser("add")
    schedule_add.add_argument("cron", metavar="CRON", help="5 fields, UTC, e.g. '0 6 * * 1'")
    schedule_add.add_argument("template", type=Path)
    trigger_commands.add_parser("list")
    commands.add_parser("work")
    forget = commands.add_parser("forget")
    forget.add_argument("project")
    forget.add_argument("handoff_id")
    submit = commands.add_parser("submit")
    submit.add_argument("file", type=Path)
    submit.add_argument("--key", required=True)
    commands.add_parser("show").add_argument("task_id")
    for action in ("approve", "reject", "cancel"):
        decision = commands.add_parser(action)
        decision.add_argument("task_id")
        decision.add_argument("digest")
    commands.add_parser("doctor", help="check this machine: hub state, hub reachable, agent CLIs installed")
    signer_parser = commands.add_parser("signer", help="run the hub CA in its own process on a Unix socket")
    signer_parser.add_argument("--socket", type=Path, help="socket path (default STATE/signer.sock)")
    signer_parser.add_argument("--group-access", action="store_true",
                               help="make the socket group-writable, for a hub running as another user in the same group")
    operator_cli.add_commands(commands)
    pipelines.add_commands(commands)
    database = commands.add_parser("database", help="show or change where the hub keeps its data (SQLite or PostgreSQL)")
    database_commands = database.add_subparsers(dest="database_command", required=True)
    database_commands.add_parser("status")
    to_postgres = database_commands.add_parser("to-postgres", help="copy everything to PostgreSQL and use it from now on")
    to_postgres.add_argument("url", help="postgresql://USER@HOST/NAME, or - to read a URL with a password from standard input")
    database_commands.add_parser("to-sqlite", help="copy everything back to SQLite files and use them from now on")
    service_parser = commands.add_parser("service", help="write a service that keeps the hub running (systemd or launchd)")
    service_parser.add_argument("--tailscale", action="store_true",
                                help="let your other devices reach the hub over your tailnet")
    service_parser.add_argument("--print", action="store_true", dest="print_only", help="show the file, write nothing")
    service_parser.add_argument("extra", nargs="*", metavar="-- OPTION", help="further `serve` options, after --")
    args = parser.parse_args()
    state = args.state
    dbs.configure(state)
    if args.command == "serve":
        os.umask(0o077)
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        for role in ("worker",) if owner_token.in_keychain(state) else ("owner", "worker"):
            try:
                with (state / role).open("x") as stream:
                    stream.write(secrets.token_urlsafe(32))
            except FileExistsError:
                pass
        app = create_app(state / "hub.sqlite", owner_token.read(state),
                         (state / "worker").read_text(), rp_id=args.rp_id, origin=args.origin,
                         webhook_url=args.webhook_url, github_owner=args.github_owner,
                         webhook_secret=ensure_secret(state / "github-webhook-secret"),
                         max_task_usd=args.max_task_usd, max_project_usd_per_day=args.max_project_usd_per_day,
                         channels=notifiers_from(ntfy_url=args.ntfy_url, ntfy_token_file=args.ntfy_token_file,
                                                 telegram_token_file=args.telegram_token_file,
                                                 telegram_chat_id=args.telegram_chat_id,
                                                 slack_webhook_file=args.slack_webhook_file),
                         signer=args.signer, otlp_endpoint=args.otlp_endpoint)
        serve(args, app)
        return

    if args.command == "service":
        from . import service
        try:
            name, address = service.tailnet() if args.tailscale else (None, None)
            file, text, start = service.plan(state, service.arguments(state, args.port, name=name, address=address,
                                                                      extra=args.extra))
            if args.print_only:
                print(text)
                return
            service.write(file, text)
        except service.ServiceProblem as problem:
            parser.error(str(problem))
        print(f"Wrote {file}\nNothing is running from it yet. To start it:\n")
        for line in [*start, *([f"tailscale serve --bg {args.port}"] if name else [])]:
            print(f"  {line}")
        if name:
            print(f"\nThen open https://{name} on any device of your tailnet. Other machines join at https://{address}:8766")
        return
    if args.command == "owner-token":
        try:
            owner_token.to_keychain(state) if args.move == "to-keychain" else owner_token.to_file(state)
        except (owner_token.KeychainError, OSError) as error:
            parser.error(str(error))
        print("Owner token moved " + ("into the login Keychain." if args.move == "to-keychain" else "back to STATE/owner."))
        return
    if args.command == "dashboard":
        from .sessions import Db, dashboard_db_path, issue_login_code
        if not dbs.exists(state / "hub.sqlite"):
            parser.error(f"No hub state in {state}: run serve first")
        db = Db(dashboard_db_path(state / "hub.sqlite"))
        code = issue_login_code(db)
        db.close()
        print(f"{args.origin or f'http://127.0.0.1:{args.port}'}/dashboard/login?code={code}")
        print("Single use, valid 5 minutes.", file=sys.stderr)
        return
    if args.command == "database":
        from . import dbmove
        os.umask(0o077)
        if args.database_command == "status":
            result = dbmove.status(state)
        elif args.database_command == "to-sqlite":
            result = dbmove.to_sqlite(state, args.port)
        else:
            url = sys.stdin.readline().strip() if args.url == "-" else args.url
            if args.url != "-" and urlsplit(url).password:
                parser.error("Other programs can see arguments: use - and pass a URL with a password on standard input")
            result = dbmove.to_postgres(state, url, args.port)
        print(json.dumps(result, indent=2))
        return
    if args.command == "doctor":
        sys.exit(doctor(state, args.port))
    if args.command == "signer":
        from . import signer
        os.umask(0o077)
        signer.run(state, args.socket, group_access=args.group_access)
        return
    if args.command == "worker-token":
        # Local only: derived from the hub's worker secret, bound to one worker id.
        if not re.fullmatch(SLUG, args.worker_id):
            parser.error("worker_id must be a slug")
        print(worker_token_for((state / "worker").read_text(), args.worker_id))
        return
    if args.command == "acp" and args.connect:
        from . import acp
        print(f"Wrote {acp.connect(args.connect, state, args.port)}. Restart the app to see Agent Relay among its agents.")
        return
    role = "worker" if args.command == "work" else "owner"
    token = owner_token.read(state) if role == "owner" else (state / role).read_text()
    with httpx.Client(base_url=f"http://127.0.0.1:{args.port}", trust_env=False,
                      headers={"Authorization": f"Bearer {token}"}) as client:
        if args.command == "acp":
            from . import acp
            acp.run(client, args.port)
            return
        if args.command == "work":
            result = run_once(client)
        else:
            if args.command == "submit":
                response = client.post("/v1/tasks", json=json.loads(args.file.read_text()),
                                       headers={"Idempotency-Key": args.key})
            elif args.command == "forget":
                response = client.delete(f"/v1/memory/{args.project}/{args.handoff_id}")
            elif args.command == "limits":
                response = client.get("/v1/limits")
            elif args.command == "clear-limits":
                response = client.delete("/v1/limits", params={k: v for k, v in
                                         (("worker_id", args.worker_id), ("adapter", args.adapter)) if v})
            elif args.command == "triggers":
                if args.trigger_command == "list":
                    response = client.get("/v1/triggers")
                elif args.trigger_command == "add-repo":
                    response = client.post("/v1/triggers/repos", json={
                        "repo": args.repo, "template": json.loads(args.template.read_text())})
                else:
                    response = client.post("/v1/triggers/schedules", json={
                        "cron": args.cron, "template": json.loads(args.template.read_text())})
            elif args.command == "show":
                response = client.get(f"/v1/tasks/{args.task_id}/plan")
            elif args.command == "pair":
                response = client.post("/v1/devices/pairing-codes", json={"worker_id": args.worker_id})
            elif args.command == "devices":
                if args.device_command is None:
                    response = client.get("/v1/devices")
                elif args.device_command == "revoke":
                    response = client.post(f"/v1/devices/{args.worker_id}/revoke")
                else:
                    body = {"decision": args.device_command}
                    if args.device_command == "approve":
                        body["device_fingerprint"] = args.device_fingerprint
                    response = client.post(f"/v1/devices/enrollments/{args.enrollment_id}/decision", json=body)
            elif args.command == "pipelines":
                response = pipelines.request(client, args)
            elif args.command in operator_cli.COMMANDS:
                response = operator_cli.request(client, args)
            elif args.command == "reconcile":
                if args.digest is None:
                    response = client.get(f"/v1/tasks/{args.task_id}/reconcile")
                elif args.resolution is None:
                    parser.error("reconcile needs both DIGEST and retry or fail")
                else:
                    response = client.post(f"/v1/tasks/{args.task_id}/reconcile",
                                           json={"digest": args.digest, "resolution": args.resolution})
            else:
                response = client.post(f"/v1/tasks/{args.task_id}/decisions",
                                       json={"digest": args.digest, "decision": args.command})
            response.raise_for_status()
            result = response.json()
        print(json.dumps(result, indent=2))
        if args.command == "pair":
            print(f"On {result['worker_id']}, within 10 minutes run:\n  relay-worker enroll --config worker.json "
                  f"--code {result['code']} --hub-fingerprint {result['hub_fingerprint']}", file=sys.stderr)


if __name__ == "__main__":
    try:
        main()
    except httpx.HTTPStatusError as exc:
        sys.exit(f"Hub returned {exc.response.status_code}: {exc.response.text}")
    except (OSError, ValueError, httpx.RequestError) as exc:
        sys.exit(str(exc))
