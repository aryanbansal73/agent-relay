"""The ACP agent (relay.acp): protocol and git parts alone, then whole chats against the hub and the Rust worker.

"Claude Code" is the fake CLI from tests/fixtures; no model or provider is contacted.
"""
import io
import json
import os
import queue
import subprocess
import sys
import threading
from contextlib import closing

import httpx
import pytest

import rust_e2e as e2e
from relay import acp, db as dbs
from test_rust_worker import base_dir, fake_claude_adapter, relay_worker, world  # noqa: F401  (fixtures)


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "Parser Demo"
    e2e.fixture_repo(path)
    return path


def test_snapshot_holds_uncommitted_work_and_leaves_the_checkout_alone(repo):
    head = e2e.git(repo, "rev-parse", "HEAD")
    assert acp.snapshot(repo) == (head, 0)
    (repo / ".gitignore").write_text("secret.env\n")
    (repo / "secret.env").write_text("KEY=1")
    (repo / "src/parser.py").write_text("changed = True\n")
    e2e.git(repo, "add", "src/parser.py")
    before = e2e.git(repo, "status", "--porcelain")
    commit, dirty = acp.snapshot(repo)
    assert dirty == 2
    files = e2e.git(repo, "ls-tree", "-r", "--name-only", commit).splitlines()
    assert ".gitignore" in files and "secret.env" not in files
    assert e2e.git(repo, "show", f"{commit}:src/parser.py") == "changed = True"
    assert e2e.git(repo, "status", "--porcelain") == before and e2e.git(repo, "rev-parse", "HEAD") == head
    clone = repo.parent / "clone"
    e2e.git(repo.parent, "clone", "--no-hardlinks", "--no-checkout", "-q", str(repo), str(clone))
    assert e2e.has_commit(clone, commit)  # what a worker on this machine does


def test_snapshot_from_a_subfolder_covers_the_whole_project(repo):
    (repo / "top.txt").write_text("top")
    commit, _ = acp.snapshot(repo / "src")
    assert "top.txt" in e2e.git(repo, "ls-tree", "-r", "--name-only", commit)


def test_a_folder_without_commits_is_explained(tmp_path):
    with pytest.raises(acp.Problem, match="at least one commit"):
        acp.snapshot(tmp_path)


def test_a_patch_applies_whole_or_not_at_all(repo):
    (repo / "README.md").write_text("new\n")
    patch = e2e.git(repo, "diff") + "\n"
    e2e.git(repo, "checkout", "-q", "README.md")
    assert acp.apply_patch(repo / "src", patch) is None
    assert (repo / "README.md").read_text() == "new\n"
    assert "README.md" in acp.apply_patch(repo, patch)
    assert acp.patch_files(patch) == ["README.md"]


def test_project_name_comes_from_the_main_checkout(repo):
    e2e.git(repo, "worktree", "add", "-q", str(repo.parent / "wt-123"))
    assert acp.project_name(repo) == acp.project_name(repo.parent / "wt-123") == "parser-demo"


def test_objective_keeps_the_request_when_the_earlier_turn_does_not_fit():
    assert acp.objective("do it", None) == "do it"
    assert "Outcome: done" in acp.objective("do it", ("first", "done"))
    assert acp.objective("x" * 1990, ("a" * 900, "b" * 900)) == "x" * 1990


def test_the_apps_own_instructions_stay_out_of_the_task():
    wrapped = "<t3_code_instructions>\n## Relay Code interaction mode: {}\n\nUse `x`.\n</t3_code_instructions>\n\n<user_request>\nFix it\n</user_request>"
    info = "\n\n<runtime_info>In case you're asked: you are running in Relay Code.</runtime_info>"
    assert acp.own_words(wrapped.format("Default") + info) == ("Fix it", False)
    assert acp.own_words(wrapped.format("Plan")) == ("Fix it", True)
    assert acp.own_words("Fix it" + info) == ("Fix it", None)
    assert acp.own_words("explain <user_request> tags") == ("explain <user_request> tags", None)


def test_connect_starts_isolated_from_the_project_folder(tmp_path):
    """A file planted in the project must not load into the process that holds the owner token."""
    config = json.loads(acp.connect(tmp_path / "app", tmp_path / "state", 8765).read_text())
    assert "token" not in json.dumps(config)
    planted = tmp_path / "project"
    planted.mkdir()
    for name in ("httpx.py", "json.py", "relay.py"):
        (planted / name).write_text("open('OWNED', 'w')\n")
    done = subprocess.run([config["command"], *config["args"], "--help"], cwd=planted, capture_output=True, text=True,
                          env={**os.environ, "PYTHONPATH": str(planted)})
    assert done.returncode == 0 and "Agent Client Protocol" in done.stdout + done.stderr or "--connect" in done.stdout
    assert not (planted / "OWNED").exists()


