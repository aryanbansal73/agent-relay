// Agent Relay admin console. Vanilla JS, no build step, no third-party code (ADR 0004).
// Every piece of hub data is rendered with textContent through el(); nothing is parsed as HTML.
"use strict";

let csrf = null;
let session = null;
const view = document.getElementById("view");
const overlay = document.getElementById("overlay");
const banner = document.getElementById("banner");
const cache = { fleet: null, profiles: null, waiting: 0, tasks: [], team: null, projects: [], unread: 0 };
{ const theme = localStorage.getItem("relay.theme"); if (theme) document.documentElement.dataset.theme = theme; }

// ---------------------------------------------------------------- helpers

function el(tag, attrs, ...kids) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (k === "value") node.value = v;
    else if (k === "checked" || k === "disabled" || k === "selected") node[k] = Boolean(v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    node.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return node;
}
const text = (v) => (v === null || v === undefined ? "" : typeof v === "object" ? JSON.stringify(v) : String(v));
let bannerTimer = null;
function say(msg, cls) {
  banner.textContent = msg || "";
  banner.className = "banner" + (cls ? ` ${cls}` : "");
  clearTimeout(bannerTimer);
  if (msg) bannerTimer = setTimeout(() => say(""), cls === "bad" ? 9000 : 3500);
}

async function api(method, path, body, headers) {
  const h = Object.assign({}, headers || {});
  if (body !== undefined) h["Content-Type"] = "application/json";
  if (method !== "GET") h["X-CSRF-Token"] = csrf || "";
  const res = await fetch(path, { method, headers: h, credentials: "same-origin",
    body: body === undefined ? undefined : JSON.stringify(body) });
  let data = null;
  try { data = await res.json(); } catch (e) { /* not JSON */ }
  if (!res.ok) {
    let detail = data && data.detail !== undefined ? data.detail : res.statusText;
    if (Array.isArray(detail)) detail = detail.map((d) => `${(d.loc || []).slice(1).join(".")}: ${d.msg}`).join("; ");
    const err = new Error(res.status === 404 ? `Not available on this hub: ${path}` : text(detail));
    err.status = res.status;
    throw err;
  }
  return data;
}

// Run an action, report the outcome, then refresh the current view.
function act(label, fn, after) {
  return async (event) => {
    if (event) event.stopPropagation();
    const button = event && event.currentTarget;
    if (button) button.disabled = true;
    try {
      const result = await fn();
      say(`${label}: done`);
      if (after) after(result); else render();
    } catch (e) {
      if (e.message !== "cancelled") say(`${label}: ${e.message}`, "bad");
      if (button) button.disabled = false;
    }
  };
}
const button = (label, fn, cls, after) => el("button", { type: "button", class: cls, onclick: act(label, fn, after) }, label);

function epochOf(v) {
  if (v === null || v === undefined || v === "") return null;
  if (typeof v === "number") return v * 1000;
  const t = Date.parse(v);
  return Number.isNaN(t) ? null : t;
}
function ago(v) {
  const t = epochOf(v);
  if (t === null) return "never";
  const s = Math.round((Date.now() - t) / 1000);
  const fut = s < 0, a = Math.abs(s);
  const span = a < 45 ? "just now" : a < 3600 ? `${Math.round(a / 60)}m` : a < 86400 ? `${Math.round(a / 3600)}h` : `${Math.round(a / 86400)}d`;
  if (span === "just now") return span;
  return fut ? `in ${span}` : `${span} ago`;
}
const stamp = (v) => { const t = epochOf(v); return t === null ? "" : new Date(t).toLocaleString(); };
const usd = (v) => (typeof v === "number" ? `$${v.toFixed(v > 0 && v < 1 ? 3 : 2)}` : "—");
const short = (id) => text(id).slice(0, 8);

function card(title, sub, actions, ...body) {
  return el("section", { class: "card" },
    title ? el("div", { class: "card-head" }, el("div", {}, el("h2", {}, title), sub ? el("p", {}, sub) : null),
      actions ? el("div", { class: "actions" }, actions) : null) : null,
    ...body);
}
function table(head, rows, onRow, emptyTitle, emptyText) {
  if (!rows.length) return el("div", { class: "empty" }, el("strong", {}, emptyTitle || "Nothing here yet"), emptyText || "");
  return el("div", { class: "table-wrap" }, el("table", {},
    el("thead", {}, el("tr", {}, head.map((h) => el("th", { class: h.startsWith(" ") ? "right" : null }, h.trim())))),
    el("tbody", {}, rows.map((r, i) => el("tr", { class: onRow ? "row" : null, onclick: onRow ? () => onRow(i) : null },
      r.map((c) => el("td", {}, c)))))));
}
function pageHead(title, sub, ...actions) {
  return el("div", { class: "page-head" }, el("div", {}, el("h1", {}, title), sub ? el("p", {}, sub) : null),
    actions.length ? el("div", { class: "actions" }, actions) : null);
}
function segmented(options, current, onPick) {
  return el("div", { class: "segmented", role: "tablist" }, options.map(([value, label]) =>
    el("button", { type: "button", class: value === current ? "on" : null, onclick: () => onPick(value) }, label)));
}
const chip = (label, cls, title) => el("span", { class: `chip ${cls || ""}`, title }, label);

const STATUS = {
  awaiting_approval: ["Needs approval", "warn"], queued: ["Queued", ""], running: ["Running", "info pulse"],
  review: ["In review", "info"], complete: ["Complete", "ok"], failed: ["Failed", "bad"],
  inbox: ["In the inbox", ""], accepted: ["Accepted", "ok"], changes: ["Changes asked", "warn"],
  cancelled: ["Cancelled", ""], uncertain: ["Uncertain", "warn"], proposed: ["Proposed", ""],
};
function status(s, extra) {
  const [label, cls] = STATUS[s] || [s, ""];
  return el("span", { class: "status" }, el("span", { class: `dot ${cls}` }), label, extra ? el("span", { class: "muted" }, extra) : null);
}
const EFFORT_CLASS = { low: "ok", medium: "info", high: "accent", xhigh: "warn", max: "bad" };
function ladder(routing, attempts) {
  if (!routing || !routing.ladder) return el("span", { class: "muted" }, "—");
  const current = Math.min(attempts || 0, routing.ladder.length - 1);
  return el("span", { class: "ladder" }, routing.ladder.map((tier, i) => [
    i ? el("span", { class: "arrow" }, "›") : null,
    chip(tier, i === current && attempts ? `${EFFORT_CLASS[tier]} solid` : EFFORT_CLASS[tier],
      i === 0 ? "Starting effort" : "Effort on a retry after a failed check"),
  ]));
}
function meter(value) {
  const bar = el("span");
  bar.style.width = `${Math.max(2, Math.min(100, value || 0))}%`;  // CSSOM, allowed by the CSP
  return el("div", { class: "meter", title: `Difficulty ${value}/100` }, bar);
}

// ---------------------------------------------------------------- shared data

async function fleet(force) {
  if (!cache.fleet || force) cache.fleet = await api("GET", "/v1/fleet").catch(() => ({ workers: [], limits: [] }));
  return cache.fleet;
}
async function profiles(force) {
  if (!cache.profiles || force) cache.profiles = await api("GET", "/v1/routing/profiles");
  return cache.profiles;
}
function knownAdapters(f) {
  const names = new Set(["claude-code", "codex"]);
  for (const w of f.workers || []) for (const a of w.adapters || []) names.add(a.adapter);
  return [...names];
}
function knownProjects(f) {
  return [...new Set((f.workers || []).flatMap((w) => w.projects || []))].sort();
}

// ---------------------------------------------------------------- tasks

const FILTERS = [["all", "All"], ["approval", "Needs approval"], ["active", "Active"], ["review", "In review"], ["done", "Finished"]];
const FILTER_STATUS = { approval: ["awaiting_approval"], active: ["queued", "running", "uncertain"], review: ["review"],
  done: ["complete", "failed", "cancelled"] };
