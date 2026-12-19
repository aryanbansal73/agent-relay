"""Exercise the documented demo through a real loopback socket."""
import asyncio
import json
import socket
import subprocess
import sys
import time

import httpx


def test_cli(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    cli = [sys.executable, "-m", "relay", "--state", str(tmp_path), "--port", str(port)]

    def run(*args):
        return json.loads(subprocess.check_output([*cli, *args], timeout=15))

    server = subprocess.Popen([*cli, "serve"])
    try:
        with httpx.Client(trust_env=False, timeout=1) as client:
            for _ in range(100):
                assert server.poll() is None
                try:
                    response = client.get(f"http://127.0.0.1:{port}/v1/tasks/x/plan")
                    assert response.status_code == 403
                    break
                except httpx.ConnectError:
                    time.sleep(0.1)
            else:
                raise AssertionError("Hub did not start")
        task = run("submit", "examples/task.json", "--key", "cli-demo")
        assert run("work") is None
        run("approve", task["task_id"], task["digest"])
        assert run("work")["status"] == "review"
        assert run("show", task["task_id"])["events"][0]["result"]["outcome"] == "no_change"
        for name in ("diagnose", "reproduce"):
            task = run("submit", f"examples/{name}.json", "--key", name)
            run("approve", task["task_id"], task["digest"])
            event = run("work")["events"][0]
            if name == "diagnose":
                handoff_id = event["result"]["handoff_id"]
            else:
                assert event["result"]["handoff_id"] == handoff_id
                assert "observed" in event["progress"]

        task = run("submit", "examples/reproduce.json", "--key", "mcp-read")
        run("approve", task["task_id"], task["digest"])
        with httpx.Client(trust_env=False) as client:
            lease = client.post(
                f"http://127.0.0.1:{port}/v1/leases/claim",
                headers={"Authorization": "Bearer " + (tmp_path / "worker").read_text()},
                json={"worker_id": "local-mock"},
            ).raise_for_status().json()
        asyncio.run(check_memory(port, lease["memory_token"], handoff_id, run))
    finally:
        server.terminate()
        server.wait(timeout=10)


async def check_memory(port, token, handoff_id, run):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=sys.executable, args=["-m", "relay.mcp_server", "--port", str(port)],
        env={"RELAY_LEASE_TOKEN": token},
    )
    async with asyncio.timeout(40), stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            hits = await session.call_tool("search_memory", {"query": "parser"})
            assert not hits.isError
            record = json.loads(hits.content[0].text)
            assert record["handoff_id"] == handoff_id
            ref = {"digest": record["artifacts"][0]["digest"]}
            sample = await session.call_tool("read_artifact", ref)
            assert sample.content[0].text == "red,green,"
            assert run("forget", "parser-demo", handoff_id)["deleted"] == handoff_id
            assert (await session.call_tool("read_artifact", ref)).isError
