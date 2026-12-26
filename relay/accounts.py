"""Subscription logins as one shared resource: limits, load and health per account, across machines.

A worker marks an adapter that runs on a signed-in plan with `login: subscription`. Every machine
with the same owner, adapter and account alias then shares that plan's limits, as it does at the
provider. API keys keep their per-machine limits.

The hub cannot read a plan's remaining allowance or a provider's intentions. It counts what it sent
and reacts to what came back: a limit pauses the account everywhere and slows it for a day, and a
suspension stops all of that person's accounts with the provider until they resume it by hand. Work
held back by either never moves to another account with the same provider: that would get around the
limit or the ban. It waits, or goes to another provider.
"""
import json
import re

from . import routing, team

WINDOW = 5 * 3600        # recent use is counted over the plans' usual session window
SLOW_SECONDS = 24 * 3600  # one task at a time for this long after a limit
MAX_ACTIVE = 3           # tasks running at once on one subscription, over all machines
SUSPENDED = re.compile(r"\b(account|organi[sz]ation|workspace)\b.{0,80}\b(disabled|suspended|banned|deactivated)\b", re.I | re.S)


def ensure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS account_hits (
        owner_id TEXT NOT NULL, adapter TEXT NOT NULL, account_alias TEXT NOT NULL, at REAL NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS account_stops (
        owner_id TEXT NOT NULL, adapter TEXT NOT NULL, account_alias TEXT NOT NULL, at REAL NOT NULL,
        PRIMARY KEY (owner_id, adapter))""")
    # A task that met a full account. It stays with that account wherever it is planned again.
    db.execute("""CREATE TABLE IF NOT EXISTS account_stays (
        task_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, adapter TEXT NOT NULL, account_alias TEXT NOT NULL)""")


def is_subscription(entry):
    return entry.get("login") == "subscription"


def index(db):
    """{(worker_id, adapter): (owner, adapter, alias)} for every subscription login the hub has seen."""
    out = {}
    for row in db.execute("SELECT worker_id, heartbeat FROM workers"):
        for entry in json.loads(row["heartbeat"])["adapters"]:
            if is_subscription(entry):
                owner = team.device(db, row["worker_id"])["owner_id"]
                out[row["worker_id"], entry["adapter"]] = (owner, entry["adapter"], entry["account_alias"])
    return out


def _stops(db):
    return {(r["owner_id"], r["adapter"]): r for r in db.execute("SELECT * FROM account_stops")}


def shared_limits(db, rows, now):
    """The hub's adapter limits, with a plan's rate limit repeated for every machine on that plan."""
    known, worst = index(db), {}
    for row in rows:
        account = known.get((row["worker_id"], row["adapter"]))
        if account and row["until"] > now and "rate_limited" in row["reason"]:
            if account not in worst or row["until"] > worst[account]["until"]:
                worst[account] = row
    out, stops = list(rows), _stops(db)
    for (worker_id, adapter), account in known.items():
        if account[:2] in stops:
            # First, so it is the reason people see.
            out.insert(0, {"worker_id": worker_id, "adapter": adapter, "until": now + routing.STOPPED,
                           "reason": "the provider suspended an account: resume it by hand"})
        elif account in worst and worst[account]["worker_id"] != worker_id:
            hit = worst[account]
            out.append({"worker_id": worker_id, "adapter": adapter, "until": hit["until"],
                        "reason": f"same subscription as {hit['worker_id']}: {hit['reason']}"})
    return out


def task_limits(db, task_id, limits, now):
    """`limits`, plus the owner's other accounts with a provider whose plan was full for this task."""
    known = index(db)
    if not task_id or not known:
        return limits
    row = db.execute("SELECT plan, worker_id FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    pair = (row["worker_id"], json.loads(row["plan"]).get("adapter")) if row and row["worker_id"] else None
    if pair in known and any((r["worker_id"], r["adapter"]) == pair and r["until"] > now and "rate_limited" in r["reason"]
                             for r in limits):
        db.execute("DELETE FROM account_stays WHERE task_id = ?", (task_id,))
        db.execute("INSERT INTO account_stays VALUES (?, ?, ?, ?)", (task_id, *known[pair]))
    row = db.execute("SELECT owner_id, adapter, account_alias FROM account_stays WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        return limits
    stays = (row["owner_id"], row["adapter"], row["account_alias"])
    return limits + [{"worker_id": worker_id, "adapter": adapter, "until": now + routing.STOPPED,
                      "reason": f"this task waits for the subscription {stays[2]}"}
                     for (worker_id, adapter), account in known.items() if account[:2] == stays[:2] and account != stays]


def _slow(db, account, now):
    return db.execute("SELECT count(*) FROM account_hits WHERE owner_id = ? AND adapter = ? AND account_alias = ? AND at > ?",
                      (*account, now - SLOW_SECONDS)).fetchone()[0]


def _pairs(db, statuses, skip=None):
    marks = ",".join("?" * len(statuses))
    for row in db.execute(f"SELECT task_id, plan, worker_id FROM tasks WHERE worker_id IS NOT NULL AND status IN ({marks})", statuses):
        if row["task_id"] != skip:
            yield row["worker_id"], json.loads(row["plan"]).get("adapter")


def _usage(db, now):
    return db.execute("""SELECT worker_id, adapter, account_alias, count(*) AS runs,
                         COALESCE(SUM(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)), 0) AS tokens
                         FROM usage WHERE started > ? GROUP BY worker_id, adapter, account_alias""", (now - WINDOW,)).fetchall()


def load(db, now, skip=None):
    """{(worker_id, adapter): sort key}: least busy account first, then
    least used, then the least busy of its machines. `skip` is the task being planned."""
    known = index(db)
    if not known:
        return {}
    here = dict.fromkeys(known, 0)
    active, used = dict.fromkeys(known.values(), 0), dict.fromkeys(known.values(), (0, 0))
    for pair in _pairs(db, ("awaiting_approval", "queued", "running", "uncertain"), skip):
        if pair in known:
            active[known[pair]] += 1
            here[pair] += 1
    for row in _usage(db, now):
        account = known.get((row["worker_id"], row["adapter"]))
        if account and account[2] == row["account_alias"]:
            used[account] = (used[account][0] + row["tokens"], used[account][1] + row["runs"])
    out = {}
    for pair, account in known.items():
        slow = _slow(db, account, now)
        out[pair] = (int(bool(slow) and active[account] > 0), active[account], int(bool(slow)), *used[account], here[pair])
    return out


def busy(db, worker_id, adapter, now):
    """Why this subscription takes no further task right now, or None."""
    known = index(db)
    account = known.get((worker_id, adapter))
    if account is None:
        return None
    running = sum(known.get(pair) == account for pair in _pairs(db, ("running",)))
    slow = _slow(db, account, now)
    if running >= (1 if slow else MAX_ACTIVE):
        why = "slowed down after reaching a limit" if slow else f"at its {MAX_ACTIVE} tasks at once"
        return f"The {adapter} subscription {account[2]} is {why}. This task starts when a running one ends."
    return None


def hit(db, worker_id, adapter, now):
    account = index(db).get((worker_id, adapter))
    if account:
        db.execute("INSERT INTO account_hits VALUES (?, ?, ?, ?)", (*account, now))


def failed(db, worker_id, adapter, failure, now):
    """Learn from one attempt's failure. Returns whether the provider suspended the account."""
    account = index(db).get((worker_id, adapter))
    if account is None:
        return False
    if failure["category"] == "rate_limited":
        hit(db, worker_id, adapter, now)
    elif failure["category"] == "auth_failed" and SUSPENDED.search(failure.get("detail", "")):
        db.execute("INSERT OR IGNORE INTO account_stops VALUES (?, ?, ?, ?)", (*account, now))
        team.audit(db, now, account[0], "account.stopped", account[2], adapter=adapter, machine=worker_id)
        team.notify(db, now, [account[0]], "account_stopped", None)
        return True
    return False


def resume(store, db, member_id, adapter):
    if not db.execute("DELETE FROM account_stops WHERE owner_id = ? AND adapter = ?", (member_id, adapter)).rowcount:
        raise KeyError(adapter)
    team.audit(db, store._now(), member_id, "account.resume", adapter)
    store._refresh(db)


def move_waiting(store, db):
    """Tasks that have not started leave an account that is held back, when another provider can take them.

    A plan someone approved by hand stays where it is and starts after the reset: moving it would
    throw that approval away. Tasks under a standing policy move and stay approved if it covers the new pair.
    """
    known, now = index(db), store._now()
    if not known:
        return
    held = {(r["worker_id"], r["adapter"]) for r in store._limits(db) if r["until"] > now} & set(known)
    if not held:
        return
    for row in db.execute("""SELECT task_id, task, plan, version, status, approved_by FROM tasks
                             WHERE status IN ('queued', 'awaiting_approval') AND worker_id IS NOT NULL ORDER BY rowid""").fetchall():
        task, old = json.loads(row["task"]), json.loads(row["plan"])
        if (old["worker_id"], old.get("adapter")) not in held or task.get("mode") == "manual":
            continue
        if row["status"] == "queued" and not (row["approved_by"] or "").startswith("policy:"):
            continue
        if db.execute("SELECT 1 FROM pipeline_steps WHERE task_id = ? AND phase = 'gated'", (row["task_id"],)).fetchone():
            continue
        new = store._route(db, task, row["task_id"])
        if new["worker_id"] and not team.same_plan(new, old):
            store._assign(db, row["task_id"], task, new, row["version"] + 1)


def overview(store, db, who):
    """Each subscription this member may see, with its machines and state."""
    now, known, stops = store._now(), index(db), _stops(db)
    limits, work = {}, {}
    for row in store._limits(db):
        account = known.get((row["worker_id"], row["adapter"]))
        if account and row["until"] > now and "rate_limited" in row["reason"]:
            limits[account] = max(row["until"], limits.get(account, 0))
    running = [known.get(pair) for pair in _pairs(db, ("running",))]
    waiting = [known.get(pair) for pair in _pairs(db, ("queued", "awaiting_approval"))]
    for row in _usage(db, now):
        account = known.get((row["worker_id"], row["adapter"]))
        if account and account[2] == row["account_alias"]:
            runs, tokens = work.get(account, (0, 0))
            work[account] = (runs + row["runs"], tokens + row["tokens"])
    out = []
    for account in sorted(set(known.values())):
        if account[0] != who["member_id"] and team.RANK[who["role"]] < team.RANK["maintainer"]:
            continue
        slow = _slow(db, account, now)
        state = "stopped" if account[:2] in stops else "limited" if account in limits else "slowed" if slow else "ok"
        runs, tokens = work.get(account, (0, 0))
        out.append({"owner_id": account[0], "adapter": account[1], "account_alias": account[2], "state": state,
                    "until": routing.iso(limits[account]) if state == "limited" else None,
                    "machines": sorted(w for (w, _), a in known.items() if a == account),
                    "running": running.count(account), "waiting": waiting.count(account), "limit_hits_24h": slow,
                    "runs_5h": runs, "tokens_5h": tokens, "mine": account[0] == who["member_id"]})
    return out
