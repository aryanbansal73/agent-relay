from datetime import datetime, timezone
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from relay.store import Store

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
TASK = json.loads((EXAMPLES / "task.json").read_text())
PLAN = dict(worker_id="local-mock", adapter="mock-a", reason="eligible")
WAIT = dict(worker_id=None, adapter=None, reason="no eligible worker")


def result(lease):
    body = json.loads((EXAMPLES / "lease-event.json").read_text())
    # Since phase 3 a patch_digest must name a patch uploaded on the attempt; these leases upload none.
    body["result"] = {k: v for k, v in body["result"].items() if k != "patch_digest"}
    return dict(body, lease_id=lease["lease_id"], attempt_id=lease["attempt_id"])


@pytest.fixture
def store(tmp_path):
    with closing(Store(tmp_path / "tasks.db")) as db:
        yield db


def approve(store):
    task = store.submit("k", TASK, PLAN)
    return store.decide(task["task_id"], task["digest"], "approve")


def test_concurrent_submit_claim_and_restart(tmp_path):
    path = tmp_path / "shared.db"
    with closing(Store(path)) as first, closing(Store(path)) as second:
        with ThreadPoolExecutor(max_workers=4) as pool:
            stores = [first, second] * 4
            tasks = list(pool.map(lambda db: db.submit("k", TASK, PLAN), stores))
            assert tasks == [tasks[0]] * len(stores)
            assert first.claim("local-mock") is None
            approved = approve(first)
            assert first.claim("other") is None
            leases = list(pool.map(lambda db: db.claim("local-mock"), stores))
            lease, = [entry for entry in leases if entry]
            assert lease["task_id"] == approved["task_id"]
    with closing(Store(path)) as reopened:
        assert reopened.claim("local-mock") is None
        assert reopened.event(lease["lease_id"], result(lease))["status"] == "review"


def test_duplicate_cannot_change_payload_or_plan(store):
    task = store.submit("k", TASK, WAIT)
    assert store.submit("k", TASK, PLAN) == task
    with pytest.raises(ValueError):
        store.submit("k", dict(TASK, objective="changed"), PLAN)
    assert task["status"] == "queued"
    assert store.claim("local-mock") is None
    with pytest.raises(ValueError):
        store.decide(task["task_id"], task["digest"], "approve")


def test_replan_consumes_old_approval_even_when_original_plan_returns(store):
    old = approve(store)
    task_id = old["task_id"]
    assert store.replan(task_id, dict(PLAN, adapter="mock-b"))["status"] == "awaiting_approval"
    new = store.replan(task_id, PLAN)
    assert store.claim("local-mock") is None
    with pytest.raises(ValueError, match="Stale"):
        store.decide(task_id, old["digest"], "approve")
    assert store.decide(task_id, new["digest"], "reject")["status"] == "cancelled"
    assert store.claim("local-mock") is None


def test_event_order_replay_and_terminal_state(store):
    approve(store)
    lease = store.claim("local-mock")
    key = lease["lease_id"]
    done = result(lease)
    progress = {k: done[k] for k in ("schema_version", "lease_id", "attempt_id", "sent_at")}
    progress.update(type="progress", seq=3)
    store.event(key, progress)
    for bad in (dict(progress, seq=2), dict(progress, progress="different"),
                dict(done, attempt_id="wrong"), dict(done, lease_id="other")):
        with pytest.raises(ValueError):
            store.event(key, bad)
    assert store.event(key, done)["status"] == "review"
    assert store.event(key, done)["events"] == [progress, done]
    with pytest.raises(ValueError):
        store.event(key, dict(done, seq=8))


def test_cancel_fences_running_attempt(store):
    task = approve(store)
    lease = store.claim("local-mock")
    store.decide(task["task_id"], task["digest"], "cancel")
    with pytest.raises(ValueError):
        store.event(lease["lease_id"], result(lease))
    assert store.get(task["task_id"])["events"] == []