const inFilter = (t) => ui.filter === "all" || (ui.filter === "done" ? t.board.stage === "done"
  : t.board.stage !== "done" && FILTER_STATUS[ui.filter].includes(t.status));
const ui = { filter: "all", query: "", costGroup: "project" };

function decisionButtons(t) {
  const decide = (decision) => () => api("POST", `/v1/tasks/${t.task_id}/decisions`, { digest: t.digest, decision });
  return el("span", { class: "nowrap" },
    button("Approve", decide("approve"), "small primary"), " ",
    button("Reject", decide("reject"), "small"));
}

async function tasksView() {
  const [tasks, approvals, f] = await Promise.all([
    api("GET", "/v1/dashboard/tasks"), api("GET", "/v1/approvals").catch(() => []), fleet(true), loadTeam()]);
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const spend = rank() < 2 ? [] : await api("GET", `/v1/costs?group_by=project&since=${encodeURIComponent(today.toISOString())}`).catch(() => []);
  const spent = spend.reduce((s, r) => s + (r.measured_usd || 0) + (r.estimated_usd || 0), 0);
  const count = (...states) => tasks.filter((t) => states.includes(t.status)).length;
  cache.waiting = tasks.filter((t) => t.status === "awaiting_approval" && mayApprove(t)).length;
  cache.tasks = tasks;
  nav();
  const phone = new Map(approvals.filter((a) => a.state === "pending").map((a) => [a.task_id, a.request_id]));
  const live = (f.workers || []).filter((w) => w.live && !w.builtin).length;

  const q = ui.query.toLowerCase();
  const shown = tasks.filter((t) => inFilter(t)
    && (!q || [t.task_id, t.task.objective, t.task.project, t.plan.adapter, t.plan.worker_id, (t.plan.routing || {}).kind]
      .some((v) => text(v).toLowerCase().includes(q))));

  const search = el("input", { type: "search", placeholder: "Search tasks, projects, agents", value: ui.query, "aria-label": "Search tasks" });
  search.addEventListener("input", () => { ui.query = search.value; rerenderTable(); });
  const holder = el("div");
  function rerenderTable() {
    const qq = ui.query.toLowerCase();
    const rows = tasks.filter((t) => inFilter(t)
      && (!qq || [t.task_id, t.task.objective, t.task.project, t.plan.adapter, t.plan.worker_id, (t.plan.routing || {}).kind]
        .some((v) => text(v).toLowerCase().includes(qq))));
    holder.replaceChildren(taskTable(rows, phone));
  }
  holder.append(taskTable(shown, phone));

  return [
    pageHead("Tasks", "Everything your agents are doing. Each task is classified, routed to an eligible agent and waits for your approval unless a standing policy covers it.",
      el("button", { type: "button", class: "primary", onclick: () => openComposer() }, "＋ New task")),
    el("div", { class: "stats" },
      stat("Needs approval", cache.waiting, cache.waiting ? "Waiting on you" : "All clear"),
      stat("Active", count("queued", "running", "uncertain"), `${count("running")} running now`),
      stat("In review", tasks.filter((t) => t.board.stage === "review").length, "Patches and reports to check"),
      stat("Machines online", live, `${(f.workers || []).filter((w) => !w.builtin).length} enrolled or seen`),
      rank() < 2 ? null : stat("Spend today", usd(spent), "Measured plus estimated")),
    el("div", { class: "toolbar" }, el("div", { class: "search" }, search),
      segmented(FILTERS, ui.filter, (v) => { ui.filter = v; render(); })),
    card(null, null, null, holder),
  ];
}
function stat(label, value, sub) {
  return el("div", { class: "stat" }, el("div", { class: "label" }, label), el("div", { class: "value" }, text(value)),
    el("div", { class: "sub" }, sub));
}
function taskTable(rows, phone) {
  return table(["Task", "Type", "Effort", "Agent", "Status", " "], rows.map((t) => {
    const r = t.plan.routing || {};
    const agent = t.plan.adapter
      ? [el("div", { class: "primary nowrap" }, t.plan.adapter), el("div", { class: "secondary nowrap" }, `on ${t.plan.worker_id}`)]
      : el("span", { class: "muted", title: text(t.plan.reason) }, t.task.mode === "manual" ? "Pick an agent" : "Unassigned");
    let actions = null;
    if (t.status === "awaiting_approval" && (t.task.mode !== "manual" || t.plan.worker_id) && mayApprove(t)) {
      actions = t.task.classification === "restricted" && phone.has(t.task_id)
        ? el("a", { class: "button small", href: `/dashboard/approve/${phone.get(t.task_id)}`, onclick: (e) => e.stopPropagation() }, "Approve with passkey")
        : decisionButtons(t);
    }
    return [
      [el("div", { class: "primary" }, t.task.objective), el("div", { class: "secondary mono" }, `${short(t.task_id)} · ${t.task.project}`),
        pipelineLine(t)],
      r.kind ? chip(r.kind, r.kind_source === "owner" ? "solid" : "", r.kind_source === "owner" ? "Set by you" : "Detected by the classifier") : "—",
      ladder(r, t.attempts),
      agent,
      [status(t.board.stage === "inbox" ? "inbox" : t.board.outcome || t.status), holderLine(t), t.waiting ? el("div", { class: "secondary" }, t.waiting) : null],
      el("div", { class: "right" }, actions),
    ];
  }), (i) => { location.hash = `#/task/${encodeURIComponent(rows[i].task_id)}`; },
  "No tasks match", "Create one with New task, or clear the filter.");
}

// Pipelines: a parent lists its steps; a step points at its parent.
function pipelineLine(t) {
  if (t.steps) return el("div", { class: "secondary" }, `Pipeline: ${t.steps.map((s) => `${s.step_id} ${s.status}`).join(" › ")}`);
  if (t.step_id) return el("div", { class: "secondary" }, `Step ${t.step_id} of ${short(t.parent_task_id)}${t.waiting ? ` · ${t.waiting}` : ""}`);
  return null;
}
function pipelineCard(read) {
  if (!read.steps && !read.step_id) return null;
  if (read.step_id) {
    return card("Pipeline", null, null, el("div", { class: "card-body" }, "Step ", el("strong", {}, read.step_id), " of ",
      el("a", { class: "link", href: `#/task/${encodeURIComponent(read.parent_task_id)}` }, short(read.parent_task_id))));
  }
  return card("Pipeline", read.task.pipeline, null, table(["Step", "Status", "Task"], read.steps.map((s) => [
    s.step_id, status(s.status), s.task_id ? el("a", { class: "link mono", href: `#/task/${encodeURIComponent(s.task_id)}` }, short(s.task_id)) : "—"])));
}

// ---------------------------------------------------------------- task detail

function diffView(content) {
  const pre = el("pre", { class: "diff" });
  for (const line of content.split("\n")) {
    const cls = line.startsWith("@@") ? "hunk" : line.startsWith("+") ? "add" : line.startsWith("-") ? "del" : "";
    pre.append(el("div", { class: cls }, line || " "));
  }
  return pre;
}
function routingCard(read) {
  const r = read.plan.routing;
  if (!r) return card("Routing", "This plan predates the classifier.", null, el("div", { class: "card-body muted" }, text(read.plan.reason)));
  return card("Routing decision", "Why this agent and this much effort", null, el("div", { class: "card-body" },
    el("dl", { class: "kv" },
      el("dt", {}, "Type"), el("dd", {}, chip(r.kind, "solid"), el("span", { class: "muted" }, r.kind_source === "owner" ? " set by you" : " detected")),
      el("dt", {}, "Difficulty"), el("dd", {}, meter(r.difficulty), el("span", { class: "muted" }, `${r.difficulty}/100 · ${r.confidence} confidence`)),
      el("dt", {}, "Effort ladder"), el("dd", {}, ladder(r, read.attempts), el("div", { class: "muted" },
        r.ladder.length > 1 ? "Starts on the left. A retry after a failed check moves one step right." : "Fixed for every attempt.")),
      r.model ? [el("dt", {}, "Model"), el("dd", { class: "mono" }, r.model)] : null,
      el("dt", {}, "Reason"), el("dd", {}, text(read.plan.reason))),
    r.cues && r.cues.length ? el("details", {}, el("summary", {}, `${r.cues.length} signals the classifier used`),
      el("ul", { class: "cues" }, r.cues.map((c) => el("li", {}, c)))) : null));
}

