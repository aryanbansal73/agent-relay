"""Triggers: GitHub webhooks and cron schedules that create tasks which always wait for approval.

State (enrolled repositories, schedules, untrusted trigger context) lives in its own SQLite file
next to the hub database. Trigger-created tasks are ordinary submissions of an owner-approved
template with a `trigger` field; text from GitHub is never copied into the task, only stored as
untrusted context that the owner can read.
"""
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from time import time

from fastapi import HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

GITHUB_PATH = "/v1/triggers/github"
MAX_WEBHOOK_BYTES = 1_000_000
MAX_CONTEXT_CHARS = 8000
REPO = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
SIGNATURE = re.compile(r"^sha256=[0-9a-f]{64}$")
COMMANDS = {"/relay review": "review", "/relay fix": "fix"}
SCHEDULE_TICK = 5.0
SCHEDULE_LOOKBACK_MINUTES = 10
log = logging.getLogger("relay.triggers")


# Cron (5 fields, UTC, minute resolution)

_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


def _field(text, lo, hi):
    values = set()
    for part in text.split(","):
        span, slash, step = part.partition("/")
        if slash and not (step.isascii() and step.isdigit() and int(step) >= 1):
            raise ValueError(f"Bad cron step in {text!r}")
        step = int(step) if slash else 1
        if span == "*":
            first, last = lo, hi
        else:
            ends = span.split("-")
            if len(ends) > 2 or not all(e.isascii() and e.isdigit() for e in ends):
                raise ValueError(f"Bad cron field {text!r}")
            first, last = int(ends[0]), int(ends[-1])
            if slash and len(ends) == 1:
                raise ValueError(f"Bad cron field {text!r}: a step needs * or a range")
            if not lo <= first <= last <= hi:
                raise ValueError(f"Cron field {text!r} is outside {lo}-{hi}")
        values.update(range(first, last + 1, step))
    return frozenset(values)


class Cron:
    """A parsed 5-field cron expression. Day of month and day of week combine as in Vixie cron:
    if both are restricted, either may match; if one starts with *, both must match."""

    def __init__(self, text):
        fields = text.split()
        if len(fields) != 5:
            raise ValueError("Expected 5 cron fields: minute hour day-of-month month day-of-week")
        self.text = " ".join(fields)
        sets = [_field(f, lo, hi) for f, (lo, hi) in zip(fields, _RANGES)]
        self.minute, self.hour, self.dom, self.month, dow = sets
        self.dow = frozenset(d % 7 for d in dow)  # 7 is Sunday too
        self._dom_star, self._dow_star = fields[2].startswith("*"), fields[4].startswith("*")

    def matches(self, when: datetime):
        if when.minute not in self.minute or when.hour not in self.hour or when.month not in self.month:
            return False
        dom, dow = when.day in self.dom, when.isoweekday() % 7 in self.dow
        return (dom and dow) if (self._dom_star or self._dow_star) else (dom or dow)


def minute_key(minute):
    return datetime.fromtimestamp(minute * 60, timezone.utc).strftime("%Y%m%dT%H%MZ")


