// Agent Relay dashboard. Vanilla JS, no build step. All hub data is rendered with textContent.
"use strict";
let csrf = null;
const view = document.getElementById("view");
const banner = document.getElementById("banner");

function el(tag, attrs, ...kids) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v);
  }
  for (const kid of kids.flat()) {
    if (kid === null || kid === undefined || kid === false) continue;
    node.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return node;
}
const text = (v) => (v === null || v === undefined ? "" : typeof v === "object" ? JSON.stringify(v) : String(v));
const say = (msg, cls) => { banner.textContent = msg || ""; banner.className = cls || ""; };

async function api(method, path, body) {
  const headers = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (method !== "GET") headers["X-CSRF-Token"] = csrf || "";
  const res = await fetch(path, { method, headers, credentials: "same-origin",
    body: body === undefined ? undefined : JSON.stringify(body) });
  let data = null;
  try { data = await res.json(); } catch (e) { /* not JSON */ }
  if (!res.ok) {
    const detail = data && data.detail !== undefined ? text(data.detail) : res.statusText;
    const err = new Error(res.status === 404 ? `Not available on this hub (404): ${path}` : `${res.status}: ${detail}`);
    err.status = res.status;
    throw err;
  }
  return data;
}

// Run an action, report the outcome, then refresh the current view.
function act(label, fn) {
  return async () => {
    try { await fn(); say(`${label}: done`, "ok"); } catch (e) { say(`${label}: ${e.message}`, "bad"); return; }
    render();
  };
}
const button = (label, fn) => el("button", { type: "button", onclick: act(label, fn) }, label);
function section(title, ...kids) { return el("section", {}, el("h2", {}, title), ...kids); }
function table(head, rows) {
  return el("table", {}, el("thead", {}, el("tr", {}, head.map((h) => el("th", {}, h)))),
    el("tbody", {}, rows.map((r) => el("tr", {}, r.map((c) => el("td", {}, c))))));
}
const when = (v) => (typeof v === "number" ? new Date(v * 1000).toISOString() : text(v));

function tag(status) {
  const cls = ["queued", "running", "complete", "review"].includes(status) ? "ok"
    : ["failed", "cancelled", "uncertain"].includes(status) ? "bad" : "warn";
  return el("span", { class: `tag ${cls}` }, status);
}

function stopState(read) {
  const stop = read.stop;
  if (!stop) return null;
  return el("span", { class: "tag " + (stop.state === "confirmed" ? "bad" : "warn") }, `stop ${stop.state}`);
}

function planSummary(read) {
  const plan = read.plan || {};
  return plan.worker_id ? `${plan.worker_id}/${plan.adapter}` : "no assignment";
}

// Views ------------------------------------------------------------------

async function tasksView() {
  const tasks = await api("GET", "/v1/dashboard/tasks");
  const approvals = await api("GET", "/v1/approvals").catch(() => []);
  const rows = tasks.map((t) => [
    el("a", { href: `#/task/${encodeURIComponent(t.task_id)}` }, t.task_id.slice(0, 10)),
    t.task.project, t.task.objective, [tag(t.status), " ", stopState(t)],
    planSummary(t) + (t.plan.reason ? ` (${t.plan.reason})` : ""),
    t.plan.exclusions ? text(t.plan.exclusions) : "",
    t.status === "awaiting_approval" ? approvalButtons(t) : "",
    t.task.requires_approval ? text(t.task.requires_approval) : "",
    t.steps ? t.steps.map((s) => `${s.step_id}: ${s.status}`).join(", ")
      : (t.step_id ? `step ${t.step_id} of ${t.parent_task_id.slice(0, 10)}` + (t.waiting ? ` (${t.waiting})` : "")
        : (t.children ? text(t.children) : (t.pipeline_steps ? text(t.pipeline_steps) : ""))),
  ]);
  const pending = approvals.filter((a) => a.state === "pending");
  return [
    section("Pending phone approvals", pending.length
      ? table(["Request", "Task", "Expires"], pending.map((a) => [
        el("a", { href: `/dashboard/approve/${a.request_id}` }, a.request_id.slice(0, 10)), a.task_id.slice(0, 10), when(a.expires_at)]))
      : el("p", {}, "None.")),
    section("Tasks", table(["Task", "Project", "Objective", "Status", "Assignment", "Exclusions", "Approval", "Requires", "Pipeline"], rows)),
  ];
}