async function taskView(id) {
  const read = await api("GET", `/v1/tasks/${encodeURIComponent(id)}/plan`);
  const t = read.task, limits = t.limits || {};
  const actions = [];
  if (read.status === "awaiting_approval" && (t.mode !== "manual" || read.plan.worker_id) && mayApprove(read)) {
    actions.push(button("Approve", () => api("POST", `/v1/tasks/${id}/decisions`, { digest: read.digest, decision: "approve" }), "primary"),
      button("Reject", () => api("POST", `/v1/tasks/${id}/decisions`, { digest: read.digest, decision: "reject" })));
    if (t.classification === "restricted") {
      actions.push(button("Send to phone", () => api("POST", `/v1/tasks/${id}/approval-requests`)));
    }
  }
  if (["queued", "running", "awaiting_approval"].includes(read.status) && mayAct(read)) {
    actions.push(button("Stop", async () => {
      if (!window.confirm("Stop this task? A stop cannot undo work an agent already finished.")) throw new Error("cancelled");
      return api("POST", `/v1/tasks/${id}/stop`, { digest: read.digest });
    }, "danger"));
  }

  const team = await taskTeamCards(read);
  actions.unshift(...team.actions);
  const left = [team.review, routingCard(read), team.context, pipelineCard(read)];
  const allEvents = read.events || [];
  const activityMode = localStorage.getItem("relay.activity") || "all";
  const events = activityMode === "problems" ? allEvents.filter((e) => e.type === "failure")
    : activityMode === "final" ? allEvents.filter((e) => e.type !== "progress").slice(-1) : allEvents;
  const activityPick = segmented([["all", "All"], ["problems", "Problems"], ["final", "Final only"]], activityMode,
    (v) => { localStorage.setItem("relay.activity", v); render(); });
  left.push(card("Activity", `${allEvents.length} events · attempt ${read.attempts} of ${limits.max_attempts || "?"}`, activityPick,
    events.length ? el("div", { class: "card-body" }, el("ul", { class: "timeline" }, events.map((e) => el("li", {},
      el("span", { class: `dot ${e.type === "failure" ? "bad" : e.type === "result" ? "ok" : "info"}` }),
      el("div", {}, el("div", {}, el("strong", {}, e.type), " ", el("span", { class: "muted" }, ago(e.sent_at))),
        el("div", { class: "muted" }, e.progress || (e.failure ? `${e.failure.category}: ${e.failure.detail || ""}` : "")
          || (e.result ? `${e.result.outcome}` : "")))))))
      : el("div", { class: "empty" }, el("strong", {}, "No activity yet"), "Events appear here once an agent picks the task up.")));
  const artifacts = el("div", { class: "card-body" }, "Loading…");
  left.push(card("Artifacts", "Patches, test logs and reports", null, artifacts));
  loadArtifacts(id, artifacts);
  const trace = el("div", { class: "card-body" }, "Loading…");
  left.push(card("Trace", null, null, trace));
  left.push(team.comments);
  api("GET", `/v1/tasks/${encodeURIComponent(id)}/trace`).then(
    (tr) => trace.replaceChildren(table(["Span", "Started", "Ended", "Machine"], (tr.spans || tr || []).map((s) =>
      [s.name, stamp(s.start), stamp(s.end), s.worker_id || ""]), null, "No spans")),
    (e) => trace.replaceChildren(el("p", { class: "muted" }, e.message)));

  const right = [team.people, card("Assignment", null, null, el("div", { class: "card-body" }, el("dl", { class: "kv" },
    el("dt", {}, "Agent"), el("dd", {}, read.plan.adapter || el("span", { class: "muted" }, "none yet")),
    el("dt", {}, "Machine"), el("dd", {}, read.plan.worker_id || "—"),
    el("dt", {}, "Mode"), el("dd", {}, t.mode),
    el("dt", {}, "Data"), el("dd", {}, t.classification),
    el("dt", {}, "Agents allowed"), el("dd", {}, (t.allowed_adapters || []).map((a) => chip(a))),
    el("dt", {}, "Budget"), el("dd", {}, limits.subscription_invocations ? "One subscription run" : `${usd(limits.max_cost_usd)} cap`),
    el("dt", {}, "Time limit"), el("dd", {}, `${Math.round((limits.wall_seconds || 0) / 60)} min`),
    el("dt", {}, "Plan digest"), el("dd", { class: "mono", title: read.digest }, short(text(read.digest).replace("sha256:", "")) + "…"))))];
  if (read.cost || read.spend) right.push(card("Cost", null, null, el("div", { class: "card-body" }, el("pre", {}, JSON.stringify(read.cost || read.spend, null, 2)))));
  if (read.eligible && mayAct(read)) {
    right.push(card("Pick an agent", "Manual mode: these pairs pass every check right now", null,
      table(["Agent", "Machine", ""], read.eligible.map((p) => [p.adapter, p.worker_id,
        button("Assign", () => api("POST", `/v1/tasks/${id}/assign`, { worker_id: p.worker_id, adapter: p.adapter, digest: read.digest }), "small primary")]),
      null, "No eligible pair", read.eligible_reason || "")));
  }
  if (read.status === "running" || (read.steering && read.steering.length)) {
    const input = el("input", { type: "text", maxlength: "500", placeholder: "e.g. don't touch the lockfile", "aria-label": "Steering message" });
    input.style.width = "100%";
    const decide = (s, decision) => button(decision, () => api("POST", `/v1/tasks/${id}/steering/${s.steering_message_id}/decisions`, { decision }), "small");
    right.push(card("Steer", "Send a short note to the running agent", null, el("div", { class: "card-body" },
      read.status === "running" && mayAct(read) ? el("div", { class: "toolbar" }, input,
        button("Send", () => api("POST", `/v1/tasks/${id}/steer`, { message: input.value }), "primary")) : null,
      (read.steering || []).length ? table(["Message", "State", ""], read.steering.map((s) => [s.message, s.state,
        s.state === "awaiting_approval" ? [decide(s, "approve"), " ", decide(s, "reject")] : ""])) : null)));
  }
  right.push(card("Task envelope", null, null, el("div", { class: "card-body" }, el("details", {}, el("summary", {}, "Show JSON"),
    el("pre", {}, JSON.stringify(t, null, 2))))));

  return [
    el("a", { class: "crumb", href: "#/tasks" }, "‹ Tasks"),
    pageHead(t.objective, null, ...actions),
    el("div", { class: "toolbar" }, status(read.board.outcome || (read.board.stage === "inbox" ? "inbox" : read.status)), chip(t.project), el("span", { class: "muted mono" }, read.task_id)),
    el("div", { class: "grid2" }, el("div", {}, left), el("div", {}, right)),
  ];
}

async function loadArtifacts(id, holder) {
  try {
    const list = await api("GET", `/v1/tasks/${encodeURIComponent(id)}/artifacts`);
    const blocks = [];
    for (const a of list) {
      const full = await api("GET", `/v1/tasks/${encodeURIComponent(id)}/artifacts/${encodeURIComponent(a.digest)}`);
      blocks.push(el("details", { open: a.kind === "patch" ? true : null },
        el("summary", {}, `${a.kind} · ${a.bytes} bytes · ${short(a.digest.replace("sha256:", ""))}`),
        a.kind === "patch" ? diffView(full.content) : el("pre", {}, full.content)));
    }
    holder.replaceChildren(...(blocks.length ? blocks : [el("p", { class: "muted" }, "None yet.")]));
  } catch (e) { holder.replaceChildren(el("p", { class: "muted" }, e.message)); }
}

