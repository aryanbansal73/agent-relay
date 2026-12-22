"""CLI subcommands for the phase 5 owner routes: policies, assign, pause, stop and costs."""
import json
from pathlib import Path

COMMANDS = ("policies", "assign", "pause", "resume", "control", "stop", "costs")


def add_commands(commands):
    policies = commands.add_parser("policies", help="standing policies for autonomous mode")
    actions = policies.add_subparsers(dest="policy_command", required=True)
    actions.add_parser("list")
    actions.add_parser("add").add_argument("file", type=Path, help="JSON policy: project, allowed_adapters, "
                                           "classifications, allowed_actions, max_cost_usd, expires_at")
    for name in ("approve", "revoke"):
        decision = actions.add_parser(name)
        decision.add_argument("policy_id")
        decision.add_argument("digest")
    assign = commands.add_parser("assign", help="manual mode: pick an eligible worker and adapter")
    for name in ("task_id", "digest", "worker_id", "adapter"):
        assign.add_argument(name)
    commands.add_parser("pause", help="stop granting claims")
    commands.add_parser("resume", help="grant claims again")
    commands.add_parser("control", help="show the pause state")
    stop = commands.add_parser("stop", help="stop a task: pending until the worker confirms")
    stop.add_argument("task_id")
    stop.add_argument("digest")
    costs = commands.add_parser("costs", help="measured and estimated spend")
    costs.add_argument("--group-by", choices=("task", "project", "adapter", "account_alias"), default="task")
    costs.add_argument("--since", help="ISO 8601 timestamp")


def request(client, args):
    """Send the owner request for one of COMMANDS and return the response."""
    if args.command == "policies":
        if args.policy_command == "list":
            return client.get("/v1/policies")
        if args.policy_command == "add":
            return client.post("/v1/policies", json=json.loads(args.file.read_text()))
        return client.post(f"/v1/policies/{args.policy_id}/decisions",
                           json={"digest": args.digest, "decision": args.policy_command})
    if args.command == "assign":
        return client.post(f"/v1/tasks/{args.task_id}/assign",
                           json={"digest": args.digest, "worker_id": args.worker_id, "adapter": args.adapter})
    if args.command in ("pause", "resume"):
        return client.post("/v1/control/pause", json={"paused": args.command == "pause"})
    if args.command == "control":
        return client.get("/v1/control")
    if args.command == "stop":
        return client.post(f"/v1/tasks/{args.task_id}/stop", json={"digest": args.digest})
    return client.get("/v1/costs", params={k: v for k, v in (("group_by", args.group_by), ("since", args.since)) if v})