function approvalButtons(t) {
  const decide = (decision) => () => api("POST", `/v1/tasks/${t.task_id}/decisions`, { digest: t.digest, decision });
  return [button("approve", decide("approve")), button("reject", decide("reject")), button("cancel", decide("cancel"))];
}

function diffView(content) {
  const pre = el("pre", { class: "diff" });
  for (const line of content.split("\n")) {
    const cls = line.startsWith("@@") ? "hunk" : line.startsWith("+") ? "add" : line.startsWith("-") ? "del" : "";
    pre.append(el("div", { class: cls }, line || " "));
  }
  return pre;
}

async function taskView(id) {
  const read = await api("GET", `/v1/tasks/${encodeURIComponent(id)}/plan`);
  const out = [
    el("p", {}, el("a", { href: "#/tasks" }, "All tasks")),
    section(`Task ${id}`, el("p", {}, tag(read.status), " ", stopState(read), ` digest ${read.digest}, version ${read.version}`),
      read.status === "awaiting_approval" ? el("p", {}, approvalButtons(read)) : null,
      ["queued", "running", "awaiting_approval"].includes(read.status) ? el("p", {},
        button("stop", () => api("POST", `/v1/tasks/${id}/stop`, { digest: read.digest }))) : null),
    section("Envelope", el("pre", {}, JSON.stringify(read.task, null, 2))),
    section("Plan and rationale", el("pre", {}, JSON.stringify(read.plan, null, 2))),
    read.cost || read.spend ? section("Cost", el("pre", {}, JSON.stringify(read.cost || read.spend, null, 2))) : null,
    el("p", {}, read.task.limits?.subscription_invocations ? "One subscription invocation · no USD cap" : `Cost limit: ${text((read.task.limits || {}).max_cost_usd)} USD`),
  ];
  if (read.eligible) {
    out.push(section("Eligible pairs (manual assignment)", table(["Worker", "Adapter", "Reason", ""],
      read.eligible.map((p) => [p.worker_id, p.adapter, p.reason,
        button("assign", () => api("POST", `/v1/tasks/${id}/assign`, { worker_id: p.worker_id, adapter: p.adapter, digest: read.digest }))]))));
  }
  if (read.steering && read.steering.length) {
    const decide = (s, decision) => button(decision, () =>
      api("POST", `/v1/tasks/${id}/steering/${s.steering_message_id}/decisions`, { decision }));
    out.push(section("Steering", table(["Message", "State", ""], read.steering.map((s) => [s.message, s.state,
      s.state === "awaiting_approval" ? el("span", {}, decide(s, "approve"), decide(s, "reject")) : ""]))));
  }
  const input = el("input", { type: "text", maxlength: "500", "aria-label": "Steering message" });
  if (read.status === "running") {
    out.push(el("p", {}, input, button("steer", () => api("POST", `/v1/tasks/${id}/steer`, { message: input.value }))));
  }
  out.push(section("Events", table(["#", "Type", "Detail"], (read.events || []).map((e, i) => [i, e.type, text(e)]))));
  const holder = el("div", {}, "Loading artifacts...");
  out.push(section("Artifacts", holder));
  const traceHolder = el("div", {}, "Loading trace...");
  out.push(section("Trace", traceHolder));
  loadArtifacts(id, holder);
  api("GET", `/v1/tasks/${encodeURIComponent(id)}/trace`).then(
    (trace) => traceHolder.replaceChildren(table(["Span", "Start", "End", "Worker"],
      (trace.spans || trace).map((s) => [s.name, text(s.start), text(s.end), s.worker_id || ""]))),
    (e) => traceHolder.replaceChildren(el("p", { class: "warn" }, e.message)));
  return out;
}

