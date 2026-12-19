"""Deterministic, side-effect-free routing over the built-in mock worker and live heartbeats."""

from datetime import datetime, timezone

from . import budgets

HEARTBEAT_TTL = 30
MOCK_WORKER = {
    "worker_id": "local-mock", "sandbox": "none", "slots": None,
    "tools": ["git", "python"], "projects": ["parser-demo", "parser-alt"],
    "adapters": [{"adapter": name, "state": "ready", "egress": "provider_only"}
                 for name in ("claude-code", "codex")],
}
ACCOUNT_SCOPE = "personal"
HANDOFF_COMMIT = "d9a1dca16e2e4333d780bdc7211de103f9af347e"


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def epoch(text):
    return datetime.fromisoformat(text.upper().replace("Z", "+00:00")).timestamp()


def _excluded(reason):
    return {"worker_id": None, "adapter": None, "reason": reason}


def candidates(fleet, now):
    """The mock worker first, then live, non-reserved heartbeats by worker ID."""
    live = [hb for hb, received in fleet
            if now - received < HEARTBEAT_TTL and hb.get("worker_id") != MOCK_WORKER["worker_id"]]
    return [MOCK_WORKER, *sorted(live, key=lambda hb: hb["worker_id"])]


def _mock(worker):
    return worker["worker_id"] == MOCK_WORKER["worker_id"]


def _task_check(task):
    if task.get("account_scope", ACCOUNT_SCOPE) != ACCOUNT_SCOPE:
        return f"This project permits only the {ACCOUNT_SCOPE} account scope."
    if task.get("pipeline") == "parser-handoff":
        if task.get("classification") != "restricted" or task.get("base_commit") != HANDOFF_COMMIT:
            return "Handoffs require the restricted demo scope and the bundled B01 revision."
        if not {"read_inputs", "run_scoped_tests"} <= set(task["allowed_actions"]):
            return "The demo needs read_inputs and run_scoped_tests."
    return None


def _pair_problem(worker, entry, limits, now):
    """Check 3 for one offered, allowed adapter: state, hub limit and a free slot."""
    name = f"{worker['worker_id']}/{entry['adapter']}"
    limit = next((item for item in limits if item["until"] > now
                  and (item["worker_id"], item["adapter"]) == (worker["worker_id"], entry["adapter"])), None)
    if limit:
        return f"{name} is rate limited until {iso(limit['until'])} ({limit['reason']})", True
    if entry.get("state") != "ready":
        resets = entry.get("quota", {}).get("resets_at")
        return f"{name} reports {entry.get('state')}" + (f" until {iso(epoch(resets))}" if resets else ""), bool(resets)
    slots = worker["slots"]
    if slots is not None and slots["busy"] >= slots["total"]:
        return f"{worker['worker_id']} has no free slot", False
    return None, False


def _egress_problem(task, worker, entry):
    """Checks 4 and 5: isolation, then egress for the task's classification."""
    name = f"{worker['worker_id']}/{entry['adapter']}"
    if "subscription_invocations" in task.get("limits", {}) or worker["worker_id"].startswith("mac-cli-"):
        from .subscription import eligible
        if eligible(task, worker, entry):
            return None
        return 4, "macOS subscriptions accept only locally confirmed, text-only reports"
    if not _mock(worker) and worker.get("sandbox", "none") == "none":
        return 4, f"{worker['worker_id']} reports no sandbox, and unsupported isolation blocks dispatch"
    egress, classification = entry.get("egress"), task.get("classification")
    if classification == "local_only":
        if egress != "none" or _mock(worker):
            return 5, f"{name} needs egress none on a sandboxed worker for local-only tasks (has {egress}, sandbox {worker.get('sandbox', 'none')})"
    elif classification not in ("standard", "restricted") or egress not in ("provider_only", "none"):
        return 5, f"{name} reports egress {egress}, which {classification} tasks do not allow"
    return None


def _budget_problem(task, worker, entry):
    """Check 6: the pair must be able to hold the task's cost limit as a hard cap."""
    problem = budgets.cap_problem(task, worker, entry)
    return (6, problem) if problem else None


def evaluate(task, fleet, limits, now):
    """Return (ranked eligible pairs, reason when none). Each pair is (worker, adapter entry)."""
    limits = list(limits)
    workers = candidates(fleet, now)
    project = task.get("project")
    serving = [w for w in workers if project in w.get("projects", [])]
    if not serving:
        offered = sorted({p for w in workers for p in w.get("projects", [])})
        return [], f"No live worker is enabled for {project}. Live workers serve {', '.join(offered)}."
    problem = _task_check(task)
    if problem:
        return [], problem

    required = set(task.get("required_tools", []))
    tooled = [w for w in serving if required <= set(w.get("tools", []))]
    if not tooled:
        missing = "; ".join(f"{w['worker_id']}: {', '.join(sorted(required - set(w.get('tools', []))))}"
                            for w in serving)
        return [], f"Tools unavailable on {missing}."

    allowed = task.get("allowed_adapters", [])
    offered = [(w, e) for w in tooled for e in w.get("adapters", []) if e.get("adapter") in allowed]
    if not offered:
        names = sorted({e["adapter"] for w in tooled for e in w.get("adapters", [])})
        return [], (f"No live worker for {project} offers {', '.join(allowed)}. "
                    f"Allow {' or '.join(names)} to use an available adapter.")

    ready, notes, timed = [], [], []
    for worker, entry in offered:
        problem, has_reset = _pair_problem(worker, entry, limits, now)
        if problem:
            notes.append(problem)
            if has_reset:
                timed.append(problem)
        else:
            ready.append((worker, entry))
    if not ready:
        return [], "No allowed adapter is available: " + "; ".join(notes) + "."

    eligible, later = [], {}
    for worker, entry in ready:
        problem = _egress_problem(task, worker, entry) or _budget_problem(task, worker, entry)
        if problem:
            later.setdefault(problem[0], []).append(problem[1])
        else:
            eligible.append((worker, entry))
    if not eligible:
        stage = min(later)
        reason = {4: "No sandboxed worker is available: ", 6: "No pair can enforce the task's hard budget cap: "
                  }.get(stage, "No pair meets the egress policy: ")
        reason += "; ".join(dict.fromkeys(later[stage])) + "."
        if timed:
            reason += " Also " + "; ".join(timed) + "."
        return [], reason
    eligible.sort(key=lambda pair: (allowed.index(pair[1]["adapter"]), _mock(pair[0]), pair[0]["worker_id"]))
    return eligible, None


def plan(task, fleet=(), limits=(), now=0.0):
    """Pick the highest-ranked eligible (worker, adapter) pair or explain the first failing check."""
    eligible, reason = evaluate(task, fleet, limits, now)
    if not eligible:
        return _excluded(reason)
    worker, entry = eligible[0]
    adapter, worker_id = entry["adapter"], worker["worker_id"]
    position = task["allowed_adapters"].index(adapter) + 1
    return {
        "worker_id": worker_id,
        "adapter": adapter,
        "reason": (f"{adapter} on {worker_id} is the highest-ranked eligible pair: allowlist position "
                   f"{position}, sandbox {worker.get('sandbox', 'none')}, egress {entry.get('egress')}."),
    }


def eligible_pair(task, assigned, fleet, limits, now):
    """Whether the approved (worker_id, adapter) still passes every check right now."""
    eligible, _ = evaluate(task, fleet, limits, now)
    return any((w["worker_id"], e["adapter"]) == assigned for w, e in eligible)
