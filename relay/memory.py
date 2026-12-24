"""Project-scoped, provisional handoffs for the local synthetic demo."""

import hashlib
import json
import re
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from threading import Lock
from time import time

from jsonschema import Draft202012Validator, FormatChecker

from . import db as dbs

_SCHEMA = Path(__file__).resolve().parents[1] / "schemas" / "handoff.schema.json"
_HANDOFF = Draft202012Validator(json.loads(_SCHEMA.read_text()), format_checker=FormatChecker())


def _digest(text):
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def _prepare(project, handoff, artifacts):
    body = deepcopy(handoff)
    error = next(_HANDOFF.iter_errors(body), None)
    if error:
        raise ValueError(f"{error.json_path}: {error.validator} failed")
    if body["project"] != project:
        raise PermissionError("Handoff outside project")
    if body["status"] != "provisional":
        raise ValueError("Only provisional handoffs can be proposed")
    expires = None
    if "expires_at" in body:
        expires = datetime.fromisoformat(body["expires_at"].upper()).timestamp()
        created = datetime.fromisoformat(body["created_at"].upper()).timestamp()
        if expires <= max(created, time()):
            raise ValueError("Expired or invalid handoff lifetime")

    refs = {item["digest"] for item in body.get("artifacts", [])}
    refs.update(test["log_artifact"] for test in body.get("tests", []) if "log_artifact" in test)
    for claim in body["observations"] + body.get("decisions", []):
        evidence = [s.strip() for s in claim.get("evidence", []) if s.strip()]
        if not evidence:
            claim["confidence"] = "guess"
        refs.update(s for s in evidence if s.startswith("sha256:"))

    if not isinstance(artifacts, dict) or refs != artifacts.keys():
        raise ValueError("Supply exactly the artifacts referenced by this handoff")
    for digest, text in artifacts.items():
        if not isinstance(text, str) or _digest(text) != digest:
            raise ValueError("Artifact digest mismatch")
    for item in body.get("artifacts", []):
        if "bytes" in item and item["bytes"] != len(artifacts[item["digest"]].encode()):
            raise ValueError("Artifact byte count mismatch")
    return body, expires


_TABLES = """
    CREATE TABLE IF NOT EXISTS members (
        principal TEXT NOT NULL, project TEXT NOT NULL, PRIMARY KEY (principal, project)
    );
    CREATE TABLE IF NOT EXISTS handoffs (
        id INTEGER PRIMARY KEY, project TEXT NOT NULL, handoff_id TEXT NOT NULL,
        expires REAL, UNIQUE (project, handoff_id)
    );
    CREATE TABLE IF NOT EXISTS artifacts (
        source INTEGER NOT NULL REFERENCES handoffs(id) ON DELETE CASCADE,
        digest TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY (digest, source)
    );
"""


def _create(db):
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(_TABLES)
    db.executescript("""
        CREATE VIRTUAL TABLE IF NOT EXISTS documents USING fts5(body);
        CREATE TRIGGER IF NOT EXISTS remove_document AFTER DELETE ON handoffs BEGIN
            DELETE FROM documents WHERE rowid = old.id;
        END;
    """)


def _create_postgres(db):
    db.executescript(_TABLES)
    # Words are split on anything that is not a letter or digit, as the SQLite index does.
    db.raw("""
        CREATE TABLE IF NOT EXISTS documents (
            rowid BIGINT PRIMARY KEY REFERENCES handoffs(id) ON DELETE CASCADE, body TEXT NOT NULL,
            words TSVECTOR GENERATED ALWAYS AS
                (to_tsvector('simple', regexp_replace(body, '[^[:alnum:]]+', ' ', 'g'))) STORED
        )
    """)
    db.raw("CREATE INDEX IF NOT EXISTS documents_words ON documents USING gin (words)")