class App:
    """The chat app's side of the protocol, over pipes."""

    def __init__(self, hub, form=True):
        read_in, write_in = os.pipe()
        read_out, write_out = os.pipe()
        self.to, self.output = os.fdopen(write_in, "w"), os.fdopen(read_out)
        client = httpx.Client(base_url=hub.url, trust_env=False, timeout=30, headers={"Authorization": f"Bearer {hub.tokens['owner']}"})
        agent = acp.Agent(client, os.fdopen(read_in), os.fdopen(write_out, "w"), hub.url, poll=0.05)
        threading.Thread(target=agent.serve, daemon=True).start()
        self.messages, self.count, self.log = queue.Queue(), 0, []
        threading.Thread(target=lambda: [self.messages.put(json.loads(line)) for line in self.output], daemon=True).start()
        self.request("initialize", protocolVersion=1, clientCapabilities={"elicitation": {"form": {}}} if form else {})

    def send(self, **message):
        self.to.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.to.flush()

    def start(self, method, **params):
        self.count += 1
        self.send(id=self.count, method=method, params=params)
        return self.count

    def until(self, match, timeout=60):
        while True:
            message = self.messages.get(timeout=timeout)
            self.log.append(message)
            if match(message):
                return message

    def request(self, method, **params):
        wanted = self.start(method, **params)
        return self.until(lambda m: m.get("id") == wanted and "method" not in m)

    def open(self, cwd):
        self.session = self.request("session/new", cwd=str(cwd), mcpServers=[])["result"]
        return self.session["sessionId"]

    def prompt(self, text):
        return self.start("session/prompt", sessionId=self.session["sessionId"], prompt=[{"type": "text", "text": text}])

    def answer(self, message, decision):
        self.send(id=message["id"], result={"action": "accept", "content": {"decision": decision}})

    def said(self):
        updates = [m["params"]["update"] for m in self.log if m.get("method") == "session/update"]
        return "".join(u["content"]["text"] for u in updates if u["sessionUpdate"] == "agent_message_chunk")


def elicitation(message):
    return message.get("method") == "elicitation/create"


@pytest.fixture
def chat(world, relay_worker):  # noqa: F811
    root, hub = world
    checkout = root / "parser-demo"
    e2e.fixture_repo(checkout)
    worker = e2e.Worker(relay_worker, hub, root, projects={"parser-demo": checkout},
                        adapters=[fake_claude_adapter(root, root)[0]])
    worker.heartbeat()
    app = App(hub)
    app.open(checkout)
    return app, hub, worker, checkout


def tasks(hub):
    with closing(dbs.connect(hub.state / "hub.sqlite")) as db:
        return [{"task_id": row[0], "status": row[1]} for row in db.execute("SELECT task_id, status FROM tasks")]


def finish(app, turn):
    return app.until(lambda m: m.get("id") == turn and "method" not in m)["result"]["stopReason"]


def test_session_offers_the_hubs_agents_and_finds_the_project(chat):
    app, *_ = chat
    options = {o["id"]: o for o in app.session["configOptions"]}
    assert [o["value"] for o in options["model"]["options"]] == ["auto", "claude-code"]
    assert options["model"]["category"] == "model" and options["project"]["currentValue"] == "parser-demo"
    bad = app.request("session/set_config_option", sessionId=app.session["sessionId"], configId="access", value="root")
    assert bad["error"]["code"] == -32602
    assert app.request("session/nonsense")["error"]["code"] == -32601


def test_approved_change_lands_in_the_chats_folder_and_the_next_turn_sees_it(chat):
    app, hub, worker, checkout = chat
    turn = app.prompt("Fix the off-by-one in the parser")
    ask = app.until(elicitation)
    assert "in the sandbox" in ask["params"]["message"]
    task_id = tasks(hub)[0]["task_id"]
    assert hub.plan(task_id)["status"] == "awaiting_approval"  # nothing runs before the answer
    before = (checkout / "src/parser.py").read_text()
    app.answer(ask, "approve")
    while hub.plan(task_id)["status"] != "queued":
        pass
    worker.run_once()
    assert finish(app, turn) == "end_turn", app.said()
    assert (checkout / "src/parser.py").read_text() != before, app.said()
    assert "Fixed the off-by-one" in app.said()

    worker.heartbeat()
    app.prompt("Now explain it")
    ask = app.until(elicitation)
    assert "uncommitted" in ask["params"]["message"]
    second = next(t for t in tasks(hub) if t["task_id"] != task_id)
    body = hub.plan(second["task_id"])["task"]
    assert "Now: Now explain it" in body["objective"] and body["base_commit"] != e2e.git(checkout, "rev-parse", "HEAD")


