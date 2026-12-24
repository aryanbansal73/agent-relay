"""Deterministic, side-effect-free routing over the built-in mock worker and live heartbeats."""

from datetime import datetime, timezone

from . import budgets, effort

HEARTBEAT_TTL = 30
STOPPED = 365 * 24 * 3600  # a stop with no end time: shown without one
MOCK_WORKER = {
    "worker_id": "local-mock", "sandbox": "none", "slots": None,
    "tools": ["git", "python"], "projects": ["parser-demo", "parser-alt"],
    "adapters": [{"adapter": name, "state": "ready", "egress": "provider_only"}
                 for name in ("claude-code", "codex")],
}
ACCOUNT_SCOPE = "personal"
HANDOFF_COMMIT = "d9a1dca16e2e4333d780bdc7211de103f9af347e"



def sandbox_label(worker):
    """The worker's isolation in words: os_native means namespaces on Linux and Seatbelt on macOS."""
    kind = worker.get("sandbox", "none")
    if kind == "os_native":
        return {"linux": "os_native (Linux namespaces)", "macos": "os_native (macOS Seatbelt)"}.get(worker.get("os"), kind)
    return kind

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
    if limit and limit["until"] - now >= STOPPED:
        return f"{name} is stopped ({limit['reason']})", True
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


def _profile(task, profiles):
    """(classification, the owner profile for its kind). Profiles may be None: the shipped defaults."""
    from .profiles import DEFAULTS
    profiles = profiles or DEFAULTS
    kind = task.get("kind") or effort.detect_kind(task.get("objective", ""))[0]
    profile = profiles.get(kind, {})
    return effort.classify(task, profile), profile


def evaluate(task, fleet, limits, now, profiles=None, load=None):
    """Return (ranked eligible pairs, reason when none). Each pair is (worker, adapter entry).

    The owner profile for the task's kind re-orders pairs that passed every check; it never adds one.
    `load` ({pair: sort key}, relay.accounts) then puts the least busy subscription first. When every
    eligible pair is a subscription it goes before the allowlist order, so all of them get work.
    """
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
    prefer = _profile(task, profiles)[1].get("prefer") or []
    rank = lambda a: prefer.index(a) if a in prefer else len(prefer)  # noqa: E731
    load = load or {}
    busy = lambda w, e: load.get((w["worker_id"], e["adapter"]), ())  # noqa: E731
    balance = all((w["worker_id"], e["adapter"]) in load for w, e in eligible)
    eligible.sort(key=lambda pair: (rank(pair[1]["adapter"]), busy(*pair) if balance else (),
                                    allowed.index(pair[1]["adapter"]), _mock(pair[0]), busy(*pair), pair[0]["worker_id"]))
    return eligible, None


def routing_note(task, adapter, profiles=None):
    """The classification and model choice the plan records for this adapter (covered by the digest)."""
    classification, profile = _profile(task, profiles)
    model = (profile.get("models") or {}).get(adapter)
    return dict(classification, **({"model": model} if model else {}))


def plan(task, fleet=(), limits=(), now=0.0, profiles=None, load=None):
    """Pick the highest-ranked eligible (worker, adapter) pair or explain the first failing check."""
    eligible, reason = evaluate(task, fleet, limits, now, profiles, load)
    if not eligible:
        return _excluded(reason)
    worker, entry = eligible[0]
    adapter, worker_id = entry["adapter"], worker["worker_id"]
    position = task["allowed_adapters"].index(adapter) + 1
    note = routing_note(task, adapter, profiles)
    prefer = _profile(task, profiles)[1].get("prefer") or []
    why = (f"{note['kind']} profile prefers {adapter}" if adapter in prefer else f"allowlist position {position}")
    if (worker_id, adapter) in (load or {}) and len(eligible) > 1:
        why += f", least busy subscription {entry['account_alias']}"
    return {
        "worker_id": worker_id,
        "adapter": adapter,
        "reason": (f"{adapter} on {worker_id} is the highest-ranked eligible pair: {why}, "
                   f"sandbox {sandbox_label(worker)}, egress {entry.get('egress')}. "
                   f"Classified as {note['kind']} with difficulty {note['difficulty']}, "
                   f"starting at {note['effort']} effort."),
        "routing": note,
    }


def eligible_pair(task, assigned, fleet, limits, now):
    """Whether the approved (worker_id, adapter) still passes every check right now."""
    eligible, _ = evaluate(task, fleet, limits, now, None)
    return any((w["worker_id"], e["adapter"]) == assigned for w, e in eligible)