def test_renewal_never_exceeds_wall_limit(store, monkeypatch):
    now = 100
    monkeypatch.setattr("relay.store.time", lambda: now)
    task = dict(TASK, limits=dict(TASK["limits"], wall_seconds=80))
    submitted = store.submit("k", task, PLAN)
    task_id = submitted["task_id"]
    store.decide(task_id, submitted["digest"], "approve")
    lease = store.claim("local-mock")
    key = lease["lease_id"]
    now += 50
    renewal = dict(schema_version=1, lease_id=key, attempt_id=lease["attempt_id"],
                   type="renew", seq=0, sent_at="2026-12-19T05:52:03Z")
    store.event(key, renewal)
    now += 29
    assert store.get(task_id)["status"] == "running"
    now += 1
    with pytest.raises(ValueError, match="expired"):
        store.event(key, result(lease))
    assert store.get(task_id)["status"] == "uncertain"
    assert store.claim("local-mock") is None


def heartbeat_body(state, **quota):
    body = json.loads((EXAMPLES / "worker-capabilities.json").read_text())
    body["worker_id"] = "local-mock"
    body["adapters"] = [{"adapter": "mock-a", "version": "0.0.0-synthetic", "account_alias": "t", "egress": "none",
                         "state": state, **({"quota": {"source": "provider_reported", **quota}} if quota else {})}]
    return body


def test_agent_supplied_reset_is_clamped_and_owner_can_clear_limits(tmp_path):
    now = 1_800_000_000
    with closing(Store(tmp_path / "t.db", clock=lambda: now)) as store:
        year_4000 = "4000-01-01T00:00:00Z"
        limits = store.heartbeat(heartbeat_body("rate_limited", resets_at=year_4000, limit_type="five_hour"))
        (limit,) = limits
        until = datetime.fromisoformat(limit["until"].replace("Z", "+00:00")).timestamp()
        assert until == now + 24 * 3600
        assert [entry["worker_id"] for entry in store.limits()] == ["local-mock"]
        assert store.clear_limits(adapter="other") == 0
        assert store.clear_limits(worker_id="local-mock", adapter="mock-a") == 1
        assert store.limits() == []


def test_ready_heartbeat_lifts_auth_failed_but_not_rate_limit(tmp_path):
    now = 1_800_000_000
    with closing(Store(tmp_path / "t.db", clock=lambda: now)) as store:
        with store._transaction() as db:
            store._limit(db, "local-mock", "mock-a", now + 3600, "auth_failed on attempt a1")
            store._limit(db, "local-mock", "mock-b", now + 3600, "rate_limited on attempt a2")
        ready = heartbeat_body("ready")
        ready["adapters"].append(dict(ready["adapters"][0], adapter="mock-b"))
        # Sent at the moment of the failure: not evidence that the credentials were fixed.
        ready["sent_at"] = datetime.fromtimestamp(now, timezone.utc).isoformat()
        store.heartbeat(ready)
        assert sorted(entry["adapter"] for entry in store.limits()) == ["mock-a", "mock-b"]
        ready["sent_at"] = datetime.fromtimestamp(now + 60, timezone.utc).isoformat()
        store.heartbeat(ready)
        assert [entry["adapter"] for entry in store.limits()] == ["mock-b"]


def test_many_tasks_are_read_with_one_round_of_planning(store, monkeypatch):
    ids = [store.submit(str(n), TASK, PLAN)["task_id"] for n in range(5)]
    rounds, refresh = [], store._refresh
    monkeypatch.setattr(store, "_refresh", lambda db: (rounds.append(1), refresh(db)))
    many, waiting = store.get_many(ids), store.awaiting()
    assert len(rounds) == 2 and [t["task_id"] for t in many] == ids
    assert many == [store.get(i) for i in ids]
    assert waiting == {t["task_id"]: t["digest"] for t in many}
    with pytest.raises(KeyError):
        store.get_many([ids[0], "missing"])