async function loadArtifacts(id, holder) {
  try {
    const list = await api("GET", `/v1/tasks/${encodeURIComponent(id)}/artifacts`);
    const blocks = [];
    for (const a of list) {
      const full = await api("GET", `/v1/tasks/${encodeURIComponent(id)}/artifacts/${encodeURIComponent(a.digest)}`);
      blocks.push(el("h3", {}, `${a.kind} ${a.digest} (${a.bytes} bytes)`),
        a.kind === "patch" ? diffView(full.content) : el("pre", {}, full.content));
    }
    holder.replaceChildren(...(blocks.length ? blocks : [el("p", {}, "None.")]));
  } catch (e) { holder.replaceChildren(el("p", { class: "warn" }, e.message)); }
}

async function devicesView() {
  const data = await api("GET", "/v1/devices");
  const devices = Array.isArray(data) ? data : data.devices || [];
  return [
    section("Devices", table(["Worker", "State", "Last heartbeat", "Adapters", "Account alias", "Certificate expires", ""],
      devices.map((d) => [d.worker_id, d.state, when(d.last_seen),
        (d.adapters || []).map((a) => `${a.adapter}:${a.state}`).join(", "),
        d.account_alias || text((d.adapters || []).map((a) => a.account_alias).filter(Boolean)),
        when(d.cert_expires_at),
        d.state !== "revoked" ? button("revoke", () => confirmRevoke(d.worker_id)) : "revoked"]))),
    section("Pending enrollments", table(["Enrollment", "Worker", "Fingerprint", "Status"],
      (data.enrollments || []).map((e) => [e.enrollment_id, e.worker_id, e.device_fingerprint, e.status]))),
  ];
}
async function confirmRevoke(workerId) {
  if (!window.confirm(`Revoke ${workerId}? Its certificates stop working at once.`)) throw new Error("cancelled");
  return api("POST", `/v1/devices/${encodeURIComponent(workerId)}/revoke`);
}

async function costsView() {
  const out = [];
  for (const group of ["project", "adapter", "account_alias", "task"]) {
    try {
      const rows = await api("GET", `/v1/costs?group_by=${group}`);
      out.push(section(`Costs by ${group}`, table([group, "Measured USD", "Estimated USD", "Unknown", "Tasks"],
        rows.map((r) => [r.key, r.measured_usd, r.estimated_usd, r.unknown_count, r.tasks]))));
    } catch (e) { out.push(section(`Costs by ${group}`, el("p", { class: "warn" }, e.message))); }
  }
  return out;
}

async function controlView() {
  let state;
  try { state = await api("GET", "/v1/control"); } catch (e) { return [section("Control", el("p", { class: "warn" }, e.message))]; }
  return [section("Control", el("p", {}, state.paused ? "Dispatch is PAUSED. Running jobs continue unless stopped." : "Dispatch is running."),
    button(state.paused ? "resume" : "pause", () => api("POST", "/v1/control/pause", { paused: !state.paused })))];
}

// Passkeys ----------------------------------------------------------------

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

async function passkeysView() {
  const info = await api("GET", "/v1/passkeys");
  return [section("Passkeys", el("p", {}, info.configured ? `${info.credential_ids.length} registered.` : "Not configured: start serve with --rp-id and --origin."),
    info.configured ? button("register a passkey", registerPasskey) : null)];
}

// Shell -------------------------------------------------------------------

const VIEWS = { tasks: tasksView, devices: devicesView, costs: costsView, control: controlView, passkeys: passkeysView };

async function render() {
  const [name, arg] = (location.hash.slice(2) || "tasks").split("/");
  const nav = document.getElementById("nav");
  nav.replaceChildren(...Object.keys(VIEWS).map((n) => el("a", { href: `#/${n}`, class: n === name || (name === "task" && n === "tasks") ? "on" : "" }, n)));
  try {
    const nodes = name === "task" ? await taskView(decodeURIComponent(arg || "")) : await (VIEWS[name] || tasksView)();
    view.replaceChildren(...nodes.filter(Boolean));
  } catch (e) {
    view.replaceChildren(el("p", { class: "bad" }, e.message));
  }
}

async function start() {
  try {
    const session = await api("GET", "/dashboard/session");
    csrf = session.csrf_token;
    document.getElementById("whoami").textContent = `session until ${when(session.expires)}`;
  } catch (e) {
    view.replaceChildren(el("p", {}, "No dashboard session. Run `python -m relay dashboard` and open the login link it prints."));
    return;
  }
  window.addEventListener("hashchange", render);
  render();
}
start();
