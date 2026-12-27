"""Which member may call which owner route. Default deny: a route missing here is for owners only.

Each entry gives the lowest role that may call the route and, when the path names something, a rule
about that thing. A thing the member may not see answers 404, exactly like one that does not exist.
"""
import json

from fastapi import HTTPException

from . import team

# (method, route path): (lowest role, rule)
ROUTES = {
    ("GET", "/v1/dashboard/tasks"): ("viewer", None),  # filtered in the handler, as are the lists below
    ("GET", "/v1/approvals"): ("viewer", None),
    ("GET", "/v1/fleet"): ("viewer", None),
    ("GET", "/v1/devices"): ("member", None),
    ("GET", "/v1/stream"): ("viewer", None),
    ("GET", "/v1/mobile/feed"): ("viewer", None),
    ("PUT", "/v1/mobile/push"): ("viewer", None),
    ("DELETE", "/v1/mobile/push"): ("viewer", None),
    ("GET", "/v1/phones"): ("viewer", None),
    ("POST", "/v1/phones/pairing"): ("viewer", None),
    ("DELETE", "/v1/phones/{phone_id}"): ("viewer", None),
    ("GET", "/v1/passkeys"): ("viewer", None),
    ("POST", "/v1/passkeys/register/begin"): ("viewer", None),
    ("POST", "/v1/passkeys/register/finish"): ("viewer", None),
    ("POST", "/dashboard/logout"): ("viewer", None),
    ("GET", "/v1/routing/profiles"): ("viewer", None),
    ("GET", "/v1/pipelines"): ("viewer", None),
    ("GET", "/v1/control"): ("viewer", None),
    ("GET", "/v1/tasks/{task_id}/plan"): ("viewer", "see"),
    ("GET", "/v1/tasks/{task_id}/artifacts"): ("viewer", "see"),
    ("GET", "/v1/tasks/{task_id}/artifacts/{digest}"): ("viewer", "see"),
    ("GET", "/v1/tasks/{task_id}/trace"): ("viewer", "see"),
    ("GET", "/v1/tasks/{task_id}/comments"): ("viewer", "see"),
    ("GET", "/v1/tasks/{task_id}/workers"): ("viewer", "see"),
    ("GET", "/v1/tasks/{task_id}/reconcile"): ("member", "act"),
    ("POST", "/v1/tasks"): ("member", None),  # the project is in the body: checked in the handler
    ("POST", "/v1/routing/classify"): ("member", None),
    ("POST", "/v1/tasks/{task_id}/decisions"): ("member", "act"),
    ("POST", "/v1/tasks/{task_id}/assign"): ("member", "act"),
    ("POST", "/v1/tasks/{task_id}/worker"): ("member", "act"),
    ("POST", "/v1/tasks/{task_id}/stop"): ("member", "stop"),
    ("POST", "/v1/tasks/{task_id}/steer"): ("member", "act"),
    ("POST", "/v1/tasks/{task_id}/steering/{message_id}/decisions"): ("member", "act"),
    ("POST", "/v1/tasks/{task_id}/approval-requests"): ("member", "act"),
    ("POST", "/v1/tasks/{task_id}/reconcile"): ("member", "act"),
    ("POST", "/v1/tasks/{task_id}/claim"): ("member", "see"),
    ("POST", "/v1/tasks/{task_id}/release"): ("member", "act"),
    ("POST", "/v1/tasks/{task_id}/handoff"): ("member", "act"),
    ("PUT", "/v1/tasks/{task_id}/reviewer"): ("member", "act"),
    ("POST", "/v1/tasks/{task_id}/review"): ("member", "see"),  # the reviewer check is in relay.team
    ("POST", "/v1/tasks/{task_id}/comments"): ("member", "see"),
    ("GET", "/v1/team"): ("viewer", None),
    ("PATCH", "/v1/team/me"): ("viewer", None),
    ("GET", "/v1/notifications"): ("viewer", None),
    ("POST", "/v1/notifications/read"): ("viewer", None),
    ("GET", "/v1/projects"): ("viewer", None),
    ("GET", "/v1/projects/{project}/context"): ("viewer", "project-see"),
    ("GET", "/v1/projects/{project}/history"): ("viewer", "project-see"),
    ("POST", "/v1/projects/{project}/context"): ("member", "project-work"),
    ("DELETE", "/v1/projects/{project}/context/{entry_id}"): ("member", "project-work"),
    ("PUT", "/v1/projects/{project}/settings"): ("member", "project-maintain"),
    ("PUT", "/v1/projects/{project}/access/{member_id}"): ("member", "project-maintain"),
    ("GET", "/v1/accounts"): ("member", None),
    ("POST", "/v1/accounts/{adapter}/resume"): ("member", None),  # own accounts only: in the handler
    ("GET", "/v1/pool"): ("viewer", None),
    ("PUT", "/v1/pool/{worker_id}"): ("member", None),  # consent rules are in relay.team
    ("PUT", "/v1/pool/{worker_id}/accounts/{adapter}"): ("member", None),
    ("POST", "/v1/devices/pairing-codes"): ("member", None),
    ("POST", "/v1/devices/enrollments/{enrollment_id}/decision"): ("member", None),  # own machine: in the handler
    ("POST", "/v1/devices/{worker_id}/revoke"): ("member", "own-device"),
    ("POST", "/v1/team/invites"): ("maintainer", None),
    ("DELETE", "/v1/team/invites/{invite_id}"): ("maintainer", None),
    ("PATCH", "/v1/team/members/{member_id}"): ("maintainer", None),
    ("DELETE", "/v1/team/members/{member_id}"): ("maintainer", None),
    ("GET", "/v1/team/audit"): ("maintainer", None),
    ("GET", "/v1/costs"): ("maintainer", None),
    ("GET", "/v1/limits"): ("maintainer", None),
    ("DELETE", "/v1/limits"): ("maintainer", None),
    ("POST", "/v1/control/pause"): ("maintainer", None),
    ("PUT", "/v1/routing/profiles/{kind}"): ("maintainer", None),
    ("DELETE", "/v1/routing/profiles/{kind}"): ("maintainer", None),
    ("POST", "/v1/pipelines"): ("maintainer", None),
    ("GET", "/v1/team-sessions"): ("viewer", None),  # filtered in the handler
    ("POST", "/v1/team-sessions/codes"): ("viewer", None),  # their own Relay Code, to watch or to work
    ("DELETE", "/v1/team-sessions/machines/{machine_id}"): ("viewer", None),  # own, or a maintainer: in relay.team_sessions
    ("POST", "/v1/team-sessions/machines/{machine_id}/sessions/{thread_id:path}/stop"): ("member", None),  # likewise
}


