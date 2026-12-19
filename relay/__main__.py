"""Run from the checkout with python -m relay."""
import argparse
import json
import os
from pathlib import Path
import secrets
import sys

import httpx
import uvicorn

from .api import create_app
from .worker import run_once


def main():
    parser = argparse.ArgumentParser(prog="python -m relay")
    parser.add_argument("--port", default=8765, type=int)
    parser.add_argument("--state", type=Path, default=Path(".relay"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve")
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
    args = parser.parse_args()
    state = args.state
    if args.command == "serve":
        os.umask(0o077)
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        for role in ("owner", "worker"):
            try:
                with (state / role).open("x") as stream:
                    stream.write(secrets.token_urlsafe(32))
            except FileExistsError:
                pass
        app = create_app(state / "hub.sqlite", (state / "owner").read_text(),
                         (state / "worker").read_text())
        uvicorn.run(app, host="127.0.0.1", port=args.port, proxy_headers=False)
        return

    role = "worker" if args.command == "work" else "owner"
    token = (state / role).read_text()
    with httpx.Client(base_url=f"http://127.0.0.1:{args.port}", trust_env=False,
                      headers={"Authorization": f"Bearer {token}"}) as client:
        if args.command == "work":
            result = run_once(client)
        else:
            if args.command == "submit":
                response = client.post("/v1/tasks", json=json.loads(args.file.read_text()),
                                       headers={"Idempotency-Key": args.key})
            elif args.command == "forget":
                response = client.delete(f"/v1/memory/{args.project}/{args.handoff_id}")
            elif args.command == "show":
                response = client.get(f"/v1/tasks/{args.task_id}/plan")
            else:
                response = client.post(f"/v1/tasks/{args.task_id}/decisions",
                                       json={"digest": args.digest, "decision": args.command})
            response.raise_for_status()
            result = response.json()
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    try:
        main()
    except httpx.HTTPStatusError as exc:
        sys.exit(f"Hub returned {exc.response.status_code}: {exc.response.text}")
    except (OSError, ValueError, httpx.RequestError) as exc:
        sys.exit(str(exc))