class Triggers:
    def __init__(self, path, submit, validate_task, *, clock=None):
        self._now = clock or time
        self._submit = submit  # (idempotency_key, task) -> task read; owner-submission checks apply
        self._validate = validate_task
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock, self._db as db:
            db.execute("CREATE TABLE IF NOT EXISTS repos (repo TEXT PRIMARY KEY, name TEXT NOT NULL, template TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS schedules (
                schedule_id INTEGER PRIMARY KEY AUTOINCREMENT, cron TEXT NOT NULL, template TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS contexts (
                task_id TEXT PRIMARY KEY, kind TEXT NOT NULL, source_ref TEXT NOT NULL, author TEXT,
                command TEXT, title TEXT, body TEXT)""")
        self._checked = None
        self._stop = threading.Event()
        self._thread = None

    def close(self):
        self.stop()
        with self._lock:
            self._db.close()

    # Enrollment

    def add_repo(self, name, template):
        if not REPO.fullmatch(name):
            raise ValueError("Repository must look like OWNER/REPO")
        self._check_template(template)
        with self._lock, self._db as db:
            db.execute("INSERT INTO repos VALUES (?, ?, ?) ON CONFLICT (repo) DO UPDATE SET "
                       "name = excluded.name, template = excluded.template",
                       (name.casefold(), name, json.dumps(template, sort_keys=True)))
        return name

    def add_schedule(self, cron, template):
        cron = Cron(cron).text
        self._check_template(template)
        with self._lock, self._db as db:
            return db.execute("INSERT INTO schedules (cron, template) VALUES (?, ?)",
                              (cron, json.dumps(template, sort_keys=True))).lastrowid

    def _check_template(self, template):
        self._validate(dict(template, trigger={"kind": "owner", "source_ref": "template"}))

    def listing(self):
        with self._lock, self._db as db:
            return {"repos": [r["name"] for r in db.execute("SELECT name FROM repos ORDER BY name")],
                    "schedules": [{"schedule_id": r["schedule_id"], "cron": r["cron"]}
                                  for r in db.execute("SELECT * FROM schedules ORDER BY schedule_id")]}

    def _template(self, table, key, column):
        with self._lock, self._db as db:
            row = db.execute(f"SELECT template FROM {table} WHERE {column} = ?", (key,)).fetchone()
        return json.loads(row["template"]) if row else None

    def context(self, task_id):
        with self._lock, self._db as db:
            row = db.execute("SELECT * FROM contexts WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(task_id)
        return {"untrusted": True, "task_id": task_id, **{k: row[k] for k in
                ("kind", "source_ref", "author", "command", "title", "body")}}

    # Task creation

    def _create(self, key, template, kind, source_ref, context=None):
        task = dict(template, trigger={"kind": kind, "source_ref": source_ref})
        self._validate(task)
        try:
            created = self._submit(key, task)
        except ValueError:
            return None  # the key was used for a different task: this firing already happened
        if context is not None:
            with self._lock, self._db as db:
                db.execute("INSERT OR IGNORE INTO contexts VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (created["task_id"], kind, source_ref, *context))
        return created

    # GitHub

    def github(self, event, payload, owner_login, delivery):
        """Returns (task read or None, ignored reason or None)."""
        if not owner_login:
            return None, "no owner login is configured (--github-owner)"
        if event == "issues":
            return self._issue_label(payload, owner_login, delivery)
        if event == "issue_comment":
            return self._pr_comment(payload, owner_login, delivery)
        return None, f"event {event!r} is not a trigger"

    @staticmethod
    def _login(value):
        login = value.get("login") if isinstance(value, dict) else None
        return login if isinstance(login, str) else None

    def _is_owner(self, login, owner_login):
        return login is not None and login.casefold() == owner_login.casefold()

    def _target(self, payload):
        """The enrolled repository's template, its name and the issue number, or an ignore reason."""
        repo = payload.get("repository")
        name = repo.get("full_name") if isinstance(repo, dict) else None
        issue = payload.get("issue")
        number = issue.get("number") if isinstance(issue, dict) else None
        if not isinstance(name, str) or not REPO.fullmatch(name) or isinstance(number, bool) \
                or not isinstance(number, int) or number < 1:
            return None, "malformed repository or issue"
        template = self._template("repos", name.casefold(), "repo")
        if template is None:
            return None, "repository is not enrolled"
        return (template, name, number), None

    @staticmethod
    def _text(value):
        return value[:MAX_CONTEXT_CHARS] if isinstance(value, str) else None

    def _issue_label(self, payload, owner_login, delivery):
        if payload.get("action") != "labeled":
            return None, "issues action is not labeled"
        label = payload.get("label")
        label = label.get("name") if isinstance(label, dict) else None
        if not isinstance(label, str) or not label.startswith("relay:"):
            return None, "label does not start with relay:"
        sender = self._login(payload.get("sender"))
        if not self._is_owner(sender, owner_login):
            return None, "sender is not the configured owner"
        target, reason = self._target(payload)
        if reason:
            return None, reason
        template, name, number = target
        issue = payload["issue"]
        created = self._create(f"github-{delivery}", template, "github_label", f"{name}#{number}",
                               (sender, label, self._text(issue.get("title")), self._text(issue.get("body"))))
        return created, None if created else "duplicate delivery"

    def _pr_comment(self, payload, owner_login, delivery):
        if payload.get("action") != "created":
            return None, "issue_comment action is not created"
        issue = payload.get("issue")
        if not isinstance(issue, dict) or not isinstance(issue.get("pull_request"), dict):
            return None, "comment is not on a pull request"
        comment = payload.get("comment")
        body = comment.get("body") if isinstance(comment, dict) else None
        if not isinstance(body, str):
            return None, "comment has no body"
        command = COMMANDS.get(body.split("\n", 1)[0].strip())
        if command is None:
            return None, "first line is not /relay review or /relay fix"
        author = self._login(comment.get("user"))
        if not (self._is_owner(author, owner_login) and self._is_owner(self._login(payload.get("sender")), owner_login)):
            return None, "comment author is not the configured owner"
        target, reason = self._target(payload)
        if reason:
            return None, reason
        template, name, number = target
        created = self._create(f"github-{delivery}", template, "github_comment", f"{name}#{number}",
                               (author, command, self._text(issue.get("title")), self._text(body)))
        return created, None if created else "duplicate delivery"

    # Schedules

    def run_due(self, now=None):
        """Create tasks for every schedule due in the minutes since the last check. Returns them."""
        now = self._now() if now is None else now
        minute = int(now // 60)
        first = minute if self._checked is None else max(self._checked + 1, minute - SCHEDULE_LOOKBACK_MINUTES)
        self._checked = max(minute, self._checked or minute)
        with self._lock, self._db as db:
            schedules = [dict(r) for r in db.execute("SELECT * FROM schedules ORDER BY schedule_id")]
        fired = []
        for m in range(first, minute + 1):
            when = datetime.fromtimestamp(m * 60, timezone.utc)
            for schedule in schedules:
                try:
                    if not Cron(schedule["cron"]).matches(when):
                        continue
                    created = self._create(f"schedule:{schedule['schedule_id']}:{minute_key(m)}",
                                           json.loads(schedule["template"]), "schedule",
                                           f"schedule:{schedule['schedule_id']}")
                except Exception:  # one bad schedule never stops the others
                    log.exception("schedule %s failed", schedule["schedule_id"])
                    continue
                if created:
                    fired.append(created)
        return fired

    def start(self):
        if self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="relay-schedules", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.run_due()
            except Exception:
                log.exception("schedule check failed")
            self._stop.wait(SCHEDULE_TICK)


def ensure_secret(path: Path) -> bytes:
    """The webhook secret, created with mode 0600 on first use."""
    path = Path(path)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return path.read_bytes().strip()
    secret = os.urandom(32).hex().encode()
    with os.fdopen(fd, "wb") as stream:
        stream.write(secret)
    return secret


class HostGate(TrustedHostMiddleware):
    """The loopback host check, except for the signed webhook route, which a tunnel delivers under
    its public host name. That route authenticates with an HMAC, so the host adds nothing."""

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] == "POST" and scope["path"] == GITHUB_PATH:
            await self.app(scope, receive, send)
        else:
            await super().__call__(scope, receive, send)


def install_triggers(app, triggers, owner, *, secret, github_owner):
    """Add the webhook route (no bearer; signature only) and the owner's enrollment routes."""
    secret = secret.encode() if isinstance(secret, str) else secret

    @app.post(GITHUB_PATH)
    async def github(request: Request):
        signature = request.headers.get("x-hub-signature-256", "")
        if not secret or not SIGNATURE.fullmatch(signature):
            raise HTTPException(401, "Signature required")
        declared = request.headers.get("content-length", "")
        if declared and not (declared.isascii() and declared.isdigit()):
            raise HTTPException(400, "Bad Content-Length")
        if declared and int(declared) > MAX_WEBHOOK_BYTES:
            raise HTTPException(413, f"Webhooks are limited to {MAX_WEBHOOK_BYTES} bytes")
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_WEBHOOK_BYTES:
                raise HTTPException(413, f"Webhooks are limited to {MAX_WEBHOOK_BYTES} bytes")
        expected = "sha256=" + hmac.new(secret, bytes(body), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature.encode(), expected.encode()):
            raise HTTPException(401, "Bad signature")
        try:
            payload = json.loads(body)
        except ValueError:
            raise HTTPException(400, "Body is not JSON") from None
        if not isinstance(payload, dict):
            raise HTTPException(400, "Body is not a JSON object")
        event = request.headers.get("x-github-event", "")
        delivery = request.headers.get("x-github-delivery", "")
        if not re.fullmatch(r"[\w.-]{1,100}", delivery):
            delivery = hashlib.sha256(bytes(body)).hexdigest()[:32]
        created, ignored = await run_in_threadpool(triggers.github, event, payload, github_owner, delivery)
        if created is None:
            return JSONResponse({"ignored": ignored}, status_code=202)
        return JSONResponse({"task_id": created["task_id"], "status": created["status"]}, status_code=201)

    @app.post("/v1/triggers/repos", dependencies=owner)
    def add_repo(body: dict):
        if set(body) != {"repo", "template"} or not isinstance(body["repo"], str) or not isinstance(body["template"], dict):
            raise HTTPException(422, "Expected repo and template")
        try:
            return {"repo": triggers.add_repo(body["repo"], body["template"])}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post("/v1/triggers/schedules", dependencies=owner)
    def add_schedule(body: dict):
        if set(body) != {"cron", "template"} or not isinstance(body["cron"], str) or not isinstance(body["template"], dict):
            raise HTTPException(422, "Expected cron and template")
        try:
            return {"schedule_id": triggers.add_schedule(body["cron"], body["template"]), "cron": Cron(body["cron"]).text}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get("/v1/triggers", dependencies=owner)
    def listing():
        return triggers.listing()

    @app.get("/v1/tasks/{task_id}/trigger-context", dependencies=owner)
    def context(task_id: str):
        return triggers.context(task_id)
