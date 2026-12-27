"""Budgets: per-task and per-project caps, hard-cap enforceability, per-attempt usage and the cost view."""

import math
from datetime import datetime, timezone

DEFAULT_MAX_TASK_USD = 25.0
DEFAULT_MAX_PROJECT_USD_PER_DAY = 50.0
MOCK_WORKER_ID = "local-mock"  # the built-in mock worker (see routing.MOCK_WORKER)
# Adapters whose CLI takes a hard spend limit the worker passes on (claude-code: --max-budget-usd).
HARD_CAP_ADAPTERS = frozenset({"claude-code"})
GROUPS = {"task": "task_id", "project": "project", "adapter": "adapter", "account_alias": "account_alias"}


def check_amount(value, name):
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be a finite number of at least 0")
    return value


def add_arguments(parser):
    parser.add_argument("--max-task-usd", type=float, default=DEFAULT_MAX_TASK_USD,
                        help=f"refuse tasks whose max_cost_usd is higher (default {DEFAULT_MAX_TASK_USD:g})")
    parser.add_argument("--max-project-usd-per-day", type=float, default=DEFAULT_MAX_PROJECT_USD_PER_DAY,
                        help="daily cap per project on reserved plus measured spend, UTC day "
                             f"(default {DEFAULT_MAX_PROJECT_USD_PER_DAY:g})")


def is_local(worker, entry):
    """Local adapters (egress none) and the built-in mock worker spend nothing."""
    return worker["worker_id"] == MOCK_WORKER_ID or entry.get("egress") == "none"


def cap_problem(task, worker, entry):
    """Why this pair cannot hold the task's cost limit as a hard cap, or None."""
    if "subscription_invocations" in task.get("limits", {}):
        from .subscription import eligible
        return None if eligible(task, worker, entry) else "Invalid subscription route"
    if is_local(worker, entry):
        return None
    cost = task.get("limits", {}).get("max_cost_usd", 0)
    name = f"{worker['worker_id']}/{entry['adapter']}"
    if cost > 0:
        if entry["adapter"] in HARD_CAP_ADAPTERS or entry.get("login") == "subscription":  # a plan, not metered spend
            return None
        return f"{name} cannot enforce a hard budget cap (max_cost_usd is {cost:g})"
    return f"{name} cannot enforce a hard budget cap of 0: only local and mock adapters run with no spend"


def task_cap_problem(task, max_task_usd):
    cost = task.get("limits", {}).get("max_cost_usd", 0)
    if cost > max_task_usd:
        return f"limits.max_cost_usd {cost:g} exceeds the hub's per-task cap of {max_task_usd:g}"
    return None


def day_of(now):
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")


def _profile(fleet, worker_id, adapter):
    """(account alias, whether this adapter can spend money) of the claiming pair."""
    if worker_id == MOCK_WORKER_ID:
        return "local", False
    for heartbeat, _ in fleet:
        if heartbeat.get("worker_id") == worker_id:
            for entry in heartbeat.get("adapters", []):
                if entry.get("adapter") == adapter:
                    return entry.get("account_alias", "unknown"), entry.get("egress") != "none"
    return "unknown", True


def project_spend(db, project, now):
    """Reserved plus measured spend for the UTC day. A reported cost replaces the reservation;
    an attempt that is still running or reported none keeps reserving its task's cost limit.
    Team sessions count with what their machines reported."""
    from .team_sessions import spent
    return spent(db, "project", project, day_of(now)) + db.execute("""
        SELECT COALESCE(SUM(CASE WHEN source IN ('provider_reported', 'client_estimate') AND cost_usd IS NOT NULL
                                 THEN cost_usd ELSE reserved_usd END), 0)
        FROM usage WHERE project = ? AND day = ?
    """, (project, day_of(now))).fetchone()[0]


def claim_refusal(db, cap, task, fleet, worker_id, adapter, now):
    """The reason a claim would exceed the project's daily cap, or None when it may be granted."""
    _, spends = _profile(fleet, worker_id, adapter)
    need = task["limits"].get("max_cost_usd", 0) if spends else 0
    spent = project_spend(db, task["project"], now)
    if spent + need > cap + 1e-9:
        return (f"Project {task['project']} would exceed its daily budget of ${cap:.2f}: "
                f"${spent:.2f} is reserved or spent today and this task needs ${need:.2f}.")
    return None


def start_attempt(db, fleet, task_id, attempt_id, worker_id, task, plan, now):
    alias, spends = _profile(fleet, worker_id, plan["adapter"])
    db.execute("""
        INSERT INTO usage (attempt_id, task_id, project, adapter, worker_id, account_alias, day, started, reserved_usd)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (attempt_id, task_id, task["project"], plan["adapter"], worker_id, alias, day_of(now), now,
          task["limits"].get("max_cost_usd", 0) if spends else 0))


def record_usage(db, attempt_id, usage, now):
    """Store the attempt's reported usage with its source. No usage at all is recorded as unknown."""
    usage = usage or {"source": "unknown"}
    unknown = usage["source"] == "unknown"
    db.execute("""
        UPDATE usage SET source = ?, input_tokens = ?, output_tokens = ?, cost_usd = ?, reported = ?
        WHERE attempt_id = ?
    """, (usage["source"], usage.get("input_tokens"), usage.get("output_tokens"),
          None if unknown else usage.get("cost_usd"), now, attempt_id))


def costs(db, group_by, since):
    column = GROUPS.get(group_by)
    if column is None:
        raise ValueError(f"group_by must be one of {', '.join(GROUPS)}")
    rows = db.execute(f"""
        SELECT {column} AS key,
               COALESCE(SUM(CASE WHEN source = 'provider_reported' THEN cost_usd END), 0) AS measured_usd,
               COALESCE(SUM(CASE WHEN source = 'client_estimate' THEN cost_usd END), 0) AS estimated_usd,
               SUM(CASE WHEN source = 'unknown' OR cost_usd IS NULL THEN 1 ELSE 0 END) AS unknown_count,
               COUNT(DISTINCT task_id) AS tasks
        FROM usage WHERE source IS NOT NULL AND reported >= ? GROUP BY {column} ORDER BY {column}
    """, (since,))
    return [{"key": r["key"], "measured_usd": round(r["measured_usd"], 6),
             "estimated_usd": round(r["estimated_usd"], 6), "unknown_count": r["unknown_count"],
             "tasks": r["tasks"]} for r in rows]
