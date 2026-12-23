"""Live updates: a server-sent events stream of task pointers (docs/backend-roadmap.md, step 1).

The stream says which task changed and its new status, never what is in it; clients fetch details
over the normal owner routes. Changes are found by comparing a small snapshot of the newest tasks
after every store commit in this process, and at least every `poll` seconds for other processes.
"""
import asyncio
import json
import sqlite3
from threading import Lock
from time import monotonic

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

SNAPSHOT = """
    SELECT t.task_id, t.status, t.version, t.attempts,
           (SELECT max(e.seq) FROM events e WHERE e.lease_id = t.lease_id) AS seq
    FROM tasks t ORDER BY t.rowid DESC LIMIT 200
"""
MAX_STREAMS = 16
STREAM_SECONDS = 600  # clients reconnect on their own; this bounds how long shutdown can wait


class Live:
    def __init__(self, hub_path, *, poll=2.0, keepalive=15.0, min_gap=0.25):
        self.poll, self.keepalive, self.min_gap = poll, keepalive, min_gap
        self.lifetime = STREAM_SECONDS
        self._db = sqlite3.connect(f"file:{hub_path}?mode=ro", uri=True, check_same_thread=False)
        self._db_lock = Lock()
        self._subs = set()
        self._closed = False

    def close(self):
        self._closed = True
        self.changed()
        with self._db_lock:
            self._db.close()

    def changed(self):
        """Called from any thread after the store commits."""
        for loop, event in list(self._subs):
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:  # that loop has closed
                self._subs.discard((loop, event))

    def snapshot(self):
        with self._db_lock:
            if self._closed:
                return {}
            rows = self._db.execute(SNAPSHOT).fetchall()
        return {r[0]: {"status": r[1], "version": r[2], "attempts": r[3], "seq": r[4]} for r in rows}

    @staticmethod
    def _frame(event, data):
        return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"

    async def events(self, request, *, lifetime=None):
        lifetime = self.lifetime if lifetime is None else lifetime
        loop, wake = asyncio.get_running_loop(), asyncio.Event()
        sub = (loop, wake)
        self._subs.add(sub)
        started = last_beat = monotonic()
        try:
            previous = await run_in_threadpool(self.snapshot)
            yield "retry: 3000\n\n" + self._frame("hello", {"tasks": len(previous)})
            while not self._closed and monotonic() - started < lifetime:
                try:
                    await asyncio.wait_for(wake.wait(), self.poll)
                except asyncio.TimeoutError:
                    pass
                wake.clear()
                if self._closed or await request.is_disconnected():
                    break
                current = await run_in_threadpool(self.snapshot)
                for task_id, row in current.items():
                    if previous.get(task_id) != row:
                        yield self._frame("task", {"task_id": task_id, **row})
                        last_beat = monotonic()
                previous = current
                if monotonic() - last_beat >= self.keepalive:
                    yield ": keepalive\n\n"
                    last_beat = monotonic()
                await asyncio.sleep(self.min_gap)  # coalesce bursts of commits
        finally:
            self._subs.discard(sub)


def install_live(app, live, owner):
    @app.get("/v1/stream", dependencies=owner)
    async def stream(request: Request):
        """Server-sent events: `task` events with a task ID, status, plan version and latest event number."""
        if len(live._subs) >= MAX_STREAMS:
            raise HTTPException(429, "Too many live streams open: close a dashboard tab")
        return StreamingResponse(live.events(request), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