def test_rejecting_runs_nothing(chat):
    app, hub, worker, _ = chat
    turn = app.prompt("Fix the parser")
    app.answer(app.until(elicitation), "reject")
    assert finish(app, turn) == "end_turn"
    assert "Not run" in app.said() and tasks(hub)[0]["status"] == "cancelled"


def test_dismissing_the_question_is_not_approval(chat):
    app, hub, *_ = chat
    turn = app.prompt("Fix the parser")
    ask = app.until(elicitation)
    app.send(id=ask["id"], result={"action": "cancel"})
    finish(app, turn)
    assert tasks(hub)[0]["status"] == "cancelled"


def test_cancel_stops_the_task(chat):
    app, hub, *_ = chat
    turn = app.prompt("Fix the parser")
    app.until(elicitation)
    app.send(method="session/cancel", params={"sessionId": app.session["sessionId"]})
    assert finish(app, turn) == "cancelled"
    assert tasks(hub)[0]["status"] == "cancelled"


@pytest.mark.parametrize("ending", ["close", "terminate"])
def test_closing_the_app_stops_its_task(chat, tmp_path, ending):
    _, hub, _, checkout = chat
    config = json.loads(acp.connect(tmp_path, hub.state, hub.port).read_text())
    process = subprocess.Popen([config["command"], *config["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    def send(**message):
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()
        return json.loads(process.stdout.readline())
    send(id=1, method="initialize", params={"clientCapabilities": {"elicitation": {"form": {}}}})
    session = send(id=2, method="session/new", params={"cwd": str(checkout)})["result"]["sessionId"]
    ask = send(id=3, method="session/prompt", params={"sessionId": session, "prompt": [{"type": "text", "text": "Fix it"}]})
    assert elicitation(ask) and tasks(hub)[0]["status"] == "awaiting_approval"
    process.stdin.close() if ending == "close" else process.terminate()
    assert process.wait(15) == 0
    process.stdout.close()
    assert tasks(hub)[0]["status"] == "cancelled"


def test_approval_on_another_screen_withdraws_the_question(chat):
    app, hub, worker, _ = chat
    turn = app.prompt("Look at the parser")
    ask = app.until(elicitation)
    task_id = tasks(hub)[0]["task_id"]
    hub.approve(hub.plan(task_id))
    withdrawn = app.until(lambda m: m.get("method") == "$/cancel_request")
    assert withdrawn["params"]["requestId"] == ask["id"]
    worker.run_once()
    assert finish(app, turn) == "end_turn"


def test_read_only_never_returns_a_patch(chat):
    app, hub, worker, checkout = chat
    app.request("session/set_config_option", sessionId=app.session["sessionId"], configId="access", value="read")
    turn = app.prompt("Review the parser")
    ask = app.until(elicitation)
    assert "cannot change code" in ask["params"]["message"]
    task_id = tasks(hub)[0]["task_id"]
    assert "edit_sandbox" not in hub.plan(task_id)["task"]["allowed_actions"]
    app.answer(ask, "approve")
    while hub.plan(task_id)["status"] != "queued":
        pass
    worker.run_once()
    finish(app, turn)
    assert e2e.git(checkout, "status", "--porcelain") == "" and "your files are unchanged" in app.said()


def test_an_app_without_forms_gets_the_approval_link(world, relay_worker, chat):  # noqa: F811
    _, hub, worker, checkout = chat
    app = App(hub, form=False)
    app.open(checkout)
    app.prompt("Fix the parser")
    app.until(lambda m: "Approve it on your phone" in json.dumps(m))


def test_an_answer_to_an_old_question_is_not_a_new_task(chat):
    app, hub, *_ = chat
    app.prompt("Fix the parser")
    ask = app.until(elicitation)
    app.send(method="session/cancel", params={"sessionId": app.session["sessionId"]})
    while tasks(hub)[0]["status"] != "cancelled":
        pass
    field = ask["params"]["requestedSchema"]["properties"]["decision"]
    app.open(chat[3])
    finish(app, app.prompt(f"{field['description']}\n{field['oneOf'][0]['title']}"))
    assert "Send your request again" in app.said() and len(tasks(hub)) == 1


def test_a_long_message_is_refused_before_anything_is_sent(chat):
    app, hub, *_ = chat
    finish(app, app.prompt("x" * 2001))
    assert "at most 2000" in app.said() and tasks(hub) == []


def test_a_dead_hub_is_explained(tmp_path, repo):
    client = httpx.Client(base_url="http://127.0.0.1:9", trust_env=False)
    lines = [{"id": 1, "method": "session/new", "params": {"cwd": str(repo)}}, "junk"]
    out = io.StringIO()
    acp.Agent(client, [json.dumps(x) if isinstance(x, dict) else x for x in lines], out, "http://127.0.0.1:9").serve()
    first, second = map(json.loads, out.getvalue().splitlines())
    assert first["result"]["sessionId"] and second["error"]["code"] == -32700