// ---------------------------------------------------------------- new task composer

// Access presets, after t3code's permission modes: one click instead of six checkboxes.
const ACCESS = { read: ["Read only", ["read_inputs", "review_patch"]],
  edit: ["Edit and test", ["read_inputs", "edit_sandbox", "run_scoped_tests", "return_patch"]],
  full: ["Full", ["read_inputs", "edit_sandbox", "run_scoped_tests", "return_patch", "review_patch", "propose_handoff"]],
  custom: ["Custom", null] };
const ACTIONS = [["read_inputs", "Read inputs"], ["edit_sandbox", "Edit in sandbox"], ["run_scoped_tests", "Run scoped tests"],
  ["return_patch", "Return a patch"], ["review_patch", "Review a patch"], ["propose_handoff", "Write a handoff"]];

function closeOverlay() { overlay.replaceChildren(); }

async function openComposer() {
  const [f, p] = await Promise.all([fleet(true), profiles()]);
  const adapters = knownAdapters(f);
  const projects = knownProjects(f);
  const field = (label, control, hint) => el("label", { class: "field" }, el("span", {}, label), control, hint ? el("small", {}, hint) : null);
  const project = el("input", { type: "text", list: "projects", value: projects[0] || "", required: true, pattern: "[a-z0-9][a-z0-9._\\-]{0,63}" });
  const objective = el("textarea", { placeholder: "What should the agent do? Be specific: name files, the failing test, the expected behaviour.", maxlength: "2000" });
  const kind = el("select", {}, el("option", { value: "" }, "Auto-detect"), p.kinds.map((k) => el("option", { value: k }, k)));
  const effort = el("select", {}, el("option", { value: "auto" }, "Auto (ladder)"), p.tiers.map((k) => el("option", { value: k }, k)));
  const mode = { value: "assisted" };
  const modePick = el("div");
  const renderMode = () => modePick.replaceChildren(segmented([["assisted", "Assisted"], ["manual", "Manual"], ["autonomous", "Autonomous"]],
    mode.value, (v) => { mode.value = v; renderMode(); }));
  renderMode();
  const classification = el("select", {}, ["standard", "restricted", "local_only"].map((c) => el("option", { value: c }, c.replace("_", " "))));
  const agentBoxes = adapters.map((a) => el("input", { type: "checkbox", value: a, checked: ["claude-code", "codex"].includes(a) }));
  const actionBoxes = ACTIONS.map(([a]) => el("input", { type: "checkbox", value: a, checked: ["read_inputs", "edit_sandbox", "run_scoped_tests", "return_patch"].includes(a) }));
  const access = { value: "edit" };
  const accessPick = el("div");
  const renderAccess = () => accessPick.replaceChildren(segmented(Object.entries(ACCESS).map(([k, [label]]) => [k, label]),
    access.value, (v) => {
      access.value = v;
      if (v !== "custom") for (const b of actionBoxes) b.checked = ACCESS[v][1].includes(b.value);
      renderAccess(); refreshPreview();
    }));
  renderAccess();
  for (const b of actionBoxes) b.addEventListener("change", () => { access.value = "custom"; renderAccess(); });
  const inputs = el("textarea", { placeholder: "src/parser.py\ntests/test_parser.py", rows: "3" });
  const tools = el("input", { type: "text", value: "git, python" });
  const base = el("input", { type: "text", placeholder: "40-character commit (optional)", pattern: "[0-9a-f]{40}" });
  const cost = el("input", { type: "number", min: "0", step: "0.5", value: "3" });
  const attempts = el("input", { type: "number", min: "1", max: "10", value: "2" });
  const minutes = el("input", { type: "number", min: "1", max: "1440", value: "15" });
  const inbox = el("input", { type: "checkbox" });
  const preview = el("div", { class: "preview" }, el("span", { class: "muted" }, "Start typing an objective to see how it will be routed."));

  const lines = (v) => v.split(/[\n,]/).map((s) => s.trim()).filter(Boolean);
  const checked = (boxes) => boxes.filter((b) => b.checked).map((b) => b.value);
  function draft() {
    const task = {
      schema_version: 1, project: project.value.trim(), objective: objective.value.trim(), mode: mode.value,
      classification: classification.value, allowed_adapters: checked(agentBoxes), allowed_actions: checked(actionBoxes),
      limits: { max_attempts: Number(attempts.value) || 1, wall_seconds: (Number(minutes.value) || 15) * 60, max_cost_usd: Number(cost.value) || 0 },
    };
    if (kind.value) task.kind = kind.value;
    if (effort.value !== "auto") task.effort = effort.value;
    const ins = lines(inputs.value), tl = lines(tools.value);
    if (ins.length) task.inputs = ins;
    if (tl.length) task.required_tools = tl;
    if (base.value.trim()) task.base_commit = base.value.trim();
    return task;
  }
  let timer = null, seq = 0;
  function refreshPreview() {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      const t = draft();
      if (!t.objective) return;
      const mine = ++seq;
      try {
        const res = await api("POST", "/v1/routing/classify", { project: t.project, objective: t.objective, kind: t.kind,
          effort: t.effort, classification: t.classification, allowed_adapters: t.allowed_adapters, allowed_actions: t.allowed_actions,
          inputs: t.inputs || [], required_tools: t.required_tools || [], max_attempts: t.limits.max_attempts, max_cost_usd: t.limits.max_cost_usd });
        if (mine !== seq) return;
        const r = res.routing;
        const pair = res.pairs && res.pairs[0];
        preview.replaceChildren(
          el("div", { class: "head" }, chip(r.kind, "solid"), meter(r.difficulty), el("span", { class: "muted" }, `difficulty ${r.difficulty}`), ladder(r, 0)),
          el("div", { class: "muted" }, pair ? `Would go to ${pair.adapter} on ${pair.worker_id}${pair.model ? ` (${pair.model})` : ""}.`
            : res.reason ? `No agent can take it right now: ${res.reason}` : "Pick a project and at least one agent to see the assignment."),
          r.cues.length ? el("div", { class: "muted" }, `Signals: ${r.cues.slice(0, 5).join(" · ")}`) : null);
      } catch (e) { if (mine === seq) preview.replaceChildren(el("span", { class: "muted" }, e.message)); }
    }, 300);
  }
  for (const node of [project, objective, kind, effort, classification, cost, attempts, inputs, tools, ...agentBoxes, ...actionBoxes]) {
    node.addEventListener("input", refreshPreview);
    node.addEventListener("change", refreshPreview);
  }

  const submit = el("button", { type: "button", class: "primary" }, "Create task");
  submit.addEventListener("click", act("Create task", async () => {
    const task = draft();
    if (!task.objective) throw new Error("Write an objective first");
    if (!task.allowed_adapters.length) throw new Error("Allow at least one agent");
    const key = "ui-" + Array.from(crypto.getRandomValues(new Uint8Array(12)), (b) => b.toString(16).padStart(2, "0")).join("");
    return api("POST", `/v1/tasks${inbox.checked ? "?inbox=true" : ""}`, task, { "Idempotency-Key": key });
  }, (result) => { closeOverlay(); location.hash = `#/task/${encodeURIComponent(result.task_id)}`; render(); }));

  overlay.replaceChildren(
    el("div", { class: "scrim", onclick: closeOverlay }),
    el("aside", { class: "drawer", role: "dialog", "aria-label": "New task" },
      el("div", { class: "drawer-head" }, el("h2", {}, "New task"), el("span", { class: "spacer" }),
        el("button", { type: "button", class: "ghost", onclick: closeOverlay, "aria-label": "Close" }, "✕")),
      el("div", { class: "drawer-body" },
        el("datalist", { id: "projects" }, projects.map((x) => el("option", { value: x }))),
        field("Project", project, "A project your machines serve. Machines advertise projects in their heartbeat."),
        field("Objective", objective),
        preview,
        el("div", { class: "row2" }, field("Type", kind, "Auto uses the classifier."), field("Effort", effort, "Auto starts low and climbs on retries.")),
        el("div", { class: "checks inbox-choice" }, el("label", {}, inbox, "Put it in the inbox for anyone on the project to claim")),
        field("Approval mode", modePick, "Assisted waits for you. Manual lets you pick the agent. Autonomous runs inside a standing policy you approved."),
        field("Agents allowed", el("div", { class: "checks" }, agentBoxes.map((b) => el("label", { class: "nowrap" }, b, b.value))), "Order breaks ties after your routing profile."),
        field("Data", classification, "Restricted needs a passkey to approve. Local only runs on a local model with no network."),
        field("Access", accessPick, "Read only can never change code. Edit and test returns a patch. Full also lets the agent review and write a handoff."),
        field("Allowed actions", el("div", { class: "checks" }, actionBoxes.map((b, i) => el("label", {}, b, ACTIONS[i][1])))),
        el("details", {}, el("summary", {}, "Inputs, tools and limits"),
          field("Input paths", inputs, "One per line. Agents only see these."),
          el("div", { class: "row2" }, field("Required tools", tools), field("Base commit", base)),
          el("div", { class: "row3" }, field("Budget (USD)", cost), field("Max attempts", attempts), field("Time limit (min)", minutes)))),
      el("div", { class: "drawer-foot" }, el("button", { type: "button", onclick: closeOverlay }, "Cancel"), submit)));
  objective.addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); submit.click(); } });
  objective.focus();
}

