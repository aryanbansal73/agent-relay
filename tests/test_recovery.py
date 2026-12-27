from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from zipfile import ZipFile

from cryptography.fernet import Fernet
import pytest

from relay import recovery, devices, ca, db as dbs
from relay.memory import Memory
from relay.reproduce import diagnose
from relay.store import Store
from relay.worker import plan

pytestmark = pytest.mark.skipif(dbs.url() is not None, reason="archives hold SQLite files; test_database covers PostgreSQL")


def seed(state):
    state.mkdir()
    (state / "owner").write_text("old-owner")
    task = json.loads(Path("examples/task.json").read_text())
    with closing(Store(state / recovery.HUB)) as hub:
        for key in ("running", "queued"):
            result = hub.submit(key, task, plan(task))
            hub.decide(result["task_id"], result["digest"], "approve")
        lease = hub.claim("local-mock")
    packet = diagnose(lease)
    with closing(Memory(state / recovery.MEMORY)) as memory:
        memory.grant("alice", "parser-demo")
        memory.grant("bob", "parser-alt")
        memory.propose("alice", "parser-demo", packet["handoff"], packet["artifacts"])
    return lease, result, packet


def test_restore_paused_and_isolated(tmp_path):
    original, restored = tmp_path / "hub", tmp_path / "restored"
    lease, queued, packet = seed(original)
    authority = ca.CA(original / "ca")
    old_pin = authority.hub_fingerprint
    with closing(devices.Devices(original / recovery.FLEET, authority)) as registry:
        with registry._transaction() as db:
            for name in ("a", "b"):
                db.execute("INSERT INTO devices VALUES (?, 'active', ?, 0, NULL, NULL, NULL)", (name, name))
    with closing(sqlite3.connect(original / recovery.FLEET)) as db, db:
        db.execute("UPDATE devices SET state='revoked', revoked=10 WHERE worker_id='a'")
    archive, key = tmp_path / "demo.backup", tmp_path / "backup.key"
    recovery.create_file(key, Fernet.generate_key())
    recovery.backup(original, archive, key)
    assert b"SQLite format" not in archive.read_bytes()
    recovery.restore(restored, archive, key)
    assert set(p.name for p in restored.iterdir()) == {recovery.HUB, recovery.MEMORY, recovery.FLEET}
    with closing(Store(restored / recovery.HUB)) as hub:
        with hub._transaction() as db:
            assert db.execute("SELECT paused FROM control").fetchone()[0]
        assert hub.get(lease["task_id"])["status"] == "uncertain"
        assert hub.get(queued["task_id"])["status"] == "awaiting_approval"
        with pytest.raises(ValueError, match="Stale"):
            hub.decide(queued["task_id"], queued["digest"], "approve")
        assert hub.claim("local-mock") is None
    with closing(Memory(restored / recovery.MEMORY)) as memory:
        digest, data = next(iter(packet["artifacts"].items()))
        assert memory.artifact("alice", "parser-demo", digest) == data
        assert memory.search("alice", "parser-demo", "parser")
        assert memory.search("bob", "parser-alt", "parser") == []
        with pytest.raises(PermissionError):
            memory.artifact("bob", "parser-demo", digest)
    assert ca.CA(restored / "ca").hub_fingerprint != old_pin
    with closing(sqlite3.connect(restored / recovery.FLEET)) as db:
        assert db.execute("SELECT count(*) FROM devices WHERE state='revoked'").fetchone()[0] == 2
        assert db.execute("SELECT revoked FROM devices WHERE worker_id='a'").fetchone()[0] == 10
    with pytest.raises(FileExistsError):
        recovery.restore(restored, archive, key)


def test_restore_ends_shares_of_team_machines(tmp_path):
    original, restored = tmp_path / "hub", tmp_path / "restored"
    seed(original)
    with closing(Store(original / recovery.HUB)) as hub, hub._transaction() as db:
        db.execute("INSERT INTO session_machines VALUES ('m1', 'owner', 'env', 'box', 'hash', 1, NULL, 1)")
        db.execute("INSERT INTO session_shares VALUES ('m1', 'web', 'work', 1, '[]')")
        db.execute("INSERT INTO session_codes VALUES ('hash', 'owner', 9e9)")
    archive, key = tmp_path / "demo.backup", tmp_path / "backup.key"
    recovery.create_file(key, Fernet.generate_key())
    recovery.backup(original, archive, key)
    recovery.restore(restored, archive, key)
    with closing(sqlite3.connect(restored / recovery.HUB)) as db:
        assert db.execute("SELECT active FROM session_machines").fetchall() == [(0,)]
        assert db.execute("SELECT count(*) FROM session_shares").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM session_codes").fetchone() == (0,)


