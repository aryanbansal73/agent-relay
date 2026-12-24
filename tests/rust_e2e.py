"""Harness for tests/test_rust_worker.py: a real hub on loopback and the Rust worker as a subprocess.

The hub is relay.api.create_app under uvicorn in a thread. The worker is
`relay-worker <command> --config FILE`, built once per session with cargo.
Every directory the sandbox touches lives under one world-readable temporary
root, because a root supervisor maps the agent to uid 65534 and that uid must
be able to reach the job's files.
"""

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

import httpx
import uvicorn

from relay import db as dbs, dbmove
from relay.api import create_app, worker_token_for


def _old_git():
    """The worker refuses to clone with git before 2.45.1; CI hosts may ship an older one."""
    out = subprocess.run(["git", "--version"], capture_output=True, text=True).stdout.split()
    version = tuple(int(part) for part in (out[2].split(".") + ["0", "0"])[:3] if part.isdigit()) if len(out) > 2 else ()
    return version < (2, 45, 1)


if _old_git():
    os.environ["RELAY_WORKER_ALLOW_OLD_GIT"] = "1"

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
HANDOFF_COMMIT = "d9a1dca16e2e4333d780bdc7211de103f9af347e"
TASK = json.loads((ROOT / "examples" / "task.json").read_text())
GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "Fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid", "GIT_COMMITTER_NAME": "Fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid", "GIT_AUTHOR_DATE": "2026-12-19T00:00:00Z",
    "GIT_COMMITTER_DATE": "2026-12-19T00:00:00Z",
}


def handoff_id(adapter, attempt_id):
    return "ho_" + hashlib.sha256(f"{adapter}:{attempt_id}".encode()).hexdigest()


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def mkdir(path):
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o755)
    return path


def git(cwd, *args):
    env = dict(os.environ, **GIT_ENV)
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def fixture_repo(path):
    """A small synthetic repository with the B01 parser and its tests. Returns HEAD."""
    mkdir(path)
    git(path, "init", "-q", "-b", "main")
    source = ROOT / "benchmarks" / "B01-parser-demo"
    for rel in ("src/parser.py", "tests/test_parser.py"):
        mkdir((path / rel).parent)
        shutil.copyfile(source / rel, path / rel)
    (path / "README.md").write_text("Synthetic fixture for the Rust worker end-to-end tests.\n")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "B01 fixture")
    return git(path, "rev-parse", "HEAD")


def has_commit(repo, commit):
    return subprocess.run(["git", "-c", "safe.directory=*", "-C", str(repo), "cat-file", "-e", f"{commit}^{{commit}}"],
                          capture_output=True).returncode == 0


def install_fake(name, directory):
    """Copy a fake CLI fixture to `directory/name`, executable by everyone."""
    target = mkdir(directory) / name
    shutil.copyfile(FIXTURES / f"fake_{name}.py", target)
    target.chmod(0o755)
    return target


def secret_file(path, value):
    mkdir(path.parent)
    path.write_text(value + "\n")
    path.chmod(0o600)
    return path


def task(**changes):
    body = json.loads(json.dumps(TASK))
    limits = changes.pop("limits", {})
    body.update(changes)
    body["limits"].update(limits)
    return body


