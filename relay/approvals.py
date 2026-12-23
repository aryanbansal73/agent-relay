"""Approval requests, notifier channels and phone approvals with passkeys.

A request is created for the digest a task is waiting on. It is valid for 15 minutes and only while
the task still waits on that same digest, so a changed plan or an expiry invalidates it.
Notifications carry a pointer (title, project, assignment, spend cap and a link), never the plan.
"""
import logging
import secrets
from threading import Event, Thread
from time import time

import httpx

from .passkeys import PasskeyError, b64d, challenge_for

REQUEST_SECONDS = 15 * 60
NONCE_SECONDS = 5 * 60
log = logging.getLogger("relay.approvals")


def summary(read):
    """The pointer-sized description of a task read: no plan details, no inputs."""
    task, plan = read["task"], read["plan"]
    assignment = f"{plan['worker_id']}/{plan['adapter']}" if plan.get("worker_id") else None
    return {"title": task["objective"][:120], "project": task["project"], "assignment": assignment,
            "max_cost_usd": task.get("limits", {}).get("max_cost_usd")}


class WebhookNotifier:
    """POST a pointer-only JSON message to an owner-configured URL."""
    name = "webhook"

    def __init__(self, url):
        self.url = url

    def send(self, message):
        with httpx.Client(trust_env=False, timeout=5, follow_redirects=False) as client:
            client.post(self.url, json=message).raise_for_status()


class TelegramNotifier:
    """Delivery-only stub: v1 does not send anything to Telegram."""
    name = "telegram"

    def send(self, message):
        log.info("telegram notifier is a stub; not sent")


class SlackNotifier:
    """Delivery-only stub: v1 does not send anything to Slack."""
    name = "slack"

    def send(self, message):
        log.info("slack notifier is a stub; not sent")


