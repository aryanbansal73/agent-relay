"""Agent Relay as an ACP agent, so a chat app can send its messages through the hub.

`python -m relay acp` speaks the Agent Client Protocol (version 1) on standard input and output.
Each message becomes one Relay task on the chat's project: the hub picks the machine and account, the
person approves that exact plan in the chat, on the dashboard or on a phone, and the run happens in the
worker's sandbox. A returned patch is applied to the chat's own working copy.

The plan is asked as an elicitation, never as an ACP permission request: chat apps answer permission
requests by themselves in their "full access" modes, and this approval must come from a person.
"""
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from uuid import uuid4

import httpx

MAX_OBJECTIVE = 2000  # schemas/task.schema.json
MAX_EARLIER = 700
POLL_SECONDS = 1.0
CLOSE_SECONDS = 5
AGENT_NAMES = {"claude-code": "Claude Code", "codex": "Codex"}
ACCESS = {
    "edit": ("Edit and test", ["read_inputs", "edit_sandbox", "run_scoped_tests", "return_patch"],
             "Read the project, edit a copy of it, run its tests and return a patch"),
    "read": ("Read only", ["read_inputs", "review_patch"], "Read the project and answer. It cannot change code"),
}
ENDED = {"review", "accepted", "complete", "failed", "cancelled", "uncertain"}
LAUNCHER = Path(__file__).resolve().parent / "acp_launcher.py"


class AcpError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Problem(Exception):
    """Something the person can fix. Its text goes into the chat."""


# The chat's working copy

def git(cwd, *args, stdin=None, env=None):
    # The project may be untrusted: no hooks and no file-system monitor from its own configuration.
    return subprocess.run(["git", "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false", *args], cwd=cwd,
                          input=stdin, capture_output=True, env=dict(os.environ, **(env or {})))


def snapshot(cwd):
    """(commit, uncommitted file count): the folder as it is now, as a commit no branch points to.

    A worker on this computer copies every object of the checkout, so it can start from this commit and see
    changes that are not committed yet. The index, branches and files stay as they were.
    """
    head = git(cwd, "rev-parse", "--verify", "HEAD^{commit}")
    if head.returncode:
        raise Problem("This folder is not a Git project with at least one commit. Agent Relay needs one to work from.")
    commit = head.stdout.decode().strip()
    changed = [entry for entry in git(cwd, "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames").stdout.split(b"\0") if entry]
    if not changed:
        return commit, 0
    top = git(cwd, "rev-parse", "--show-toplevel").stdout.decode().rstrip("\n")
    with tempfile.TemporaryDirectory(prefix="relay-acp-") as folder:
        env = {"GIT_INDEX_FILE": str(Path(folder) / "index"), "GIT_AUTHOR_NAME": "Agent Relay",
               "GIT_AUTHOR_EMAIL": "relay@localhost", "GIT_COMMITTER_NAME": "Agent Relay",
               "GIT_COMMITTER_EMAIL": "relay@localhost"}
        for args in (("read-tree", commit), ("add", "--all")):
            done = git(top, *args, env=env)
            if done.returncode:
                raise Problem(f"Could not read the uncommitted changes: {done.stderr.decode(errors='replace').strip()[:300]}")
        tree = git(top, "write-tree", env=env).stdout.decode().strip()
        made = git(top, "commit-tree", tree, "-p", commit, "-m", "Agent Relay: working copy", env=env)
        if made.returncode:
            raise Problem(f"Could not save the working copy: {made.stderr.decode(errors='replace').strip()[:300]}")
        return made.stdout.decode().strip(), len(changed)


def apply_patch(cwd, patch):
    """Apply the whole patch to the working copy, or nothing. Returns git's complaint or None."""
    top = git(cwd, "rev-parse", "--show-toplevel").stdout.decode().rstrip("\n")
    done = git(top, "apply", "--binary", "--whitespace=nowarn", "-", stdin=patch.encode())
    return done.stderr.decode(errors="replace").strip()[:500] if done.returncode else None


