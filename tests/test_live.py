"""The live updates stream (relay.live, docs/backend-roadmap.md step 1)."""
import asyncio
import json

from fastapi.testclient import TestClient

from test_dashboard import HOST, TASK, bearer, hub, login, submit  # noqa: F401  (fixture)
from test_phones import pair, phone


class Connected:
    async def is_disconnected(self):
        return False


def frames(text):
    out = []
    for block in text.split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line and not line.startswith(":"))
        if "event" in lines:
            out.append((lines["event"], json.loads(lines["data"])))
    return out


def test_stream_needs_owner_auth(hub):
    assert TestClient(hub, base_url=HOST).get("/v1/stream").status_code == 403


def test_session_and_phone_can_open_the_stream(hub):
    hub.state.live.lifetime = 0.2
    client, _ = login(hub)
    response = client.get("/v1/stream")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    assert frames(response.text)[0] == ("hello", {"tasks": 0})
    token = pair(hub)["token"]
    assert phone(hub, token).get("/v1/stream").status_code == 200


def test_stream_sends_pointers_for_changed_tasks_only(hub):
    live = hub.state.live
    live.poll, live.min_gap = 5, 0

    async def run():
        stream = live.events(Connected(), lifetime=10)
        hello = await stream.__anext__()
        assert "event: hello" in hello
        created = await asyncio.to_thread(submit, hub, TASK, "live-1")
        frame = await asyncio.wait_for(stream.__anext__(), 3)  # woken by the commit, not the 5 s poll
        await stream.aclose()
        return created, frame

    created, frame = asyncio.run(run())
    [(event, data)] = frames(frame)
    assert event == "task" and data["task_id"] == created["task_id"] and data["status"] == "awaiting_approval"
    assert set(data) == {"task_id", "status", "version", "attempts", "seq"}  # no objective, plan or inputs
    assert TASK["objective"] not in frame


def test_stream_notices_writes_from_other_processes(hub):
    live = hub.state.live
    live.poll, live.min_gap = 0.1, 0
    live_changed, live.changed = live.changed, lambda: None  # as if the write happened elsewhere
    hub.state.dashboard.store.on_commit.clear()

    async def run():
        stream = live.events(Connected(), lifetime=10)
        await stream.__anext__()
        created = await asyncio.to_thread(submit, hub, TASK, "live-2")
        frame = await asyncio.wait_for(stream.__anext__(), 3)
        await stream.aclose()
        return created, frame

    created, frame = asyncio.run(run())
    live.changed = live_changed
    assert frames(frame)[0][1]["task_id"] == created["task_id"]


def test_stream_count_is_capped(hub):
    import relay.live as module
    live = hub.state.live
    fake = [(None, None)] * module.MAX_STREAMS
    live._subs.update((object(), i) for i, _ in enumerate(fake))
    assert bearer(hub).get("/v1/stream").status_code == 429