// ---------------------------------------------------------------- machines

async function machinesView() {
  const [devices, f, pool] = await Promise.all([api("GET", "/v1/devices").catch(() => ({})), fleet(true), api("GET", "/v1/pool")]);
  const owners = new Map(pool.map((d) => [d.worker_id, d.owner_id]));
  const beats = new Map((f.workers || []).map((w) => [w.worker_id, w]));
  const enrolled = new Set((devices.devices || []).map((d) => d.worker_id));
  const rows = [];
  for (const d of devices.devices || []) rows.push({ id: d.worker_id, device: d, beat: beats.get(d.worker_id) });
  for (const w of f.workers || []) if (!enrolled.has(w.worker_id)) rows.push({ id: w.worker_id, beat: w });
  rows.sort((a, b) => a.id.localeCompare(b.id));
  const online = rows.filter((r) => r.beat && r.beat.live && (!r.device || r.device.state !== "revoked")).length;

  const enrollments = devices.enrollments || [];
  return [
    pageHead("Machines", `${online} of ${rows.length} online. Each machine runs a worker that heartbeats, claims leases and runs agents in its own sandbox.`,
      rank() >= 1 ? el("button", { type: "button", class: "primary", onclick: openAddMachine }, "＋ Add machine") : null),
    poolCard(pool),
    enrollments.length ? card("Waiting to join", "Compare the fingerprint the worker printed before you approve", null,
      table(["Machine", "Fingerprint", "Expires", " "], enrollments.map((e) => {
        const fp = el("input", { type: "text", placeholder: "Paste the fingerprint the worker shows", "aria-label": "Device fingerprint" });
        return [el("span", { class: "primary" }, e.worker_id), el("span", { class: "mono secondary" }, e.device_fingerprint), ago(e.expires_at),
          el("span", { class: "nowrap" }, fp, " ",
            button("Approve", () => api("POST", `/v1/devices/enrollments/${e.enrollment_id}/decision`, { decision: "approve", device_fingerprint: fp.value.trim() }), "small primary"), " ",
            button("Reject", () => api("POST", `/v1/devices/enrollments/${e.enrollment_id}/decision`, { decision: "reject" }), "small"))];
      }))) : null,
    card(null, null, null, table(["Machine", "Status", "Agents", "Projects", "Sandbox", "Last seen", " "], rows.map((r) => {
      const revoked = r.device && r.device.state === "revoked";
      const live = r.beat && r.beat.live;
      const state = revoked ? el("span", { class: "status" }, el("span", { class: "dot bad" }), "Revoked")
        : live ? el("span", { class: "status" }, el("span", { class: "dot ok" }), "Connected")
          : el("span", { class: "status" }, el("span", { class: "dot" }), r.device ? "Offline" : "Not seen");
      const adapters = ((r.beat || {}).adapters || []).map((a) => chip(a.adapter, a.state === "ready" ? "ok" : a.state === "rate_limited" ? "warn" : "bad",
        `${a.state}${a.account_alias ? ` · account ${a.account_alias}` : ""}${a.version ? ` · ${a.version}` : ""}`));
      return [
        [el("div", { class: "primary" }, r.id), el("div", { class: "secondary" },
          r.beat && r.beat.builtin ? "Built into the hub (mock agents)" : r.device ? `Enrolled ${ago(r.device.enrolled_at)}` : "Local worker token")],
        state, adapters.length ? adapters : el("span", { class: "muted" }, "—"),
        ((r.beat || {}).projects || []).map((p) => chip(p)),
        el("span", { class: "secondary" }, [(r.beat || {}).os, (r.beat || {}).sandbox].filter(Boolean).join(" · ") || "—"),
        el("span", { title: stamp((r.beat || {}).last_heartbeat || (r.device || {}).last_seen) }, r.beat && r.beat.builtin ? "always" : ago((r.beat || {}).last_heartbeat || (r.device || {}).last_seen)),
        r.device && !revoked && (rank() === 3 || owners.get(r.id) === me().member_id) ? el("div", { class: "right" }, button("Revoke", async () => {
          if (!window.confirm(`Revoke ${r.id}? Its certificates stop working at once and running tasks turn uncertain.`)) throw new Error("cancelled");
          return api("POST", `/v1/devices/${encodeURIComponent(r.id)}/revoke`);
        }, "small danger")) : "",
      ];
    }), null, "No machines yet", "Add one with Add machine, or start a local worker.")),
  ];
}

// Draw a QR code from the hub's module rows on a canvas: no image, no third-party code.
function qrCanvas(rows) {
  const scale = 7, quiet = 4, n = rows.length, size = (n + quiet * 2) * scale;
  const canvas = el("canvas", { width: String(size), height: String(size), class: "qr", role: "img", "aria-label": "Pairing QR code" });
  const g = canvas.getContext("2d");
  g.fillStyle = "#ffffff"; g.fillRect(0, 0, size, size);
  g.fillStyle = "#000000";
  rows.forEach((row, y) => { for (let x = 0; x < row.length; x++) if (row[x] === "1") g.fillRect((x + quiet) * scale, (y + quiet) * scale, scale, scale); });
  return canvas;
}
async function openConnectPhone() {
  const body = el("div", { class: "drawer-body" }, "Creating a code…");
  overlay.replaceChildren(el("div", { class: "scrim", onclick: closeOverlay }),
    el("aside", { class: "drawer", role: "dialog", "aria-label": "Connect a phone" },
      el("div", { class: "drawer-head" }, el("h2", {}, "Connect a phone"), el("span", { class: "spacer" }),
        el("button", { type: "button", class: "ghost", onclick: closeOverlay, "aria-label": "Close" }, "✕")),
      body,
      el("div", { class: "drawer-foot" }, el("button", { type: "button", onclick: () => { closeOverlay(); render(); } }, "Done"))));
  try {
    const r = await api("POST", "/v1/phones/pairing");
    const copy = el("button", { type: "button", class: "small" }, "Copy link");
    copy.addEventListener("click", () => navigator.clipboard.writeText(r.payload).then(() => say("Link copied", "ok")));
    body.replaceChildren(
      el("ol", { class: "steps" },
        el("li", {}, "Install the Agent Relay app on your Android phone."),
        el("li", {}, "Open it and tap ", el("strong", {}, "Scan QR code"), "."),
        el("li", {}, "Point the camera here. That's it: no typing, no passwords.")),
      el("div", { class: "qr-wrap" }, r.qr ? qrCanvas(r.qr) : el("p", { class: "muted" }, "QR drawing needs the segno package on the hub. Use the link instead.")),
      el("p", { class: "muted" }, "Works once, for 5 minutes. The phone must reach ", el("code", {}, r.hub),
        ": use a tailnet name (tailscale serve) or your LAN address, not 127.0.0.1."),
      el("div", { class: "toolbar" }, copy));
  } catch (e) { body.replaceChildren(el("p", { class: "muted" }, e.message)); }
}