def patch_files(patch):
    return list(dict.fromkeys(re.findall(r"^diff --git a/.+? b/(.+)$", patch, re.M)))


def project_name(cwd):
    """The folder name a project would have on the hub. Worktrees count as their main checkout."""
    common = git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    path = Path(common.stdout.decode().rstrip("\n")) if common.returncode == 0 else Path(cwd)
    path = path.parent if path.name == ".git" else path
    return re.sub(r"[^a-z0-9._-]+", "-", path.name.lower()).strip("-.")


class Session:
    def __init__(self, session_id, cwd):
        self.id, self.cwd = session_id, cwd
        self.agent, self.access, self.approval = "auto", "edit", "ask"
        self.project = None
        self.plan = False  # the app's plan mode: read only, whatever the access option says
        self.earlier = None  # (request, outcome) of the last turn
        self.cancelled = threading.Event()
        self.busy = False


class Agent:
    """One ACP connection. Reading happens on the caller's thread; every prompt gets its own."""

    def __init__(self, hub: httpx.Client, reader, writer, dashboard_url, poll=POLL_SECONDS):
        self.hub, self.reader, self.writer, self.url, self.poll = hub, reader, writer, dashboard_url, poll
        self.sessions, self.waiting = {}, {}
        self.lock, self.next_id, self.can_ask = threading.Lock(), 0, False
        self.turns = []

    # JSON-RPC

    def send(self, message):
        with self.lock:
            try:
                self.writer.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n")
                self.writer.flush()
            except (OSError, ValueError):  # the app is gone; reading ends too, and serve() cleans up
                pass

    def ask(self, method, params):
        """Send a request to the app. Returns (id, a dict that fills when the answer arrives)."""
        with self.lock:
            self.next_id += 1
            request_id = f"relay-{self.next_id}"
        answer = self.waiting[request_id] = {}
        self.send({"id": request_id, "method": method, "params": params})
        return request_id, answer

    def serve(self):
        """Answer until the app closes the connection, then stop what is still running for it."""
        try:
            self.read()
        finally:
            for session in self.sessions.values():
                session.cancelled.set()
            deadline = time.monotonic() + CLOSE_SECONDS
            for turn in self.turns:
                turn.join(max(0, deadline - time.monotonic()))

    def read(self):
        for line in self.reader:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except ValueError:
                self.send({"id": None, "error": {"code": -32700, "message": "Invalid JSON"}})
                continue
            if "method" not in message:
                answer = self.waiting.pop(message.get("id"), None)
                if answer is not None:
                    answer.update(result=message.get("result"), error=message.get("error"), done=True)
            elif message["method"] == "session/prompt":
                self.turns = [turn for turn in self.turns if turn.is_alive()]
                self.turns.append(threading.Thread(target=self.reply, args=(message,), daemon=True))
                self.turns[-1].start()
            else:
                self.reply(message)

    def reply(self, message):
        request_id, params = message.get("id"), message.get("params") or {}
        try:
            result = self.handle(message["method"], params)
            outcome = {"result": result}
        except AcpError as problem:
            outcome = {"error": {"code": problem.code, "message": str(problem)}}
        except Exception as problem:  # the connection must outlive one bad request
            print(f"relay acp: {type(problem).__name__}: {problem}", file=sys.stderr)
            outcome = {"error": {"code": -32603, "message": "Agent Relay could not finish this request"}}
        if request_id is not None:
            self.send({"id": request_id, **outcome})

    def handle(self, method, params):
        if method == "initialize":
            self.can_ask = (params.get("clientCapabilities") or {}).get("elicitation", {}).get("form") is not None
            return {"protocolVersion": 1, "authMethods": [], "agentInfo": {"name": "agent-relay", "title": "Agent Relay", "version": "1"},
                    "agentCapabilities": {"loadSession": True, "promptCapabilities": {"image": False, "audio": False, "embeddedContext": True}}}
        if method in ("session/new", "session/load"):
            cwd = params.get("cwd")
            if not isinstance(cwd, str) or not os.path.isabs(cwd) or not os.path.isdir(cwd):
                raise AcpError(-32602, "cwd must be an existing absolute folder")
            session_id = uuid4().hex if method == "session/new" else str(params.get("sessionId"))
            session = self.sessions[session_id] = Session(session_id, cwd)
            options = {"configOptions": self.options(session)}
            return {"sessionId": session_id, **options} if method == "session/new" else options
        if method == "session/cancel":
            if params.get("sessionId") in self.sessions:
                self.sessions[params["sessionId"]].cancelled.set()
            return None
        if method == "session/set_config_option":
            session = self.session(params)
            for option in self.options(session):
                if option["id"] == params.get("configId"):
                    if params.get("value") not in [choice["value"] for choice in option["options"]]:
                        raise AcpError(-32602, f"Unknown value for {option['id']}")
                    setattr(session, {"model": "agent"}.get(option["id"], option["id"]), params["value"])
                    return {"configOptions": self.options(session)}
            raise AcpError(-32602, "Unknown option")
        if method == "session/prompt":
            session = self.session(params)
            if session.busy:
                raise AcpError(-32600, "This chat already has a run in progress")
            session.busy = True
            session.cancelled.clear()
            try:
                return {"stopReason": self.turn(session, params.get("prompt") or [])}
            except Problem as problem:
                self.say(session, str(problem))
            except httpx.HTTPStatusError as problem:
                self.say(session, f"The hub refused this: {detail(problem.response)}")
            except httpx.HTTPError:
                self.say(session, f"Agent Relay's hub did not answer at {self.url}. Check that it is running, then send the message again.")
            finally:
                session.busy = False
            return {"stopReason": "end_turn"}
        raise AcpError(-32601, f"{method} is not supported")

    def session(self, params):
        session = self.sessions.get(params.get("sessionId"))
        if session is None:
            raise AcpError(-32602, "Unknown session")
        return session

    # The hub

    def call(self, method, path, **kwargs):
        response = self.hub.request(method, path, **kwargs)
        response.raise_for_status()
        return response.json()

    def fleet(self):
        try:
            workers = [w for w in self.call("GET", "/v1/fleet")["workers"] if w["live"] and not w.get("builtin")]
        except httpx.HTTPError:
            workers = []
        return (sorted({p for w in workers for p in w["projects"]}),
                sorted({a["adapter"] for w in workers for a in w["adapters"]}))

    def options(self, session):
        projects, adapters = self.fleet()
        if session.project is None:
            name = project_name(session.cwd)
            session.project = name if name in projects else None
        select = lambda key, name, value, choices, **extra: {  # noqa: E731
            "id": key, "name": name, "type": "select", "currentValue": value,
            "options": [dict(zip(("value", "name", "description"), choice)) for choice in choices], **extra}
        chosen = [session.project] if session.project and session.project not in projects else []
        return [
            select("model", "Agent", session.agent, [("auto", "Automatic", "The hub picks the agent, account and machine"),
                   *((a, AGENT_NAMES.get(a, a)) for a in dict.fromkeys([*adapters, *([session.agent] if session.agent != "auto" else [])]))],
                   category="model"),
            select("access", "Access", session.access, [(key, name, text) for key, (name, _, text) in ACCESS.items()]),
            select("project", "Relay project", session.project or "", [*([] if session.project else [("", "Choose a project")]),
                   *((p, p) for p in [*projects, *chosen])]),
            select("approval", "Approval", session.approval, [
                ("ask", "Ask every time", "You approve each plan before it runs"),
                ("rules", "Use my standing rules", "Plans that a rule on the hub covers start without asking")]),
        ]

    # One message

    def say(self, session, text):
        self.update(session, sessionUpdate="agent_message_chunk", content={"type": "text", "text": text})

    def update(self, session, **update):
        self.send({"method": "session/update", "params": {"sessionId": session.id, "update": update}})

    def turn(self, session, blocks):
        request, plan = own_words("\n\n".join(filter(None, map(block_text, blocks))).strip())
        session.plan = session.plan if plan is None else plan
        access = "read" if session.plan else session.access
        if not request:
            raise Problem("Write what the agent should do.")
        if ", in the sandbox\nProject: " in request and request.endswith(("\nApprove and run", "\nDon't run")):
            # After a restart, Relay Code sends the answer to an old question as a new message.
            raise Problem("That question was from before the app restarted, and its plan is cancelled. Send your request again.")
        if len(request) > MAX_OBJECTIVE:
            raise Problem(f"Agent Relay takes at most {MAX_OBJECTIVE} characters per message, and this one has {len(request)}. "
                          "Shorten it, or put the details in a file in the project and mention the file.")
        projects, adapters = self.fleet()
        if session.project not in projects:
            session.project = None
            self.options(session)
        if not session.project:
            raise Problem("Choose the Relay project for this folder in the chat's options. The hub currently serves: "
                          f"{', '.join(projects) or 'none, because no machine is online'}.")
        base, dirty = snapshot(session.cwd)
        task = {
            "schema_version": 1, "project": session.project, "objective": objective(request, session.earlier),
            "base_commit": base, "mode": "autonomous" if session.approval == "rules" else "assisted",
            "classification": "standard", "allowed_adapters": adapters if session.agent == "auto" else [session.agent],
            "allowed_actions": ACCESS[access][1], "required_tools": ["git"],
            "limits": {"max_attempts": 1, "wall_seconds": 1800, "max_cost_usd": 3},
        }
        task_id = self.call("POST", "/v1/tasks", json=task, headers={"Idempotency-Key": f"acp-{uuid4().hex}"})["task_id"]
        try:
            read = self.follow(session, task_id, dirty)
        except BaseException:
            self.stop(task_id)
            raise
        if read is None:
            return "cancelled"
        session.earlier = (request, self.finish(session, read))
        return "end_turn"

    def follow(self, session, task_id, dirty):
        """Ask for approval, then report progress until the run ends. None when the person cancelled."""
        asked, answer, request_id, waiting, told, seen, running = None, None, None, None, None, 0, False
        while True:
            read = self.call("GET", f"/v1/tasks/{task_id}/plan")
            status, plan = read["status"], read["plan"]
            if answer is not None and (status != "awaiting_approval" or read["digest"] != asked):
                # Decided elsewhere, or the plan changed under the question.
                self.waiting.pop(request_id, None)
                self.send({"method": "$/cancel_request", "params": {"requestId": request_id}})
                answer = None
            if session.cancelled.is_set():
                self.stop(task_id)
                return None
            if status in ENDED:
                return read
            if status == "awaiting_approval" and plan.get("worker_id"):
                if asked != read["digest"]:
                    asked = read["digest"]
                    if self.can_ask:
                        request_id, answer = self.ask("elicitation/create", question(session, read, dirty))
                    else:
                        self.say(session, f"{summary(read, dirty)}\n\nThis app cannot show the question here. "
                                          f"Approve it on your phone or at {self.url}/dashboard/#/task/{task_id}\n")
                elif answer and answer.get("done"):
                    chosen = ((answer.get("result") or {}).get("content") or {}).get("decision")
                    approved = (answer.get("result") or {}).get("action") == "accept" and chosen == "approve"
                    answer = None
                    try:
                        self.call("POST", f"/v1/tasks/{task_id}/decisions",
                                  json={"digest": asked, "decision": "approve" if approved else "reject"})
                    except httpx.HTTPStatusError as problem:
                        if problem.response.status_code != 409:  # 409: decided elsewhere, or a new plan
                            raise
                    continue
            elif status in ("awaiting_approval", "queued", "blocked"):
                reason = plan.get("reason") or read.get("waiting") or "Waiting for a machine."
                if status != "queued" and reason != waiting:
                    waiting = reason
                    self.say(session, f"Waiting: {reason}\n\n")
            if status == "running" and not running:
                running = True
                self.update(session, sessionUpdate="tool_call", toolCallId=task_id, kind="execute", status="in_progress",
                            title=f"{AGENT_NAMES.get(plan['adapter'], plan['adapter'])} on {plan['worker_id']}, in the sandbox")
            lines = [event["progress"] for event in read["events"] if event["type"] == "progress" and event.get("progress")]
            if len(lines) > seen and running:
                seen, told = len(lines), "\n".join(lines[-200:])
                self.update(session, sessionUpdate="tool_call_update", toolCallId=task_id, status="in_progress",
                            content=[{"type": "content", "content": {"type": "text", "text": told}}])
            session.cancelled.wait(self.poll)

    def stop(self, task_id):
        """End the task whatever state it is in. Best effort: the hub also ends it at its time limit."""
        try:
            read = self.call("GET", f"/v1/tasks/{task_id}/plan")
            if read["status"] not in ENDED:
                self.call("POST", f"/v1/tasks/{task_id}/stop", json={"digest": read["digest"]})
        except httpx.HTTPError as problem:
            print(f"relay acp: could not stop {task_id}: {type(problem).__name__}", file=sys.stderr)

    def finish(self, session, read):
        """Show the result and apply its patch. Returns one line for the next message's context."""
        task_id, status = read["task_id"], read["status"]
        started = any(event["type"] for event in read["events"])
        if started:
            self.update(session, sessionUpdate="tool_call_update", toolCallId=task_id,
                        status="completed" if status in ("review", "accepted", "complete") else "failed")
        if status == "cancelled":
            self.say(session, "Not run: the plan was rejected or the task was stopped." if not started else "The run was stopped.")
            return "It was stopped."
        if status not in ("review", "accepted", "complete"):
            failure = next((e["failure"] for e in reversed(read["events"]) if e["type"] == "failure"), {})
            text = failure.get("detail") or failure.get("category") or f"the task ended as {status}"
            self.say(session, f"The run failed: {text}")
            return f"It failed: {text}"
        found = {a["kind"]: a["digest"] for a in self.call("GET", f"/v1/tasks/{task_id}/artifacts")}
        body = {kind: self.call("GET", f"/v1/tasks/{task_id}/artifacts/{digest}")["content"] for kind, digest in found.items()}
        # A run that changed code sends its closing words with the result event, not as a report.
        closing = next((e.get("progress") for e in reversed(read["events"]) if e["type"] == "result"), None)
        report, patch = (body.get("report") or closing or "").strip(), body.get("patch")
        if report:
            self.say(session, report)
        if patch:
            files = patch_files(patch)
            problem = apply_patch(session.cwd, patch)
            if problem:
                self.say(session, "\n\nThe changes do not fit your folder any more, so nothing was applied. "
                                  f"The patch is on the dashboard: {self.url}/dashboard/#/task/{task_id}\n\n{problem}")
                return f"{report}\nIts patch was not applied."
            self.update(session, sessionUpdate="tool_call", toolCallId=f"{task_id}-patch", kind="edit", status="completed",
                        title=f"Changed {len(files)} file{'s' if len(files) != 1 else ''}",
                        locations=[{"path": str(Path(session.cwd) / name)} for name in files])
            return f"{report}\nIts changes are applied: {', '.join(files)}"
        if "edit_sandbox" not in read["task"]["allowed_actions"]:
            self.say(session, "\n\nThis run was read only, so your files are unchanged.")
        elif not report:
            self.say(session, "The agent finished without changes or a report.")
        return report or "No change."