def find_task(db, task_id):
    row = db.execute("SELECT task, worker_id, status FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    return (json.loads(row["task"]), row["worker_id"], row["status"]) if row else (None, None, None)


def sees_task(db, who, task):
    return team.can_see(db, who, task["project"], task.get("classification", "standard"))


def check(db, who, method, path, params):
    """Raise unless this member may make this request. Owners may do everything."""
    if who["role"] == "owner":
        return
    lowest, rule = ROUTES.get((method, path), ("owner", None))
    if team.RANK[who["role"]] < team.RANK[lowest]:
        raise HTTPException(403, f"This needs the {lowest} role")
    if rule is None:
        return
    if rule == "own-device":
        if team.device(db, params["worker_id"])["owner_id"] != who["member_id"]:
            raise HTTPException(404, "Resource not found")
        return
    if rule.startswith("project-"):
        project = params["project"]
        if not team.can_see(db, who, project):
            raise HTTPException(404, "Resource not found")
        if (rule == "project-work" and not team.can_work(db, who, project)
                or rule == "project-maintain" and not team.maintains(db, who, project)):
            raise HTTPException(403, "Your access to this project does not include this")
        return
    task, worker_id, status = find_task(db, params["task_id"])
    if task is None or not sees_task(db, who, task):
        raise HTTPException(404, "Resource not found")
    if rule == "see" or team.may_act(db, who, params["task_id"], task):
        return
    if rule == "stop" and status == "running" and team.device(db, worker_id)["owner_id"] == who["member_id"]:
        return  # it is running on their machine
    raise HTTPException(403, "Only the person who claimed this task, or a maintainer of the project, can do this")