class Memory:
    """Only the trusted local owner should be able to call grant and revoke."""

    def __init__(self, path):
        self._lock = Lock()
        self._db = dbs.connect(path)
        with self._lock, self._db as db:
            (_create_postgres if dbs.is_postgres(db) else _create)(db)
    def close(self):
        with self._lock:
            self._db.close()

    def grant(self, principal, project):
        if not all(isinstance(s, str) and s.strip() for s in (principal, project)):
            raise ValueError("Principal and project are required")
        with self._lock, self._db as db:
            db.execute("INSERT OR IGNORE INTO members VALUES (?, ?)", (principal, project))

    def revoke(self, principal, project):
        with self._lock, self._db as db:
            db.execute("DELETE FROM members WHERE principal=? AND project=?", (principal, project))

    @contextmanager
    def _scope(self, principal, project):
        # Keep authorization and use in one transaction even across processes.
        with self._lock, self._db as db:
            db.execute("BEGIN IMMEDIATE")
            if not isinstance(principal, str) or not isinstance(project, str) or not db.execute(
                "SELECT 1 FROM members WHERE principal=? AND project=?", (principal, project)
            ).fetchone():
                raise PermissionError("Project membership required")
            yield db

    def propose(self, principal, project, handoff, artifacts: dict[str, str]):
        with self._scope(principal, project) as db:
            body, expires = _prepare(project, handoff, artifacts)
            row = db.execute("""
                INSERT INTO handoffs(project, handoff_id, expires) VALUES (?, ?, ?)
                ON CONFLICT(project, handoff_id) DO NOTHING
            """, (project, body["handoff_id"], expires))
            if not row.rowcount:
                raise ValueError("Handoff already exists")
            document = json.dumps(body, ensure_ascii=False, allow_nan=False)
            db.execute("INSERT INTO documents(rowid, body) VALUES (?, ?)", (row.lastrowid, document))
            db.executemany("INSERT INTO artifacts VALUES (?, ?, ?)", (
                (row.lastrowid, digest, text) for digest, text in artifacts.items()
            ))
            return body

    def search(self, principal, project, query):
        with self._scope(principal, project) as db:
            # Quote tokens so user text can't introduce FTS operators or column filters.
            terms = re.findall(r"[^\W_]+", query) if isinstance(query, str) else []
            if not terms:
                raise ValueError("Provide a search term")
            if dbs.is_postgres(db):
                rows = db.raw("""
                    SELECT d.body FROM handoffs h JOIN documents d ON d.rowid = h.id
                    WHERE h.project = %s AND (h.expires IS NULL OR h.expires > %s)
                      AND d.words @@ plainto_tsquery('simple', %s) ORDER BY h.id DESC
                """, (project, time(), " ".join(terms)))
                return [json.loads(row[0]) for row in rows]
            match = " ".join(f'"{term}"' for term in terms)
            rows = db.execute("""
                SELECT d.body FROM handoffs h JOIN documents d ON d.rowid = h.id
                WHERE h.project=? AND (h.expires IS NULL OR h.expires>?) AND d.body MATCH ?
                ORDER BY h.id DESC
            """, (project, time(), match))
            return [json.loads(row[0]) for row in rows]

    def by_attempt(self, project, attempt_id):
        """Owner reconciliation: every handoff recorded by one attempt, expired ones included."""
        with self._lock, self._db as db:
            rows = db.execute("""
                SELECT d.body FROM handoffs h JOIN documents d ON d.rowid = h.id
                WHERE h.project = ? AND json_extract(d.body, '$.attempt_id') = ? ORDER BY h.id
            """, (project, attempt_id))
            return [json.loads(row[0]) for row in rows]

    def artifact(self, principal, project, digest):
        with self._scope(principal, project) as db:
            row = db.execute("""
                SELECT a.body FROM artifacts a JOIN handoffs h ON h.id = a.source
                WHERE h.project=? AND (h.expires IS NULL OR h.expires>?) AND a.digest=?
            """, (project, time(), digest)).fetchone()
            if row is None:
                raise KeyError(digest)
            if _digest(row[0]) != digest:
                raise ValueError("Stored artifact digest mismatch")
            return row[0]

    def delete(self, principal, project, handoff_id):
        with self._scope(principal, project) as db:
            deleted = db.execute(
                "DELETE FROM handoffs WHERE project=? AND handoff_id=?", (project, handoff_id)
            )
            if not deleted.rowcount:
                raise KeyError(handoff_id)
