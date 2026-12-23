"""Approval requests, notifier channels and phone approvals with passkeys.

A request is created for the digest a task is waiting on. It is valid for 15 minutes and only while
the task still waits on that same digest, so a changed plan or an expiry invalidates it.
Notifications carry a pointer (title, project, assignment, spend cap and a link), never the plan.
"""
import logging
import secrets
from pathlib import Path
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


def _text(message):
    """One short plain-text line set for chat channels: still only the pointer fields."""
    parts = [message.get("title") or "A task needs approval"]
    detail = [f"project {message['project']}"] if message.get("project") else []
    if message.get("assignment"):
        detail.append(message["assignment"])
    if message.get("max_cost_usd") is not None:
        detail.append(f"cap ${message['max_cost_usd']}")
    if detail:
        parts.append(" · ".join(detail))
    if message.get("url", "").startswith("https://"):
        parts.append(f"Review and approve: {message['url']}")
    else:
        parts.append("Open the dashboard to review it.")
    return "\n".join(parts)


def _secret(path):
    """Read a token from a file the owner made, so it never appears in argv or shell history."""
    value = Path(path).read_text().strip()
    if not value:
        raise ValueError(f"{path} is empty")
    return value


class NtfyNotifier:
    """Push through ntfy (ntfy.sh or self-hosted): an instant phone notification with a tap-to-open link.

    The topic name is the only secret on ntfy.sh, so use a long random one, or a self-hosted server
    with an access token. The message is the pointer text; tapping it opens the approval page,
    which still asks for a passkey.
    """
    name = "ntfy"

    def __init__(self, url, token=None):
        if not url.startswith("https://"):
            raise ValueError("ntfy URL must be https://SERVER/TOPIC")
        self.url, self.token = url, token

    def send(self, message):
        headers = {"Title": "Agent Relay: approval needed", "Tags": "robot", "Priority": "high"}
        if message.get("url", "").startswith("https://"):
            headers["Click"] = message["url"]
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        with httpx.Client(trust_env=False, timeout=5, follow_redirects=False) as client:
            client.post(self.url, content=_text(message).encode(), headers=headers).raise_for_status()


class TelegramNotifier:
    """Send the pointer text to one chat through a bot. Delivery only: replies are never read."""
    name = "telegram"
    API = "https://api.telegram.org"

    def __init__(self, token, chat_id):
        if not str(chat_id).lstrip("-").isdigit():
            raise ValueError("Telegram chat ID must be a number")
        self.token, self.chat_id = token, str(chat_id)

    def send(self, message):
        with httpx.Client(trust_env=False, timeout=5, follow_redirects=False) as client:
            client.post(f"{self.API}/bot{self.token}/sendMessage", json={
                "chat_id": self.chat_id, "text": _text(message), "disable_web_page_preview": True,
            }).raise_for_status()


class SlackNotifier:
    """Post the pointer text to a Slack incoming webhook. Delivery only: nothing is read back."""
    name = "slack"

    def __init__(self, webhook_url):
        if not webhook_url.startswith("https://hooks.slack.com/"):
            raise ValueError("Slack webhook URL must start with https://hooks.slack.com/")
        self.url = webhook_url

    def send(self, message):
        with httpx.Client(trust_env=False, timeout=5, follow_redirects=False) as client:
            client.post(self.url, json={"text": _text(message)}).raise_for_status()


def notifiers_from(*, ntfy_url=None, ntfy_token_file=None, telegram_token_file=None, telegram_chat_id=None,
                   slack_webhook_file=None):
    """Build the configured chat and push channels. Secrets come from files, never arguments."""
    channels = []
    if ntfy_url:
        channels.append(NtfyNotifier(ntfy_url, _secret(ntfy_token_file) if ntfy_token_file else None))
    if telegram_token_file or telegram_chat_id:
        if not (telegram_token_file and telegram_chat_id):
            raise ValueError("Telegram needs both --telegram-token-file and --telegram-chat-id")
        channels.append(TelegramNotifier(_secret(telegram_token_file), telegram_chat_id))
    if slack_webhook_file:
        channels.append(SlackNotifier(_secret(slack_webhook_file)))
    return channels


class Approvals:
    def __init__(self, db, store, passkeys, *, clock=None, notifiers=(), base_url=None, task_ids=None,
                 review_ids=None, recipients=None, may_approve=None):
        self.db, self.store, self.passkeys = db, store, passkeys
        self._now = clock or time
        self.notifiers = list(notifiers)  # the dashboard channel is the request list itself
        self.base_url = base_url
        self._task_ids = task_ids  # callable returning task IDs waiting for approval
        self._review_ids = review_ids  # callable returning task IDs in review
        # Who hears about a task ("approval" or "review") as member IDs, and who may approve it.
        self._recipients = recipients or (lambda kind, read: None)
        self._may_approve = may_approve or (lambda member_id, read: True)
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
            self.push(message, self._recipients("review", {"task_id": task_id, "task": None}))

    def push(self, message, members=None):
        """Phones only, for things that are not a request to approve."""
        for notifier in self.notifiers:
            if notifier.name == "push":
                Thread(target=self._send, args=(notifier, message, members), daemon=True).start()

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
        members = self._recipients("approval", read)
        for notifier in self.notifiers:
            Thread(target=self._send, args=(notifier, message, members), daemon=True).start()

    @staticmethod
    def _send(notifier, message, members=None):
        try:
            if notifier.name == "push":
                notifier.send(message, members)
            else:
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
                "credential_ids": self.passkeys.credential_ids(self._recipients("credentials", read)),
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
        member_id = self.passkeys.member_of(credential)
        if member_id is None or not self._may_approve(member_id, self.store.get(row["task_id"])):
            raise PasskeyError("This passkey's owner may not approve this task")
        # The store refuses a stale digest, so a plan that changed between the checks still fails.
        result = self.store.decide(row["task_id"], row["digest"], decision, member_id)
        if result["status"] == "awaiting_approval":  # this plan needs a second person: the request stays open
            return {"request_id": request_id, "task_id": row["task_id"], "status": result["status"],
                    "decided_by": "passkey", "approvals": len(result["board"]["approvals"])}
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