def detail(response):
    try:
        return response.json()["detail"]
    except (ValueError, KeyError, TypeError):
        return f"HTTP {response.status_code}"


def own_words(text):
    """(what the person wrote, whether the app is in plan mode, or None when it does not say).

    Relay Code wraps the first message, and the first one after a change, in instructions about its own tools.
    Those tools do not exist in the sandbox, so only the request goes to the hub.
    """
    plan = None
    wrapped = re.match(r"<(\w+_instructions)>(.*?)</\1>\s*<user_request>\n?(.*?)\n?</user_request>(?=\s*$|\s*<runtime_info>)(.*)", text, re.S)
    if wrapped:
        plan = "interaction mode: Plan" in wrapped[2]
        text = wrapped[3] + wrapped[4]
    return re.sub(r"\s*<runtime_info>In case you're asked: .*\Z", "", text, flags=re.S).strip(), plan


def block_text(block):
    """Text of a prompt block. Links stay links: the agent reads the files in its own copy."""
    kind = block.get("type")
    if kind == "text":
        return block.get("text", "")
    if kind == "resource_link":
        return f"See {block.get('name') or block.get('uri')}"
    if kind == "resource":
        resource = block.get("resource") or {}
        return f"{resource.get('uri', '')}:\n{resource['text']}" if "text" in resource else None
    raise Problem("Agent Relay cannot take images or audio yet. Send text only.")


