"""The storage layer (relay.db) and moving between SQLite and PostgreSQL (relay.dbmove).

The PostgreSQL tests need RELAY_TEST_DATABASE_URL, a database they may create schemas in.
"""
import copy
import json
import multiprocessing
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from relay import db as dbs, dbmove, recovery
from relay.api import create_app
from relay.store import Store
from test_dashboard import TASK, bearer

URL = os.environ.get("RELAY_TEST_DATABASE_URL") or os.environ.get(dbs.URL_ENV)
postgres = pytest.mark.skipif(not URL, reason="RELAY_TEST_DATABASE_URL is not set")
ROOT = Path(__file__).parents[1]
CLOSED = 1  # nothing listens on port 1


@pytest.fixture(autouse=True)
def own_schemas(monkeypatch):
    monkeypatch.delenv(dbs.URL_ENV, raising=False)
    monkeypatch.setenv(dbs.SCHEMA_ENV, "auto")
    monkeypatch.setattr(dbs, "_url", None)


def fill(state, key="k"):
    """A hub with work in every kind of table that matters."""
    app = create_app(state / "hub.sqlite", "owner", "worker")
    owner = bearer(app)
    ids = []
    for i in range(3):
        task = dict(copy.deepcopy(TASK), objective=f"Umlaut ü, emoji 🙂, quote ' and percent %s, number {i}")
        ids.append(owner.post("/v1/tasks", json=task, headers={"Idempotency-Key": f"{key}{i}"}).json()["task_id"])
    assert owner.post("/v1/team/invites", json={"name": "Asha", "role": "member", "projects": []}).status_code == 200
    return app, ids


def rows(state, target):
    out = {}
    for name, path in dbmove.paths(state).items():
        with closing(dbs.connect(path, target=target)) as db:
            for table, columns in dbmove._tables(db).items():
                out[name, table] = sorted(repr(r) for r in dbmove._rows(db, table, [f'"{c}"' for c in columns], '1'))
    return out


def test_only_the_dialect_differences_are_translated():
    t = dbs.translate
    assert t("SELECT '?' , a FROM t WHERE b LIKE 'x%' AND c = ?") == "SELECT '?' , a FROM t WHERE b LIKE 'x%%' AND c = %s"
    assert t("INSERT OR IGNORE INTO t VALUES (?)").endswith("INTO t VALUES (%s) ON CONFLICT DO NOTHING")
    assert "rowid BIGINT" in t("CREATE TABLE t (a TEXT, b INTEGER)")
    assert t("SELECT length(CAST(body AS BLOB)) FROM t") == "SELECT octet_length(body) FROM t"


def test_nul_and_the_escape_character_survive():
    for text in ("a\x00b", "\ue000", "\ue000\ue002", "\ue000\x00\ue001", "plain"):
        assert "\x00" not in dbs._pack(text) and dbs._unpack(dbs._pack(text)) == text


def test_the_setting_comes_from_the_environment_then_the_state_folder(tmp_path, monkeypatch):
    dbs.configure(tmp_path)
    assert dbs.url() is None
    (tmp_path / dbs.URL_FILE).write_text("postgresql://from-file/x\n")
    dbs.configure(tmp_path)
    assert dbs.url() == "postgresql://from-file/x"
    monkeypatch.setenv(dbs.URL_ENV, "postgresql://from-env/x")
    dbs.configure(tmp_path)
    assert dbs.url() == "postgresql://from-env/x"


def test_status_never_shows_the_password(tmp_path, monkeypatch):
    monkeypatch.setattr(dbs, "_url", "postgresql://me:hunter2@db.example/relay")
    monkeypatch.setattr(dbs, "exists", lambda path: False)
    assert "hunter2" not in json.dumps(dbmove.status(tmp_path))


def test_a_password_is_refused_as_an_argument(tmp_path):
    out = subprocess.run([sys.executable, "-m", "relay", "--state", str(tmp_path), "database", "to-postgres",
                          "postgresql://me:hunter2@localhost/x"], cwd=ROOT, capture_output=True, text=True)
    assert out.returncode == 2 and "hunter2" not in out.stderr