function openAddMachine() {
  const id = el("input", { type: "text", placeholder: "laptop-b", pattern: "[a-z0-9][a-z0-9._\\-]{0,63}" });
  const out = el("div");
  const go = el("button", { type: "button", class: "primary" }, "Create pairing code");
  go.addEventListener("click", act("Pairing code", () => api("POST", "/v1/devices/pairing-codes", { worker_id: id.value.trim() }), (r) => {
    out.replaceChildren(el("div", { class: "preview" },
      el("p", {}, "Valid 10 minutes, usable once. On the new machine, with its worker.json pointing at ", el("code", {}, r.worker_url), ", run:"),
      el("pre", {}, `relay-worker enroll --config worker.json \\\n  --code ${r.code} \\\n  --hub-fingerprint ${r.hub_fingerprint}`),
      el("p", { class: "muted" }, "Then come back to Machines and approve it after checking the fingerprint it prints.")));
  }));
  overlay.replaceChildren(el("div", { class: "scrim", onclick: closeOverlay }),
    el("aside", { class: "drawer", role: "dialog", "aria-label": "Add machine" },
      el("div", { class: "drawer-head" }, el("h2", {}, "Add a machine"), el("span", { class: "spacer" }),
        el("button", { type: "button", class: "ghost", onclick: closeOverlay, "aria-label": "Close" }, "✕")),
      el("div", { class: "drawer-body" },
        el("p", { class: "muted" }, "Machines join over mutual TLS. Put the hub and workers on one private network, such as a tailnet, and grant workers only the worker port."),
        el("label", { class: "field" }, el("span", {}, "Machine name"), id, el("small", {}, "Lowercase letters, digits, dots, dashes.")),
        out),
      el("div", { class: "drawer-foot" }, el("button", { type: "button", onclick: closeOverlay }, "Close"), go)));
  id.focus();
}

// ---------------------------------------------------------------- agents

async function agentsView() {
  const [f, p, subs] = await Promise.all([fleet(true), profiles(true), rank() < 1 ? [] : api("GET", "/v1/accounts").catch(() => [])]);
  const byAdapter = new Map();
  for (const w of f.workers || []) {
    for (const a of w.adapters || []) {
      if (!byAdapter.has(a.adapter)) byAdapter.set(a.adapter, []);
      byAdapter.get(a.adapter).push({ worker: w, entry: a });
    }
  }
  const preferredBy = (name) => Object.entries(p.profiles).filter(([, prof]) => (prof.prefer || [])[0] === name).map(([k]) => k);
  const limits = f.limits || [];
  const rows = [...byAdapter.entries()].sort(([a], [b]) => a.localeCompare(b)).map(([name, list]) => {
    const ready = list.filter((x) => x.entry.state === "ready" && x.worker.live).length;
    const models = [...new Set(Object.values(p.profiles).map((prof) => (prof.models || {})[name]).filter(Boolean))];
    return [
      [el("div", { class: "primary" }, name), el("div", { class: "secondary" }, AGENT_NOTES[name] || "Custom adapter")],
      el("span", { class: "status" }, el("span", { class: `dot ${ready ? "ok" : "warn"}` }), `${ready} of ${list.length} ready`),
      list.map((x) => chip(x.worker.worker_id, x.entry.state === "ready" && x.worker.live ? "ok" : "warn", `${x.entry.state} · account ${x.entry.account_alias || "?"}`)),
      preferredBy(name).map((k) => chip(k, "accent")),
      models.length ? models.map((m) => chip(m)) : el("span", { class: "muted" }, "CLI default"),
    ];
  });
  return [
    pageHead("Agents", "The coding agents your machines offer. Routing profiles decide which one gets each type of task."),
    card(null, null, null, table(["Agent", "Availability", "Machines", "First choice for", "Models"], rows, null,
      "No agents", "Machines report their agents in each heartbeat.")),
    subs.length ? subscriptionsCard(subs) : null,
    rank() < 2 ? null : card("Usage limits", "Agents the hub is holding back after a rate limit or a failed sign-in", limits.length
      ? button("Clear all", () => api("DELETE", "/v1/limits"), "small") : null,
    table(["Agent", "Machine", "Until", "Reason", " "], limits.map((l) => [l.adapter, l.worker_id, ago(l.until), l.reason,
      el("div", { class: "right" }, button("Clear", () => api("DELETE", `/v1/limits?worker_id=${encodeURIComponent(l.worker_id)}&adapter=${encodeURIComponent(l.adapter)}`), "small"))]),
    null, "No limits", "Every agent can take work.")),
  ];
}
const HEALTH = { ok: ["ok", "Healthy"], slowed: ["warn", "Slowed down"], limited: ["warn", "At its limit"], stopped: ["bad", "Stopped"] };
function subscriptionsCard(subs) {
  return card("Subscriptions", "Each task goes to the least busy subscription. Machines signed in to the same plan share its limits.", null,
    table(["Account", "Health", "Machines", "Tasks now", "Last 5 hours", " "], subs.map((s) => [
      [el("div", { class: "primary" }, s.account_alias), el("div", { class: "secondary" }, s.adapter)],
      [chip(HEALTH[s.state][1], HEALTH[s.state][0]), el("div", { class: "secondary" }, s.state === "limited" ? `Resets ${ago(s.until)}`
        : s.state === "slowed" ? "One task at a time for a day after a limit" : s.state === "stopped" ? "The provider suspended an account" : "")],
      s.machines.map((m) => chip(m)), `${s.running} running, ${s.waiting} waiting`,
      `${s.runs_5h} ${s.runs_5h === 1 ? "run" : "runs"}, ${s.tokens_5h.toLocaleString()} tokens`,
      s.state === "stopped" && s.mine ? el("div", { class: "right" }, button("Resume", () => api("POST", `/v1/accounts/${encodeURIComponent(s.adapter)}/resume`), "small")) : ""]),
    null, "No subscriptions"));
}
const AGENT_NOTES = {
  "claude-code": "Claude Code, headless. Takes --effort and --model.",
  codex: "Codex CLI exec. Takes model_reasoning_effort and -m.",
  local: "Local OpenAI-compatible model. No network.",
  ollama: "Local model. No network.",
};

// ---------------------------------------------------------------- routing