class Approvals:
    def __init__(self, db, store, passkeys, *, clock=None, notifiers=(), base_url=None, task_ids=None,
                 review_ids=None):
        self.db, self.store, self.passkeys = db, store, passkeys
        self._now = clock or time
        self.notifiers = list(notifiers)  # the dashboard channel is the request list itself
        self.base_url = base_url
        self._task_ids = task_ids  # callable returning task IDs waiting for approval
        self._review_ids = review_ids  # callable returning task IDs in review
        self._stop = Event()
        self._thread = None
        self.sent = []

    # Lifecycle: a small poller notices tasks that start waiting after a re-plan.
    def start(self, interval=2.0):
        def loop():
            while not self._stop.wait(interval):
                try:
                    self.sync()
                except Exception:  # the store may be closing
                    return
        self._thread = Thread(target=loop, daemon=True, name="relay-approvals")
        self._thread.start()

    def close(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def sync(self):
        """Create requests for tasks waiting on a digest and expire or supersede stale ones."""
        now, created = self._now(), []
        waiting = {}
        for task_id in (self._task_ids() if self._task_ids else []):
            read = self.store.get(task_id)
            if read["status"] == "awaiting_approval":
                waiting[task_id] = read
        with self.db.tx() as c:
            c.execute("UPDATE approval_requests SET state = 'expired' WHERE state = 'pending' AND expires < ?", (now,))
            for row in c.execute("SELECT request_id, task_id, digest FROM approval_requests WHERE state = 'pending'").fetchall():
                read = waiting.get(row["task_id"])
                if read is None or read["digest"] != row["digest"]:
                    c.execute("UPDATE approval_requests SET state = 'superseded' WHERE request_id = ?", (row["request_id"],))
            for task_id, read in waiting.items():
                have = c.execute("SELECT 1 FROM approval_requests WHERE task_id = ? AND digest = ? AND state IN ('pending', 'expired')",
                                 (task_id, read["digest"])).fetchone()
                if have:
                    continue  # an expired request is not replaced on its own; the owner can still use the dashboard
                request_id = secrets.token_hex(16)
                c.execute("INSERT INTO approval_requests VALUES (?, ?, ?, ?, ?, 'pending', NULL)",
                          (request_id, task_id, read["digest"], now, now + REQUEST_SECONDS))
                created.append((request_id, read))
        for request_id, read in created:
            self._notify(request_id, read)
        self._sync_reviews()
        return [request_id for request_id, _ in created]

    def _sync_reviews(self):
        """One pointer per task that reaches review. Tasks already in review at start-up are not announced."""
        if self._review_ids is None:
            return
        ids = self._review_ids()
        with self.db.tx() as c:
            seeding = c.execute("SELECT 1 FROM sqlite_master WHERE name = 'review_notices'").fetchone() is None
            c.execute("CREATE TABLE IF NOT EXISTS review_notices (task_id TEXT PRIMARY KEY)")
            fresh = [t for t in ids if c.execute("SELECT 1 FROM review_notices WHERE task_id = ?", (t,)).fetchone() is None]
            c.executemany("INSERT INTO review_notices VALUES (?)", [(t,) for t in fresh])
        if seeding:
            return
        for task_id in fresh:
            message = {"type": "review", "task_id": task_id, "url": f"{self.base_url or ''}/dashboard/#/task/{task_id}"}
            self.sent.append(message)
            for notifier in self.notifiers:
                if notifier.name == "push":
                    Thread(target=self._send, args=(notifier, message), daemon=True).start()

    def renew(self, task_id):
        """A fresh request for the digest a task waits on (the owner asks, so an expired one is replaced)."""
        read = self.store.get(task_id)
        if read["status"] != "awaiting_approval":
            raise ValueError("Task is not awaiting approval")
        request_id, now = secrets.token_hex(16), self._now()
        with self.db.tx() as c:
            c.execute("UPDATE approval_requests SET state = 'superseded' WHERE task_id = ? AND state = 'pending'", (task_id,))
            c.execute("INSERT INTO approval_requests VALUES (?, ?, ?, ?, ?, 'pending', NULL)",
                      (request_id, task_id, read["digest"], now, now + REQUEST_SECONDS))
        self._notify(request_id, read)
        return {"request_id": request_id, "task_id": task_id, "digest": read["digest"],
                "expires_at": now + REQUEST_SECONDS}

    def _notify(self, request_id, read):
        message = {"type": "approval_request", "request_id": request_id, "task_id": read["task_id"], **summary(read),
                   "url": f"{self.base_url or ''}/dashboard/approve/{request_id}"}
        self.sent.append(message)
        for notifier in self.notifiers:
            Thread(target=self._send, args=(notifier, message), daemon=True).start()

    @staticmethod
    def _send(notifier, message):
        try:
            notifier.send(message)
        except Exception as exc:  # delivery is best effort and never decides anything
            log.warning("%s notification failed: %s", notifier.name, type(exc).__name__)

    def listing(self):
        now = self._now()
        with self.db.tx() as c:
            rows = c.execute("SELECT * FROM approval_requests ORDER BY created DESC LIMIT 100").fetchall()
        out = []
        for row in rows:
            state = "expired" if row["state"] == "pending" and row["expires"] < now else row["state"]
            out.append({"request_id": row["request_id"], "task_id": row["task_id"], "digest": row["digest"],
                        "expires_at": row["expires"], "state": state})
        return out

    def _request(self, request_id):
        with self.db.tx() as c:
            row = c.execute("SELECT * FROM approval_requests WHERE request_id = ?", (request_id,)).fetchone()
        if row is None:
            raise KeyError(request_id)
        return row

    def _live(self, row):
        """The task read when the request is still valid; otherwise raise ValueError (409)."""
        if row["state"] != "pending":
            raise ValueError(f"Approval request is {row['state']}")
        if row["expires"] < self._now():
            raise ValueError("Approval request expired")
        read = self.store.get(row["task_id"])
        if read["status"] != "awaiting_approval" or read["digest"] != row["digest"]:
            raise ValueError("The plan changed after this request was made")
        return read

    def describe(self, request_id):
        """What the approval page shows and the nonce it must sign over."""
        row = self._request(request_id)
        read = self._live(row)
        nonce = secrets.token_hex(16)
        with self.db.tx() as c:
            now = self._now()
            c.execute("DELETE FROM approval_nonces WHERE expires < ?", (now,))
            old = c.execute("SELECT nonce FROM approval_nonces WHERE request_id = ? ORDER BY expires DESC LIMIT -1 OFFSET 19",
                            (request_id,)).fetchall()
            c.executemany("DELETE FROM approval_nonces WHERE nonce = ?", [(o["nonce"],) for o in old])
            c.execute("INSERT INTO approval_nonces VALUES (?, ?, ?)", (nonce, request_id, now + NONCE_SECONDS))
        return {"request_id": request_id, "task_id": row["task_id"], "digest": row["digest"],
                "expires_at": row["expires"], "nonce": nonce, "rp_id": self.passkeys.rp_id,
                "credential_ids": self.passkeys.credential_ids(),
                "plan": {"worker_id": read["plan"].get("worker_id"), "adapter": read["plan"].get("adapter"),
                         "reason": read["plan"].get("reason")},
                **summary(read)}

    def decide(self, request_id, nonce, decision, assertion):
        """Verify a passkey assertion over this request and record the decision against its digest."""
        row = self._request(request_id)
        self._live(row)
        with self.db.tx() as c:  # a nonce is spent by its first use, successful or not
            found = c.execute("SELECT expires FROM approval_nonces WHERE nonce = ? AND request_id = ?",
                              (nonce, request_id)).fetchone()
            if found is None or found["expires"] < self._now():
                raise PasskeyError("Unknown or expired nonce")
            c.execute("DELETE FROM approval_nonces WHERE nonce = ?", (nonce,))
        credential = self.passkeys.verify_assertion(challenge_for(request_id, row["digest"], nonce, decision), **assertion)
        # The store refuses a stale digest, so a plan that changed between the checks still fails.
        result = self.store.decide(row["task_id"], row["digest"], decision)
        with self.db.tx() as c:
            c.execute("UPDATE approval_requests SET state = ?, decided_by = ? WHERE request_id = ?",
                      ("approved" if decision == "approve" else "rejected", "passkey:" + credential, request_id))
        return {"request_id": request_id, "task_id": row["task_id"], "status": result["status"],
                "decided_by": "passkey"}

    def mark_decided(self, task_id, digest, decision):
        """A decision made another way (CLI, dashboard) settles the pending requests for that digest."""
        with self.db.tx() as c:
            c.execute("UPDATE approval_requests SET state = ?, decided_by = 'owner' WHERE task_id = ? AND digest = ? AND state = 'pending'",
                      ("approved" if decision == "approve" else "rejected" if decision == "reject" else "superseded",
                       task_id, digest))