def test_corruption_and_bad_key(tmp_path):
    original, restored = tmp_path / "hub", tmp_path / "restored"
    seed(original)
    archive, key, wrong = tmp_path / "backup", tmp_path / "key", tmp_path / "wrong"
    for file in (key, wrong):
        recovery.create_file(file, Fernet.generate_key())
    recovery.backup(original, archive, key)
    recovery.restore(restored, archive, key)
    assert not (restored / recovery.FLEET).exists()
    missing = tmp_path / "missing"
    with pytest.raises(ValueError, match="authentication"):
        recovery.restore(missing, archive, wrong)
    archive.write_bytes(archive.read_bytes()[:-16])
    with pytest.raises(ValueError, match="authentication"):
        recovery.restore(missing, archive, key)
    assert not missing.exists()
    with closing(sqlite3.connect(original / recovery.MEMORY)) as db, db:
        db.execute("UPDATE artifacts SET body='changed'")
    with pytest.raises(ValueError, match="digest"):
        recovery.backup(original, tmp_path / "broken", key)


def test_verify_source_update(tmp_path):
    signing_key = tmp_path / "release.key"
    archive = tmp_path / "relay.zip"
    recovery.signing_keys(signing_key)
    public = tmp_path / "release.key.pub"
    recovery.package(archive, signing_key)
    inventory = recovery.verify(archive, public)
    assert "httpx" in inventory["installed"]
    assert any(c["name"] == "relay-worker" for c in inventory["cargo"])
    with ZipFile(archive) as package:
        assert "relay/worker.py" in package.namelist()
        assert all(".relay" not in p and "target/" not in p and not p.endswith((".key", ".sqlite"))
                   for p in package.namelist())
    archive.write_bytes(archive.read_bytes() + b"tampered")
    with pytest.raises(ValueError, match="signature"):
        recovery.verify(archive, public)


def test_real_hub_restarts_without_old_authority(tmp_path):
    from fastapi.testclient import TestClient
    from relay.api import create_app

    state, restored = tmp_path / "original", tmp_path / "restored"
    state.mkdir()
    owner = {"Authorization": "Bearer old-owner"}
    base = "http://127.0.0.1"
    with TestClient(create_app(state / recovery.HUB, "old-owner", "old-worker"), base_url=base) as client:
        assert not client.get("/v1/control", headers=owner).json()["paused"]
        task = json.loads(Path("examples/task.json").read_text())
        submitted = client.post("/v1/tasks", headers={**owner, "Idempotency-Key": "original"},
                                json=task).raise_for_status().json()
    archive, key = tmp_path / "bundle", tmp_path / "key"
    recovery.create_file(key, Fernet.generate_key())
    recovery.backup(state, archive, key)
    recovery.restore(restored, archive, key)
    assert (restored / recovery.TRACES).exists()
    assert (restored / recovery.TRIGGERS).exists()
    assert not (restored / "hub.sqlite.dashboard.sqlite").exists()
    with TestClient(create_app(restored / recovery.HUB, "new-owner", "new-worker"), base_url=base) as client:
        assert client.get("/v1/control", headers=owner).status_code == 403
        fresh = {"Authorization": "Bearer new-owner"}
        assert client.get("/v1/control", headers=fresh).json()["paused"]
        result = client.get(f"/v1/tasks/{submitted['task_id']}/plan", headers=fresh).json()
        assert result["digest"] != submitted["digest"]


def test_lease_artifact_integrity(tmp_path):
    state = tmp_path / "original"
    lease, _, _ = seed(state)
    with closing(Store(state / recovery.HUB)) as store:
        store.upload(lease["lease_id"], "patch", "fixture")
    with closing(sqlite3.connect(state / recovery.HUB)) as db, db:
        db.execute("UPDATE artifacts SET body='modified'")
    key = tmp_path / "key"
    recovery.create_file(key, Fernet.generate_key())
    with pytest.raises(ValueError, match="digest"):
        recovery.backup(state, tmp_path / "corrupt", key)