async function routingView() {
  const p = await profiles(true);
  const f = await fleet();
  const adapters = knownAdapters(f);
  const tierSelect = (value, allowNone) => el("select", {}, allowNone ? el("option", { value: "" }, "—") : null,
    p.tiers.map((t) => el("option", { value: t, selected: t === value }, t)));
  const rows = p.kinds.map((kind) => {
    const prof = p.profiles[kind];
    const prefer = el("input", { type: "text", value: (prof.prefer || []).join(", "), placeholder: "allowlist order", list: "adapters" });
    const models = el("input", { type: "text", value: Object.entries(prof.models || {}).map(([a, m]) => `${a}=${m}`).join(", "), placeholder: "claude-code=sonnet" });
    const min = tierSelect(prof.min_effort, true), max = tierSelect(prof.max_effort, true);
    const save = () => {
      const pairs = models.value.split(",").map((s) => s.trim()).filter(Boolean).map((s) => s.split("=").map((x) => x.trim()));
      if (pairs.some((x) => x.length !== 2 || !x[0] || !x[1])) throw new Error("Models look like adapter=model, separated by commas");
      return api("PUT", `/v1/routing/profiles/${kind}`, {
        prefer: prefer.value.split(",").map((s) => s.trim()).filter(Boolean), models: Object.fromEntries(pairs),
        min_effort: min.value || null, max_effort: max.value || null });
    };
    return [el("span", { class: "primary" }, kind), prefer, models, min, max,
      el("span", { class: "nowrap" }, button("Save", async () => { const r = await save(); cache.profiles = null; return r; }, "small primary"), " ",
        button("Reset", async () => { const r = await api("DELETE", `/v1/routing/profiles/${kind}`); cache.profiles = null; return r; }, "small ghost"))];
  });

  const sample = el("textarea", { placeholder: "Try an objective, e.g. Fix the race in the scheduler across all services" });
  const out = el("div", { class: "muted" }, "The classifier runs on the hub. Nothing is submitted.");
  let timer = null;
  sample.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      if (!sample.value.trim()) return;
      try {
        const { routing: r } = await api("POST", "/v1/routing/classify", { objective: sample.value.trim() });
        out.replaceChildren(el("div", { class: "toolbar" }, chip(r.kind, "solid"), meter(r.difficulty), el("span", {}, `difficulty ${r.difficulty}`), ladder(r, 0),
          chip(`${r.confidence} confidence`)), el("ul", { class: "cues" }, r.cues.map((c) => el("li", {}, c))));
      } catch (e) { out.replaceChildren(e.message); }
    }, 250);
  });

  return [
    pageHead("Routing", "How tasks find the right agent. In Auto, the hub classifies each task's type and difficulty, starts at the lowest effort that fits and moves up a step only after a check fails."),
    card("Profiles by task type", "Preferred agents re-order the agents a task allows. They never add one. Changes apply to tasks planned after you save.", null,
      el("datalist", { id: "adapters" }, adapters.map((a) => el("option", { value: a }))),
      table(["Type", "Preferred agents (first wins)", "Models", "Min effort", "Max effort", ""], rows)),
    el("div", { class: "grid2" },
        card("Try the classifier", null, null, el("div", { class: "card-body" }, sample, el("div", { class: "preview" }, out))),
        card("How Auto decides", null, null, el("div", { class: "card-body" }, el("ul", { class: "cues" },
          el("li", {}, "Type comes from the objective's words, unless you set it."),
          el("li", {}, "Difficulty starts from the type and moves with scope cues: a named file or 'small' lowers it, 'across all services', concurrency, security or a redesign raises it."),
          el("li", {}, "The starting effort comes from difficulty, clamped by the profile. Auto never picks max; only you can."),
          el("li", {}, "With more than one attempt, a retry after a failed test or agent error climbs the ladder. The whole ladder is part of the plan you approve."),
          el("li", {}, "Claude Code gets --effort and --model. Codex gets model_reasoning_effort and -m. Local and mock agents ignore effort."))))),
  ];
}

// ---------------------------------------------------------------- costs

async function costsView() {
  const rows = await api("GET", `/v1/costs?group_by=${ui.costGroup}`).catch((e) => { say(e.message, "bad"); return []; });
  const total = (k) => rows.reduce((s, r) => s + (r[k] || 0), 0);
  return [
    pageHead("Costs", "Spend reported by agents. Measured comes from the provider; estimated is the CLI's own figure."),
    el("div", { class: "stats" }, stat("Measured", usd(total("measured_usd")), "Provider reported"),
      stat("Estimated", usd(total("estimated_usd")), "Client estimates"), stat("Unknown", total("unknown_count"), "Runs with no usage report")),
    el("div", { class: "toolbar" }, segmented([["project", "By project"], ["adapter", "By agent"], ["account_alias", "By account"], ["task", "By task"]],
      ui.costGroup, (v) => { ui.costGroup = v; render(); })),
    card(null, null, null, table([ui.costGroup.replace("_", " "), " Measured", " Estimated", " Unknown", " Tasks"], rows.map((r) => [
      el("span", { class: ui.costGroup === "task" ? "mono" : "primary" }, ui.costGroup === "task" ? short(r.key) : r.key),
      el("div", { class: "right" }, usd(r.measured_usd)), el("div", { class: "right" }, usd(r.estimated_usd)),
      el("div", { class: "right" }, text(r.unknown_count)), el("div", { class: "right" }, text(r.tasks))]), null, "No spend yet")),
  ];
}

// ---------------------------------------------------------------- settings

async function settingsView() {
  const [control, keys, policies, phones] = await Promise.all([
    api("GET", "/v1/control").catch(() => null), api("GET", "/v1/passkeys").catch(() => null), rank() === 3 ? api("GET", "/v1/policies").catch(() => []) : [],
    api("GET", "/v1/phones").catch(() => [])]);
  const out = [pageHead("Settings", "Dispatch, approvals and your session."), profileCard()];
  if (control && rank() >= 2) {
    const sw = el("button", { type: "button", class: `switch ${control.paused ? "" : "on"}`, "aria-label": "Dispatch", "aria-pressed": control.paused ? "false" : "true" });
    sw.addEventListener("click", act(control.paused ? "Resume dispatch" : "Pause dispatch", () => api("POST", "/v1/control/pause", { paused: !control.paused })));
    out.push(card("Dispatch", control.paused ? "Paused: no new leases go out. Running jobs continue unless you stop them." : "Running: approved tasks go to machines as they claim them.",
      sw));
  }
  if (keys) {
    out.push(card("Passkeys", keys.configured ? `${keys.credential_ids.length} registered. Restricted tasks need one to approve, from your phone or here.`
      : "Not configured. Start the hub with --rp-id and --origin to use passkeys and phone approvals.",
    keys.configured ? button("Register a passkey", registerPasskey, "primary") : null));
  }
  out.push(card("Phones", "The Agent Relay Android app: approvals, live tasks and new tasks from your phone",
    button("Connect a phone", openConnectPhone, "primary"),
    table(["Phone", "Paired", "Last seen", ""], phones.map((ph) => [ph.name, ago(ph.created), ago(ph.last_seen),
      button("Revoke", () => {
        if (!window.confirm(`Revoke ${ph.name}? The app on it signs out at once.`)) throw new Error("cancelled");
        return api("DELETE", `/v1/phones/${ph.phone_id}`);
      }, "small danger")]), null, "No phones yet", "Connect one to approve tasks from anywhere.")));
  if (rank() === 3) out.push(card("Standing policies", "Autonomous mode runs tasks that fit an approved policy without asking", null,
    table(["Project", "Agents", "Data", "Budget", "Expires", "State"], (policies || []).map((pol) => [
      pol.project || (pol.policy || {}).project, ((pol.allowed_adapters || (pol.policy || {}).allowed_adapters) || []).map((a) => chip(a)),
      text(pol.classifications || (pol.policy || {}).classifications), usd(pol.max_cost_usd || (pol.policy || {}).max_cost_usd),
      ago(pol.expires_at || (pol.policy || {}).expires_at), text(pol.state || pol.status)]), null, "No policies",
    "Create one with POST /v1/policies or the CLI, then approve it here.")));
  out.push(card("Session", session ? `Signed in until ${stamp(session.expires)}.` : null,
    button("Sign out", () => api("POST", "/dashboard/logout"), "small", () => { location.reload(); })));
  return out;
}

const b64u = {
  dec: (s) => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0)),
  enc: (buf) => btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, ""),
};
async function registerPasskey() {
  const opts = await api("POST", "/v1/passkeys/register/begin");
  const cred = await navigator.credentials.create({ publicKey: {
    challenge: b64u.dec(opts.challenge), rp: opts.rp,
    user: { id: b64u.dec(opts.user.id), name: opts.user.name, displayName: opts.user.displayName },
    pubKeyCredParams: opts.pubKeyCredParams, authenticatorSelection: opts.authenticatorSelection,
    attestation: "none", timeout: opts.timeout,
    excludeCredentials: opts.excludeCredentials.map((c) => ({ type: c.type, id: b64u.dec(c.id) })) } });
  return api("POST", "/v1/passkeys/register/finish", { credential_id: b64u.enc(cred.rawId),
    client_data_json: b64u.enc(cred.response.clientDataJSON), attestation_object: b64u.enc(cred.response.attestationObject) });
}

// ---------------------------------------------------------------- shell

