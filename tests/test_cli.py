"""Exercise the documented demo through a real loopback socket."""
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
    finally:
        server.terminate()
        server.wait(timeout=10)