@postgres
def test_there_and_back_again_changes_nothing(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    app, ids = fill(state)
    with closing(sqlite3.connect(state / "hub.sqlite")) as db, db:
        db.execute("INSERT INTO artifacts SELECT task_id, 'l', 'sha256:x', 'log', ? "
                   "FROM tasks LIMIT 1", ("nul \x00 and \ue000 end",))
    before = rows(state, "sqlite")
    counts = dbmove.to_postgres(state, URL, CLOSED)
    assert counts["hub"]["tasks"] == 3 and counts["hub"]["audit"] >= 1
    assert rows(state, URL) == before
    assert (state / dbs.URL_FILE).stat().st_mode & 0o777 == 0o600
    assert not list(state.glob("*.sqlite")) and (state / "hub.sqlite.before-postgres").exists()

    dbs.configure(state)
    moved = bearer(create_app(state / "hub.sqlite", "owner", "worker"))
    assert all(moved.get(f"/v1/tasks/{i}/plan").status_code == 200 for i in ids)
    made = moved.post("/v1/tasks", json=copy.deepcopy(TASK), headers={"Idempotency-Key": "after"})
    assert made.status_code in (200, 201)  # sequences continue after the copied rows
    now = rows(state, URL)

    dbmove.to_sqlite(state, CLOSED)
    assert not (state / dbs.URL_FILE).exists()
    dbs.configure(state)
    assert rows(state, "sqlite") == now
    back = bearer(create_app(state / "hub.sqlite", "owner", "worker"))
    assert back.get(f"/v1/tasks/{made.json()['task_id']}/plan").status_code == 200


@postgres
def test_a_destination_with_tasks_is_never_overwritten(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    fill(state)
    with dbs.using(URL):
        fill(state, "other")
    before = rows(state, URL)
    with pytest.raises(ValueError, match="already holds a hub"):
        dbmove.to_postgres(state, URL, CLOSED)
    assert rows(state, URL) == before and (state / "hub.sqlite").exists() and not (state / dbs.URL_FILE).exists()


@postgres
def test_a_failed_copy_leaves_sqlite_in_use_and_can_be_repeated(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    fill(state)
    digest, calls = dbmove._digest, []

    def damaged(found):
        calls.append(1)
        return (0, "") if len(calls) == 30 else digest(found)
    monkeypatch.setattr(dbmove, "_digest", damaged)
    with pytest.raises(ValueError, match="did not arrive unchanged"):
        dbmove.to_postgres(state, URL, CLOSED)
    assert (state / "hub.sqlite").exists() and not (state / dbs.URL_FILE).exists()
    monkeypatch.setattr(dbmove, "_digest", digest)
    assert dbmove.to_postgres(state, URL, CLOSED)["hub"]["tasks"] == 3


def test_a_running_hub_is_refused(tmp_path):
    import socket
    fill(tmp_path)
    with socket.create_server(("127.0.0.1", 0)) as server:
        with pytest.raises(ValueError, match="Stop the hub first"):
            dbmove.to_postgres(tmp_path, "postgresql://localhost/x", server.getsockname()[1])
    assert (tmp_path / "hub.sqlite").exists()


@postgres
def test_a_postgres_backup_restores(tmp_path, monkeypatch):
    state, restored = tmp_path / "state", tmp_path / "restored"
    state.mkdir()
    monkeypatch.setattr(dbs, "_url", URL)
    _, ids = fill(state)
    archive, key = tmp_path / "hub.backup", tmp_path / "backup.key"
    recovery.create_file(key, Fernet.generate_key())
    recovery.backup(state, archive, key)
    assert not list(state.iterdir()) or not list(state.rglob("*.sqlite"))
    monkeypatch.setattr(dbs, "_url", None)
    recovery.restore(restored, archive, key)
    with closing(Store(restored / "hub.sqlite")) as hub:
        assert hub.get(ids[0])["task_id"] == ids[0]


def _count(path, url, times):
    os.environ[dbs.SCHEMA_ENV] = "auto"
    with closing(dbs.connect(path, target=url)) as db:
        for _ in range(times):
            with db:
                db.execute("BEGIN IMMEDIATE")
                seen = db.execute("SELECT n FROM counter").fetchone()[0]
                db.execute("UPDATE counter SET n = ?", (seen + 1,))


@postgres
def test_writers_in_two_processes_take_turns(tmp_path):
    path = tmp_path / "hub.sqlite"
    with closing(dbs.connect(path, target=URL)) as db, db:
        db.execute("CREATE TABLE counter (n INTEGER)")
        db.execute("INSERT INTO counter VALUES (0)")
    spawn = multiprocessing.get_context("spawn")
    workers = [spawn.Process(target=_count, args=(path, URL, 50)) for _ in range(3)]
    [w.start() for w in workers], [w.join(60) for w in workers]
    with closing(dbs.connect(path, target=URL)) as db:
        assert db.execute("SELECT n FROM counter").fetchone()[0] == 150


@postgres
def test_an_idle_connection_that_was_cut_is_opened_again(tmp_path):
    path = tmp_path / "hub.sqlite"
    with closing(dbs.connect(path, target=URL)) as db, closing(dbs.connect(path, target=URL)) as other:
        pid = db.raw("SELECT pg_backend_pid()").fetchone()[0]
        db.commit()
        other.raw("SELECT pg_terminate_backend(%s)", (pid,))
        other.commit()
        assert db.execute("SELECT 1").fetchone()[0] == 1