class Hub:
    """The real hub on a free loopback port. stop() and start() keep the state directory."""

    def __init__(self, state):
        self.state = mkdir(state)
        self.tokens = {}
        for role in ("owner", "worker"):
            path = self.state / role
            path.write_text(f"{role}-{os.urandom(12).hex()}")
            path.chmod(0o600)
            self.tokens[role] = path.read_text()
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = self.thread = None
        self.start()
        self.owner = httpx.Client(base_url=self.url, trust_env=False, timeout=30,
                                  headers={"Authorization": f"Bearer {self.tokens['owner']}"})

    def start(self):
        app = create_app(self.state / "hub.sqlite", self.tokens["owner"], self.tokens["worker"])
        config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning", lifespan="on")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 15
        while not self.server.started:
            if not self.thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("hub did not start")
            time.sleep(0.02)

    def stop(self):
        self.server.should_exit = True
        self.thread.join(15)

    def restart(self):
        self.stop()
        self.start()

    def close(self):
        self.owner.close()
        self.stop()

    # Owner API.

    def submit(self, body, key, expect=200):
        response = self.owner.post("/v1/tasks", json=body, headers={"Idempotency-Key": key})
        assert response.status_code == expect, response.text
        return response.json()

    def plan(self, task_id):
        response = self.owner.get(f"/v1/tasks/{task_id}/plan")
        assert response.status_code == 200, response.text
        return response.json()

    def decide(self, task_id, digest, decision="approve"):
        return self.owner.post(f"/v1/tasks/{task_id}/decisions", json={"digest": digest, "decision": decision})

    def approve(self, current):
        response = self.decide(current["task_id"], current["digest"])
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "queued", response.text
        return response.json()

    def artifacts(self, task_id):
        return self.owner.get(f"/v1/tasks/{task_id}/artifacts").json()

    def artifact(self, task_id, digest):
        response = self.owner.get(f"/v1/tasks/{task_id}/artifacts/{digest}")
        assert response.status_code == 200, response.text
        return response.json()

    def forget(self, project, handoff):
        response = self.owner.delete(f"/v1/memory/{project}/{handoff}")
        assert response.status_code == 200, response.text

    def raw_state(self):
        """Every byte the hub persisted: both SQLite databases and any journal files (not the token files)."""
        if dbs.url():
            out = b""
            for path in dbmove.paths(self.state).values():
                with closing(dbs.connect(path)) as db:
                    for table in dbmove._tables(db):
                        out += repr([tuple(row) for row in db.execute(f"SELECT * FROM {table}")]).encode()
            return out
        files = sorted(p for p in self.state.iterdir() if p.is_file() and ".sqlite" in p.name)
        assert files, "the hub has no database files"
        return b"".join(path.read_bytes() for path in files)


def mock(adapter, **extra):
    return {"adapter": adapter, "kind": "mock", "account_alias": "personal", **extra}