def objective(request, earlier):
    """The request, with the last turn in front as far as it fits: each run starts with no memory."""
    if earlier is None:
        return request
    asked, outcome = (part if len(part) <= MAX_EARLIER else part[: MAX_EARLIER - 1] + "…" for part in earlier)
    text = f"Earlier in this chat you were asked: {asked}\nOutcome: {outcome}\n\nNow: {request}"
    return text if len(text) <= MAX_OBJECTIVE else request


def summary(read, dirty):
    plan, task = read["plan"], read["task"]
    routing = plan.get("routing") or {}
    model = f" ({routing['model']})" if routing.get("model") else ""
    lines = [f"{AGENT_NAMES.get(plan['adapter'], plan['adapter'])}{model} on {plan['worker_id']}, in the sandbox",
             f"Project: {task['project']}", f"Access: {ACCESS['edit' if 'edit_sandbox' in task['allowed_actions'] else 'read'][2]}",
             f"Limits: {task['limits']['wall_seconds'] // 60} minutes, ${task['limits']['max_cost_usd']} at API prices"]
    if dirty:
        lines.append(f"Includes {dirty} uncommitted file{'s' if dirty != 1 else ''} from this folder")
    if task["objective"].startswith("Earlier in this chat"):
        lines.append("Includes a short note about the previous message")
    return "\n".join(lines)


def question(session, read, dirty):
    return {
        "sessionId": session.id, "mode": "form", "message": f"Run this?\n{summary(read, dirty)}",
        "requestedSchema": {"type": "object", "required": ["decision"], "properties": {"decision": {
            "type": "string", "title": "Run this plan?", "description": summary(read, dirty),
            "oneOf": [{"const": "approve", "title": "Approve and run"}, {"const": "reject", "title": "Don't run"}]}}},
    }


def connect(folder, state, port):
    """Tell a chat app in `folder` how to start this agent. Holds a command, never the hub's token."""
    folder = Path(folder).expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "agent-relay.json"
    # Isolated mode: a project folder must not be able to replace a module this process imports.
    path.write_text(json.dumps({"command": sys.executable, "args": [
        "-I", str(LAUNCHER), "--state", str(Path(state).resolve()), "--port", str(port), "acp"]}, indent=2) + "\n")
    return path


def run(client, port):
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # so that serve() stops its tasks first
    Agent(client, sys.stdin, sys.stdout, f"http://127.0.0.1:{port}").serve()