const VIEWS = { tasks: ["Tasks", tasksView], board: ["Board", () => boardView()], projects: ["Projects", () => projectsView()], machines: ["Machines", machinesView], agents: ["Agents", agentsView],
  routing: ["Routing", routingView], costs: ["Costs", costsView], team: ["Team", () => teamView()], settings: ["Settings", settingsView] };
const KEYS = { t: "tasks", b: "board", p: "projects", m: "machines", a: "agents", r: "routing", c: "costs", e: "team", s: "settings" };
const LOWEST = { routing: 2, costs: 2 };  // the hub refuses these to lower roles; the tabs just stay out of the way
const views = () => Object.entries(VIEWS).filter(([key]) => rank() >= (LOWEST[key] || 0));

function route() {
  const [name, arg] = (location.hash.slice(2) || "tasks").split("/");
  return { name: name === "task" || name === "project" ? name : views().some(([key]) => key === name) ? name : "tasks", arg };
}
function nav() {
  const { name } = route();
  document.getElementById("nav").replaceChildren(...views().map(([key, [label]]) =>
    el("a", { href: `#/${key}`, class: key === name || (name === "task" && key === "tasks") || (name === "project" && key === "projects") ? "on" : null },
      label, key === "tasks" && cache.waiting ? el("span", { class: "count", title: "Needs approval" }, text(cache.waiting)) : null)));
}

// ---------------------------------------------------------------- command palette (Ctrl/Cmd+K, after t3code)

function commands() {
  const go = (hash) => () => { location.hash = hash; };
  const list = [
    ["New task", "n", openComposer],
    ...views().map(([key, [label]]) => [`Go to ${label}`, `g ${Object.keys(KEYS).find((k) => KEYS[k] === key)}`, go(`#/${key}`)]),
    ["Notifications", "", openNotifications],
    ["Add a machine", "", openAddMachine],
    ["Connect a phone", "", openConnectPhone],
    ["Toggle dark mode", "", toggleTheme],
  ];
  for (const t of cache.tasks.slice(0, 40)) {
    list.push([`${t.task.objective}`, t.status.replace("_", " "), go(`#/task/${encodeURIComponent(t.task_id)}`)]);
  }
  return list;
}
function openPalette() {
  const input = el("input", { type: "search", placeholder: "Type a command or search tasks", "aria-label": "Command" });
  const list = el("ul", { class: "palette-list", role: "listbox" });
  let picked = 0, shown = [];
  const draw = () => {
    const q = input.value.toLowerCase().trim();
    shown = commands().filter(([label]) => !q || label.toLowerCase().includes(q)).slice(0, 12);
    picked = Math.min(picked, Math.max(shown.length - 1, 0));
    list.replaceChildren(...shown.map(([label, hint, fn], i) => el("li", { class: i === picked ? "on" : null, role: "option",
      onclick: () => { closeOverlay(); fn(); } }, el("span", {}, label), hint ? el("kbd", {}, hint) : null)),
    ...(shown.length ? [] : [el("li", { class: "muted" }, "Nothing matches")]));
  };
  input.addEventListener("input", () => { picked = 0; draw(); });
  input.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") { e.preventDefault(); picked = Math.min(picked + 1, shown.length - 1); draw(); }
    if (e.key === "ArrowUp") { e.preventDefault(); picked = Math.max(picked - 1, 0); draw(); }
    if (e.key === "Enter" && shown[picked]) { e.preventDefault(); const fn = shown[picked][2]; closeOverlay(); fn(); }
  });
  overlay.replaceChildren(el("div", { class: "scrim", onclick: closeOverlay }),
    el("div", { class: "palette", role: "dialog", "aria-label": "Command palette" }, input, list,
      el("div", { class: "palette-foot muted" }, "↑↓ to move · Enter to run · Esc to close · n new task · g then a letter to jump")));
  draw();
  input.focus();
}
function toggleTheme() {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  localStorage.setItem("relay.theme", next);
}

let rendering = false;
async function render() {
  if (rendering) return;
  rendering = true;
  const { name, arg } = route();
  nav();
  try {
    const id = decodeURIComponent(arg || "");
    const nodes = name === "task" ? await taskView(id) : name === "project" ? await projectView(id) : await VIEWS[name][1]();
    view.replaceChildren(...nodes.filter(Boolean));
  } catch (e) {
    view.replaceChildren(el("div", { class: "empty" }, el("strong", {}, "Could not load this page"), e.message));
  } finally {
    rendering = false;
  }
}

// Refresh live pages every 5 seconds, but never while you are typing or a drawer is open.
function idle() {
  const a = document.activeElement;
  return !overlay.childElementCount && !(a && ["INPUT", "TEXTAREA", "SELECT"].includes(a.tagName))
    && !document.querySelector("details[open][data-user]") && ![...document.querySelectorAll("textarea")].some((t) => t.value) && document.visibilityState === "visible";
}
// A section you opened yourself pauses auto-refresh, so it does not snap shut under you.
document.addEventListener("click", (e) => {
  const summary = e.target.closest && e.target.closest("summary");
  if (summary && summary.parentElement) summary.parentElement.dataset.user = "1";
});
// Live updates (relay.live): task pages re-render when the hub says a task changed. While the
// stream is down they fall back to polling; machines and agents always poll for heartbeats.
let live = false, liveTimer = 0;
function liveRender(taskId) {
  const { name, arg } = route();
  if (!(name === "tasks" || name === "board" || (name === "task" && arg === taskId))) return;
  clearTimeout(liveTimer);
  liveTimer = setTimeout(() => { if (idle()) render(); }, 150);
}
function connectLive() {
  if (typeof EventSource === "undefined") return;
  const source = new EventSource("/v1/stream");
  source.addEventListener("hello", () => { live = true; });
  source.addEventListener("task", (e) => {
    let data = null;
    try { data = JSON.parse(e.data); } catch { return; }
    if (data && typeof data.task_id === "string") liveRender(data.task_id);
  });
  source.addEventListener("notifications", (e) => {
    try { cache.unread = Number(JSON.parse(e.data).unread) || 0; } catch { return; }
    drawWho();
  });
  source.addEventListener("error", () => { live = false; });  // EventSource retries by itself
}
setInterval(() => {
  const name = route().name;
  const polled = live ? ["machines", "agents"] : ["tasks", "board", "task", "machines", "agents"];
  if (polled.includes(name) && idle()) render();
}, 5000);
let pendingG = 0;
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && overlay.childElementCount) { closeOverlay(); return; }
  if (e.key.toLowerCase() === "k" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); openPalette(); return; }
  if (!idle() || e.metaKey || e.ctrlKey || e.altKey) return;
  if (pendingG && Date.now() - pendingG < 1200) {
    const key = KEYS[e.key];
    pendingG = 0;
    if (key && views().some(([k]) => k === key)) { e.preventDefault(); location.hash = `#/${key}`; }
    return;
  }
  if (e.key === "g") { pendingG = Date.now(); return; }
  if (e.key === "n") { e.preventDefault(); openComposer(); }
  if (e.key === "/" || e.key === "?") { e.preventDefault(); openPalette(); }
});

async function start() {
  try {
    session = await api("GET", "/dashboard/session");
    csrf = session.csrf_token;
    await loadTeam();
    drawWho();
  } catch (e) {
    view.replaceChildren(el("div", { class: "login card" }, el("div", { class: "card-body" },
      el("h1", {}, "Sign in to Agent Relay"),
      el("button", { type: "button", class: "primary", onclick: act("Sign in", signInWithPasskey, () => location.reload()) }, "Sign in with a passkey"),
      el("p", { class: "muted" }, "New here? Ask an owner or maintainer for an invite link. No passkey yet and this is your own hub? Run this on the hub machine and open the link it prints. Each link works once, for 5 minutes."),
      el("code", {}, "python -m relay dashboard"))));
    return;
  }
  window.addEventListener("hashchange", () => { closeOverlay(); render(); });
  connectLive();
  render();
}