class Worker:
    """One relay-worker configuration. Each command is a fresh process, as an owner would run it."""

    def __init__(self, binary, hub, root, *, worker_id="desktop-a", projects, adapters, keep_jobs=False,
                 tools=("git", "python"), env=None, wrap=()):
        self.binary, self.hub, self.worker_id = binary, hub, worker_id
        self.state_dir = root / f"state-{worker_id}"
        self.config_path = root / f"{worker_id}.json"
        self.env, self.wrap = env, list(wrap)
        # Each worker holds a credential bound to its own id, never the hub's master worker secret.
        self.token_path = root / f"{worker_id}.token"
        self.token_path.write_text(worker_token_for(hub.tokens["worker"], worker_id))
        self.token_path.chmod(0o600)
        self.config = {
            "worker_id": worker_id, "hub_url": hub.url, "token_file": str(self.token_path),
            "state_dir": str(self.state_dir), "slots": 1, "tools": list(tools),
            "projects": {name: {"checkout": str(path)} for name, path in projects.items()},
            "adapters": adapters, "keep_jobs": keep_jobs,
        }
        self.write()

    def write(self):
        self.config_path.write_text(json.dumps(self.config, indent=1))

    def configure(self, **changes):
        self.config.update(changes)
        self.write()

    def popen(self, command):
        env = dict(os.environ if self.env is None else self.env)
        return subprocess.Popen([*self.wrap, str(self.binary), command, "--config", str(self.config_path)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)

    def run(self, command, timeout=240):
        process = self.popen(command)
        out, err = process.communicate(timeout=timeout)
        self.last_stderr = err
        assert process.returncode == 0, f"{command} exited {process.returncode}: {err}"
        return json.loads(out)

    def heartbeat(self):
        return self.run("heartbeat")

    def probe(self):
        return self.run("probe")

    def run_once(self, timeout=240):
        return self.run("run-once", timeout)

    def job_dir(self, attempt_id):
        return self.state_dir / "jobs" / attempt_id


def build_worker(base):
    """Build relay-worker once and check that this host can run its sandbox. Returns (binary, skip reason)."""
    binary = os.environ.get("RELAY_WORKER_BIN")
    if binary:
        binary = Path(binary)
    else:
        cargo = shutil.which("cargo") or str(Path.home() / ".cargo" / "bin" / "cargo")
        if not Path(cargo).exists():
            if os.environ.get("RELAY_REQUIRE_SANDBOX"):
                raise RuntimeError("cargo is not installed")
            return None, "cargo is not installed"
        manifest = ROOT / "worker" / "Cargo.toml"
        build = subprocess.run([cargo, "build", "--quiet", "--manifest-path", str(manifest)],
                               capture_output=True, text=True)
        if build.returncode:
            raise RuntimeError("cargo build failed:\n" + build.stderr[-4000:])
        target = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "worker" / "target"))
        binary = target / "debug" / "relay-worker"
    probe = mkdir(base / "probe")
    (probe / "token").write_text("probe-token")
    config = probe / "worker.json"
    config.write_text(json.dumps({
        "worker_id": "probe", "hub_url": "http://127.0.0.1:9", "token_file": str(probe / "token"),
        "state_dir": str(probe / "state"), "adapters": [mock("claude-code")]}))
    out = subprocess.run([str(binary), "probe", "--config", str(config)], capture_output=True, text=True, timeout=60)
    if out.returncode:
        raise RuntimeError(f"relay-worker probe failed: {out.stderr}")
    if json.loads(out.stdout)["sandbox"] != "os_native":
        reason = f"the sandbox is unavailable on this host (user namespaces?): {out.stderr.strip()}"
        if os.environ.get("RELAY_REQUIRE_SANDBOX"):
            raise RuntimeError(reason)
        return None, reason
    return binary, None


def processes_with(marker):
    """Host processes with an argument that starts with `marker`."""
    found = []
    if sys.platform == "darwin":
        out = subprocess.run(["/bin/ps", "-A", "-o", "pid=,args="], capture_output=True, text=True).stdout
        for line in out.splitlines():
            pid, _, args = line.strip().partition(" ")
            if pid.isdigit() and int(pid) != os.getpid() and any(a.startswith(marker) for a in args.split()):
                found.append((int(pid), args))
        return found
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            args = (entry / "cmdline").read_bytes().decode(errors="replace").split("\0")
        except OSError:
            continue
        if any(arg.startswith(marker) for arg in args):
            found.append((int(entry.name), " ".join(args)))
    return found


class Recorder:
    """A host TCP server that records every connection (and the first bytes sent)."""

    def __init__(self, handler=None):
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.address = f"127.0.0.1:{self.port}"
        self.connections = []
        self.handler = handler
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _one(self, conn):
        with conn:
            conn.settimeout(10)
            data = b""
            try:
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                head, _, body = data.partition(b"\r\n\r\n")
                length = 0
                for line in head.split(b"\r\n")[1:]:
                    key, _, value = line.partition(b":")
                    if key.strip().lower() == b"content-length":
                        length = int(value.strip())
                while len(body) < length:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    body += chunk
            except OSError:
                pass
            self.connections.append({"head": head.decode(errors="replace"), "body": body})
            if self.handler:
                try:
                    conn.sendall(self.handler(head.decode(errors="replace"), body))
                except OSError:
                    pass

    def close(self):
        self.sock.close()


class UnixRecorder:
    """A host Unix socket (path or abstract) that records connections."""

    def __init__(self, address):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(address)
        if isinstance(address, str) and not address.startswith("\0"):
            os.chmod(address, 0o777)
        self.sock.listen()
        self.connections = 0
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            conn.close()

    def close(self):
        self.sock.close()


def wait_for(predicate, timeout=10, interval=0.1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


