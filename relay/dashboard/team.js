// The team side of the console: board, projects, people, device sharing and notifications.
// Loaded after app.js and uses its helpers. What a member may do is decided by the hub; the checks
// here only leave out buttons that would be refused.
"use strict";

const ROLE_RANK = { viewer: 0, member: 1, maintainer: 2, owner: 3 };
const me = () => (session && session.member) || { member_id: "", role: "viewer", name: "", handle: "" };
const rank = () => ROLE_RANK[me().role] || 0;
const people = () => (cache.team ? cache.team.members : []);
const person = (id) => people().find((p) => p.member_id === id);
const nameOf = (id) => (id ? (person(id) || { name: "a former member" }).name : "nobody");
const isTeam = () => people().length > 1;
const projectOf = (name) => cache.projects.find((p) => p.project === name);
const maintains = (project) => rank() >= 2 || (projectOf(project) || {}).my_role === "maintainer";
const mayAct = (t) => rank() >= 1 && (t.board.claimed_by === me().member_id || maintains(t.task.project));
const mayApprove = (t) => (t.task.classification === "restricted" ? maintains(t.task.project) : mayAct(t))
  && !(t.board.approvals || []).includes(me().member_id);
const mayReview = (t) => rank() >= 1 && t.status === "review" && !t.board.outcome
  && (maintains(t.task.project) || (t.board.reviewer || t.board.claimed_by) === me().member_id);

async function loadTeam() {
  [cache.team, cache.projects] = await Promise.all([api("GET", "/v1/team"), api("GET", "/v1/projects")]);
  cache.unread = cache.team.unread;
}
const initials = (name) => text(name).split(/\s+/).map((w) => w[0] || "").join("").slice(0, 2).toUpperCase();
function face(id) {
  return id ? el("span", { class: "avatar small", title: nameOf(id) }, initials(nameOf(id))) : null;
}
function drawWho() {
  document.getElementById("whoami").replaceChildren(
    el("button", { type: "button", class: "kbar", onclick: openPalette, title: "Command palette" }, "Search…",
      el("kbd", {}, /Mac/.test(navigator.platform) ? "⌘K" : "Ctrl K")),
    el("button", { type: "button", class: "ghost bell", onclick: openNotifications, "aria-label": `Notifications, ${cache.unread} unread` },
      "Alerts", cache.unread ? el("span", { class: "count" }, text(cache.unread)) : null),
    el("span", { class: "avatar", title: `${me().name} · ${me().role} · signed in until ${new Date(epochOf(session.expires)).toLocaleTimeString()}` },
      initials(me().name)));
}

function drawer(title, body, ...foot) {
  overlay.replaceChildren(el("div", { class: "scrim", onclick: closeOverlay }),
    el("aside", { class: "drawer", role: "dialog", "aria-label": title },
      el("div", { class: "drawer-head" }, el("h2", {}, title), el("span", { class: "spacer" }),
        el("button", { type: "button", class: "ghost", onclick: closeOverlay, "aria-label": "Close" }, "✕")),
      el("div", { class: "drawer-body" }, body),
      foot.length ? el("div", { class: "drawer-foot" }, foot) : null));
}
const labelled = (label, control, hint) => el("label", { class: "field" }, el("span", {}, label), control, hint ? el("small", {}, hint) : null);
const picker = (options, value, onchange) => el("select", { onchange: onchange ? (e) => onchange(e.target.value, e) : null },
  options.map(([v, label]) => el("option", { value: v, selected: v === value }, label)));
const money = (value, label) => el("input", { type: "number", min: "0", step: "1", value: value === null || value === undefined ? "" : value,
  placeholder: "no limit", "aria-label": label, class: "money" });
const amount = (input) => (input.value.trim() === "" ? null : Number(input.value));
const saveAct = (label, fn) => act(label, async () => { const r = await fn(); await loadTeam(); return r; });
const saveButton = (label, fn, cls) => el("button", { type: "button", class: cls || "small", onclick: saveAct(label, fn) }, label);

// ---------------------------------------------------------------- board

const STAGES = [["inbox", "Inbox"], ["claimed", "Claimed"], ["planned", "Needs approval"], ["approved", "Approved"],
  ["running", "Running"], ["review", "Review"], ["done", "Done"]];

function holderLine(t) {
  if (!isTeam()) return null;
  return el("div", { class: "secondary" }, t.board.claimed_by ? nameOf(t.board.claimed_by) : "Unclaimed");
}
const claimButton = (t) => (rank() >= 1 && !t.board.claimed_by && t.board.stage === "inbox"
  ? button("Claim", () => api("POST", `/v1/tasks/${t.task_id}/claim`), "small primary") : null);

async function boardView() {
  const [tasks] = await Promise.all([api("GET", "/v1/dashboard/tasks"), loadTeam()]);
  cache.tasks = tasks;
  const mine = ui.boardMine || false, project = ui.boardProject || "";
  const shown = tasks.filter((t) => !t.step_id && (!project || t.task.project === project)
    && (!mine || [t.board.claimed_by, t.board.reviewer].includes(me().member_id) || t.board.stage === "inbox"));
  const names = [...new Set(tasks.map((t) => t.task.project))].sort();
  return [
    pageHead("Board", "Who is working on what. Claim a task from the inbox so nobody else starts the same thing.",
      rank() >= 1 ? el("button", { type: "button", class: "primary", onclick: () => openComposer() }, "＋ New task") : null),
    el("div", { class: "toolbar" },
      picker([["", "All projects"], ...names.map((n) => [n, n])], project, (v) => { ui.boardProject = v; document.activeElement.blur(); render(); }),
      segmented([[false, "Everyone"], [true, "Mine and inbox"]], mine, (v) => { ui.boardMine = v; render(); })),
    el("div", { class: "board" }, STAGES.map(([key, label]) => {
      const cards = shown.filter((t) => t.board.stage === key);
      return el("section", { class: "column", "aria-label": label },
        el("h2", {}, label, el("span", { class: "muted" }, ` ${cards.length}`)),
        cards.slice(0, key === "done" ? 10 : 50).map(boardCard),
        cards.length ? null : el("p", { class: "muted hint" }, "Nothing here"));
    })),
  ];
}
function boardCard(t) {
  return el("div", { class: "tile" },
    el("a", { class: "tile-title", href: `#/task/${encodeURIComponent(t.task_id)}` }, t.task.objective),
    el("div", { class: "tile-foot" }, chip(t.task.project), t.task.classification === "standard" ? null : chip(t.task.classification.replace("_", " "), "warn"),
      el("span", { class: "spacer" }), claimButton(t) || face(t.board.stage === "review" ? t.board.reviewer || t.board.claimed_by : t.board.claimed_by)),
    t.waiting ? el("p", { class: "muted hint" }, t.waiting) : null);
}

// ---------------------------------------------------------------- on a task

const workersOn = (project, classification) => people().filter((p) => {
  if (ROLE_RANK[p.role] >= 2) return true;
  const known = projectOf(project);
  if (p.role === "viewer" || !known) return false;
  // Only maintainers are told who has access. Everyone else gets the full list and the hub decides.
  if (!known.access) return true;
  return ["member", "maintainer"].includes(known.access[p.member_id]) || (known.visibility === "org" && classification === "standard");
});

async function taskTeamCards(read) {
  await loadTeam();
  const id = read.task_id, t = read.task, b = read.board, base = `/v1/tasks/${id}`;
  const over = ["complete", "failed", "cancelled"].includes(read.status) || b.outcome;
  const busy = ["running", "uncertain"].includes(read.status);
  const actions = [];
  if (claimButton(read)) actions.push(button("Claim", () => api("POST", `${base}/claim`), "primary"));
  if (mayAct(read) && !over && !busy && b.claimed_by) {
    if (isTeam()) actions.push(el("button", { type: "button", onclick: () => openHandoff(read) }, "Hand over"));
    if (read.status !== "review") actions.push(button("Back to inbox", () => api("POST", `${base}/release`), "ghost"));
  }
  if (mayAct(read) && ["queued", "awaiting_approval"].includes(read.status) && read.plan.worker_id && t.mode !== "manual") {
    actions.push(el("button", { type: "button", onclick: () => openWorkers(read) }, "Change agent"));
  }

  const candidates = workersOn(t.project, t.classification);
  const reviewer = mayAct(read) && !b.outcome && isTeam()
    ? picker([["", "Whoever claimed it"], ...candidates.map((p) => [p.member_id, p.name])], b.reviewer || "",
      (v, e) => { e.target.blur(); act("Reviewer", () => api("PUT", `${base}/reviewer`, { member_id: v || null }))(); })
    : nameOf(b.reviewer || b.claimed_by);
  const peopleCard = isTeam() ? card("People", null, null, el("div", { class: "card-body" }, el("dl", { class: "kv" },
    el("dt", {}, "Created by"), el("dd", {}, nameOf(b.created_by)),
    el("dt", {}, "Claimed by"), el("dd", {}, b.claimed_by ? nameOf(b.claimed_by) : "Nobody yet"),
    el("dt", {}, "Reviewer"), el("dd", {}, reviewer),
    b.approvals && b.approvals.length ? [el("dt", {}, "Approved so far"), el("dd", {}, b.approvals.map(nameOf).join(", "), el("div", { class: "muted" }, "One more person has to approve."))] : null,
    read.approved_by ? [el("dt", {}, "Approved by"), el("dd", {}, read.approved_by.startsWith("policy:") ? "A standing policy" : read.approved_by.split(",").map(nameOf).join(", "))] : null))) : null;

  let review = null;
  if (b.outcome) {
    review = card(b.outcome === "accepted" ? "Accepted" : "Changes asked for", `By ${nameOf(b.outcome_by)}`, null, el("div", { class: "card-body" },
      b.note ? el("p", { class: "prose" }, b.note) : el("p", { class: "muted" }, "No note."),
      b.follow_up ? el("a", { class: "link", href: `#/task/${encodeURIComponent(b.follow_up)}` }, "Open the follow-up task") : null));
  } else if (mayReview(read)) {
    const note = el("textarea", { rows: "3", maxlength: "1200", placeholder: "What was done and what the next person should know. Or what should change.", "aria-label": "Review note" });
    const send = (outcome) => async () => { const r = await api("POST", `${base}/review`, { outcome, note: note.value }); note.value = ""; return r; };
    review = card("Your review", "Check the patch below, then decide", null, el("div", { class: "card-body" }, note,
      el("p", { class: "muted" }, `If you accept, this note joins the shared context of ${t.project}, so later agents and teammates see it.`),
      el("div", { class: "toolbar" }, button("Accept", send("accepted"), "primary"), button("Ask for changes", send("changes")))));
  }

  const notes = read.plan.context || [];
  const contextCard = notes.length ? card("What the agent is told", `Shared notes from ${t.project}, part of the plan you approve`, null,
    el("ul", { class: "notes" }, notes.map((n) => el("li", {}, chip(n.kind), el("span", { class: "prose" }, n.text))))) : null;

  const list = await api("GET", `${base}/comments`).catch(() => []);
  const input = el("textarea", { rows: "2", maxlength: "4000", placeholder: isTeam() ? "Write a comment. @handle notifies someone." : "Write a note", "aria-label": "Comment" });
  const comments = card("Comments", null, null, el("div", { class: "card-body" },
    list.length ? el("ul", { class: "timeline" }, list.map((c) => el("li", {}, face(c.member_id), el("div", {},
      el("div", {}, el("strong", {}, nameOf(c.member_id)), " ", c.kind === "handoff" ? chip("handed over") : null, el("span", { class: "muted" }, ago(c.created))),
      el("div", { class: "prose" }, c.body))))) : null,
    rank() >= 1 ? [input, el("div", { class: "toolbar after" }, button("Comment", async () => {
      if (!input.value.trim()) throw new Error("Write something first");
      await api("POST", `${base}/comments`, { body: input.value }); input.value = "";
    }))] : null));
  return { actions, people: peopleCard, review, context: contextCard, comments };
}

function openHandoff(read) {
  const options = workersOn(read.task.project, read.task.classification).filter((p) => p.member_id !== read.board.claimed_by);
  const to = picker(options.map((p) => [p.member_id, p.name]), options.length ? options[0].member_id : "");
  const note = el("textarea", { rows: "5", maxlength: "2000", placeholder: "Where it stands, what you tried, what is left" });
  drawer("Hand over this task", options.length ? [labelled("To", to), labelled("Note", note, "The next person sees this, and so does the agent they run. The plan needs a new approval.")]
    : el("p", { class: "muted" }, "Nobody else can work on this project yet. Give someone access under Projects."),
  options.length ? el("button", { type: "button", class: "primary", onclick: act("Hand over", async () => {
    if (!note.value.trim()) throw new Error("Write a short note for the next person");
    return api("POST", `/v1/tasks/${read.task_id}/handoff`, { to: to.value, note: note.value });
  }, () => { closeOverlay(); render(); }) }, "Hand over") : null);
}

async function openWorkers(read) {
  const found = await api("GET", `/v1/tasks/${read.task_id}/workers`).catch((e) => ({ pairs: [], reason: e.message }));
  drawer("Change agent", [el("p", { class: "muted" }, "These can take the task right now. Changing it makes a new plan, which needs approval."),
    table(["Agent", "Machine", ""], found.pairs.map((p) => [p.adapter, p.worker_id,
      p.worker_id === read.plan.worker_id && p.adapter === read.plan.adapter ? chip("current") : el("button", { type: "button", class: "small primary",
        onclick: act("Change agent", () => api("POST", `/v1/tasks/${read.task_id}/worker`, { worker_id: p.worker_id, adapter: p.adapter, digest: read.digest }),
          () => { closeOverlay(); render(); }) }, "Use this")]), null, "Nothing else is available", found.reason || "")]);
}

// ---------------------------------------------------------------- projects and shared context

async function projectsView() {
  await loadTeam();
  return [
    pageHead("Projects", "Each project has its own people, budget and shared context."),
    card(null, null, null, table(["Project", "Who can see it", "Your role", "Spent today"], cache.projects.map((p) => [
      el("span", { class: "primary" }, p.project), p.visibility === "org" ? "Everyone in the org" : "People you add",
      p.my_role, `${usd(p.spent_today)}${p.daily_usd === null ? "" : ` of ${usd(p.daily_usd)}`}`]),
    (i) => { location.hash = `#/project/${encodeURIComponent(cache.projects[i].project)}`; },
    "No projects yet", "A project appears when a machine serves it or a task names it.")),
  ];
}

async function projectView(name) {
  await loadTeam();
  const base = `/v1/projects/${encodeURIComponent(name)}`;
  const p = projectOf(name);
  if (!p) throw new Error("No such project, or you have no access to it");
  const [entries, history] = await Promise.all([api("GET", `${base}/context`), api("GET", `${base}/history`)]);
  const leads = p.my_role === "maintainer";
  const works = leads || p.my_role === "member";

  const kind = picker([...(leads ? [["decision", "Decision"], ["convention", "Convention"]] : []), ["note", "Note"]], leads ? "decision" : "note");
  const data = picker([["standard", "Standard"], ...(p.restricted ? [["restricted", "Restricted"], ["local_only", "Local only"]] : [])], "standard");
  const body = el("textarea", { rows: "3", maxlength: "2000", placeholder: "e.g. All dates are stored in UTC", "aria-label": "New entry" });
  const contextCard = card("Shared context", "Agents and people on this project start from these. Newest decisions and conventions go first.", null,
    works ? el("div", { class: "card-body" }, body, el("div", { class: "toolbar after" }, kind, data,
      button("Add", async () => {
        if (!body.value.trim()) throw new Error("Write something first");
        await api("POST", `${base}/context`, { kind: kind.value, body: body.value, classification: data.value }); body.value = "";
      }, "primary"))) : null,
    entries.length ? el("ul", { class: "notes" }, entries.map((e) => el("li", {},
      chip(e.kind), e.classification === "standard" ? null : chip(e.classification.replace("_", " "), "warn"),
      el("div", { class: "grow" }, el("div", { class: "prose" }, e.body), el("div", { class: "muted" }, `${nameOf(e.author)} · ${ago(e.created)}`,
        e.task_id ? [" · ", el("a", { class: "link", href: `#/task/${encodeURIComponent(e.task_id)}` }, "from a task")] : null)),
      works && (leads || e.author === me().member_id) ? button("Remove", () => api("DELETE", `${base}/context/${e.entry_id}`), "small ghost") : null)))
      : el("div", { class: "empty" }, el("strong", {}, "Nothing shared yet"), "Add a decision, or accept a task with a note."));

  const historyCard = card("Task history", "Finished work, with the note its reviewer left", null, table(["Task", "Result", "Files", "By"], history.map((h) => [
    [el("div", { class: "primary" }, h.objective), h.board.note ? el("div", { class: "secondary" }, h.board.note) : null],
    status(h.board.outcome || h.status), h.artifacts.map((a) => chip(a.kind.replace("_", " "))), nameOf(h.board.claimed_by)]),
  (i) => { location.hash = `#/task/${encodeURIComponent(history[i].task_id)}`; }, "Nothing finished yet"));

  const side = [];
  if (leads) {
    const visibility = picker([["private", "Only people I add"], ["org", "Everyone in the org"]], p.visibility);
    const second = el("input", { type: "checkbox", checked: p.second_approver });
    const budget = money(p.daily_usd, "Daily budget in USD");
    side.push(card("Settings", null, null, el("div", { class: "card-body" },
      labelled("Who can see it", visibility, "Restricted work always needs access given below."),
      labelled("Daily budget (USD)", budget, "It can only lower the hub's own limit."),
      el("div", { class: "checks" }, el("label", {}, second, "Two people must approve restricted tasks")),
      el("div", { class: "toolbar after" }, saveButton("Save", () => api("PUT", `${base}/settings`,
        { visibility: visibility.value, second_approver: second.checked, daily_usd: amount(budget) }), "primary")))));
    side.push(card("Access", "Owners and maintainers of the org always have it", null, table(["Person", "Access"],
      people().filter((m) => ROLE_RANK[m.role] < 2).map((m) => [m.name, picker(
        [["", p.visibility === "org" ? "Standard work only" : "None"], ["viewer", "Can look"], ...(m.role === "viewer" ? [] : [["member", "Can work"], ["maintainer", "Maintainer"]])],
        (p.access || {})[m.member_id] || "",
        (v, e) => { e.target.blur(); saveAct("Access", () => api("PUT", `${base}/access/${m.member_id}`, { role: v || null }))(); })]),
      null, "Nobody to add yet", "Invite people under Team.")));
  }
  return [el("a", { class: "crumb", href: "#/projects" }, "‹ Projects"), pageHead(name),
    side.length ? el("div", { class: "grid2" }, el("div", {}, contextCard, historyCard), el("div", {}, side)) : [contextCard, historyCard]].flat();
}

// ---------------------------------------------------------------- people

async function teamView() {
  await loadTeam();
  const leads = rank() >= 2, owns = rank() === 3;
  const [log, shared] = await Promise.all([leads ? api("GET", "/v1/team/audit?limit=100") : [], api("GET", "/v1/team-sessions")]);
  const head = ["Person", "Role", "Daily budget", "Spent today", " "];
  const rows = people().map((m) => {
    const budget = money(m.daily_usd, `Daily budget for ${m.name}`);
    const change = (body) => () => api("PATCH", `/v1/team/members/${m.member_id}`, body());
    const lower = owns || ROLE_RANK[m.role] < rank();
    return [
      el("div", { class: "person" }, face(m.member_id), el("div", {}, el("div", { class: "primary" }, m.name), el("div", { class: "secondary" }, `@${m.handle}`))),
      owns && m.member_id !== "owner" ? picker(Object.keys(ROLE_RANK).map((r) => [r, r]), m.role,
        (v, e) => { e.target.blur(); saveAct("Role", change(() => ({ role: v })))(); }) : m.role,
      leads ? el("span", { class: "nowrap" }, budget, " ", saveButton("Save", change(() => ({ daily_usd: amount(budget) })))) : m.daily_usd === undefined ? "" : m.daily_usd === null ? "No limit" : usd(m.daily_usd),
      m.spent_today === undefined ? "" : usd(m.spent_today),
      el("div", { class: "right nowrap" },
        owns && m.member_id !== me().member_id ? el("button", { type: "button", class: "small", onclick: () => openSignInLink(m) }, "Sign-in link") : null, " ",
        leads && lower && m.member_id !== "owner" && m.member_id !== me().member_id ? saveButton("Remove", async () => {
          if (!window.confirm(`Remove ${m.name}? They are signed out, their machines are disconnected and their open tasks go back to the inbox.`)) throw new Error("cancelled");
          const running = shared.sessions.some((x) => x.handle === m.handle && RUNNING.includes(x.state));
          const stop = running && window.confirm(`${m.name} has sessions running on shared machines. Stop them too? Cancel lets them finish.`);
          return api("DELETE", `/v1/team/members/${m.member_id}${stop ? "?stop_sessions=true" : ""}`);
        }, "small danger") : null)];
  });
  return [
    pageHead("Team", "Viewers look. Members create, claim and run tasks. Maintainers also manage projects, people and budgets. Owners can do everything.",
      leads ? el("button", { type: "button", class: "primary", onclick: openInvite }, "＋ Invite") : null),
    card(null, null, null, table(head, rows)),
    leads && cache.team.invites.length ? card("Open invites", null, null, table(["For", "Role", "Projects", "Expires", " "], cache.team.invites.map((i) => [
      i.name, i.role, i.projects.length ? i.projects.map((x) => chip(x)) : "None yet", ago(i.expires),
      el("div", { class: "right" }, saveButton("Cancel", () => api("DELETE", `/v1/team/invites/${i.invite_id}`)))]))) : null,
    ...sessionCards(shared, leads),
    leads ? card("Audit log", "Who changed what. Entries cannot be edited or deleted.", null, table(["When", "Who", "What", "On"], log.map((l) => [
      el("span", { title: stamp(l.at) }, ago(l.at)), nameOf(l.actor), l.action.replace(".", ": ").replace("_", " "),
      l.action.startsWith("task.") ? el("a", { class: "link mono", href: `#/task/${encodeURIComponent(l.target)}` }, short(l.target))
        : person(l.target) ? nameOf(l.target) : l.target]))) : null,
  ];
}

// Sessions: Relay Code machines that members connected and shared (docs/team-sessions.md)

const RUNNING = ["queued", "working", "waiting"];
function sessionCards(shared, leads) {
  const connect = el("button", { type: "button", class: "small", onclick: openConnect }, "Connect Relay Code");
  const machines = card("Machines for sessions", "What each one is shared for is set in Relay Code on that machine, by its owner.", connect,
    table(["Machine", "Owner", "Shared for", " "], shared.machines.map((m) => [
      el("span", {}, el("span", { class: "primary" }, m.name), " ", m.online ? chip("connected", "ok") : chip("off")), m.owner,
      m.shares.length ? m.shares.map((s) => el("div", { class: "nowrap" }, `${s.project} · ${s.level} · up to ${s.max_sessions}`)) : "Not shared",
      el("div", { class: "right" }, m.mine || leads ? saveButton("Disconnect", async () => {
        if (!window.confirm(`Disconnect ${m.name}? The team can start nothing new on it.`)) throw new Error("cancelled");
        const stop = shared.sessions.some((x) => x.machine_id === m.machine_id && RUNNING.includes(x.state))
          && window.confirm("Stop the team sessions running on it too? Cancel lets them finish.");
        return api("DELETE", `/v1/team-sessions/machines/${m.machine_id}${stop ? "?stop=true" : ""}`);
      }, "small danger") : null)])));
  const sessions = card("Sessions", "In the projects you can see. Open one from your own Relay Code to watch it.", null,
    table(["Session", "Project", "Person", "Machine", "State", " "], shared.sessions.slice(0, 50).map((s) => [
      [el("div", { class: "primary" }, s.title), el("div", { class: "secondary" }, ago(s.started))], s.project, s.person, s.machine, status(s.state),
      el("div", { class: "right" }, RUNNING.includes(s.state) && (maintains(s.project) || (s.mine && rank() >= 1))
        ? saveButton("Stop", () => api("POST", `/v1/team-sessions/machines/${s.machine_id}/sessions/${encodeURIComponent(s.thread_id)}/stop`)) : null)]),
    null, "No sessions yet"));
  return shared.machines.length ? [machines, sessions] : [machines];
}
async function openConnect() {
  try {
    const { code } = await api("POST", "/v1/team-sessions/codes");
    drawer("Connect Relay Code", [
      el("p", {}, "In Relay Code, open Settings, then Teams, choose Join a team, and enter both. The code works once, for 10 minutes, and connects that machine as yours."),
      labelled("Address of this hub", el("input", { type: "text", readonly: true, value: window.location.origin })), localOnly(window.location.origin),
      labelled("Code", el("input", { type: "text", readonly: true, class: "mono", value: code })),
      el("p", { class: "muted" }, "Connecting shares nothing. You choose there what the team may use.")]);
  } catch (e) { say(e.message, "bad"); }
}

function linkBox(url) {
  const copy = el("button", { type: "button", class: "small" }, "Copy link");
  copy.addEventListener("click", () => navigator.clipboard.writeText(url).then(() => say("Link copied")));
  return el("div", { class: "preview" }, el("p", { class: "mono wrap" }, url), copy);
}
const localOnly = (url) => (/^http:\/\/(127\.0\.0\.1|localhost)/.test(url)
  ? el("p", { class: "warn-text" }, "This link only opens on the hub machine. Start the hub with --origin and --rp-id set to an address your team can reach.") : null);

function openInvite() {
  const name = el("input", { type: "text", maxlength: "60", placeholder: "Asha" });
  const role = picker(Object.keys(ROLE_RANK).filter((r) => rank() === 3 || ROLE_RANK[r] < rank()).map((r) => [r, r]), "member");
  const boxes = cache.projects.map((p) => el("input", { type: "checkbox", value: p.project }));
  const out = el("div");
  drawer("Invite someone", [labelled("Name", name), labelled("Role", role),
    el("div", { class: "field" }, el("strong", {}, "Projects they can work on"),
      boxes.length ? el("div", { class: "checks" }, boxes.map((b) => el("label", {}, b, b.value))) : el("p", { class: "muted" }, "None yet. You can add them later.")), out],
  el("button", { type: "button", onclick: () => { closeOverlay(); render(); } }, "Close"),
  el("button", { type: "button", class: "primary", onclick: act("Invite", async () => {
    if (!name.value.trim()) throw new Error("Who is it for?");
    return api("POST", "/v1/team/invites", { name: name.value.trim(), role: role.value, projects: boxes.filter((b) => b.checked).map((b) => b.value) });
  }, (r) => out.replaceChildren(el("p", {}, `Send this to ${r.name}. It works once, for 7 days.`), linkBox(r.url), localOnly(r.url) || "")) }, "Create link"));
}
async function openSignInLink(m) {
  if (!window.confirm(`Create a link that signs in as ${m.name}? Use it when they lost their passkey. It is recorded in the audit log.`)) return;
  try {
    const r = await api("POST", `/v1/team/members/${m.member_id}/signin-link`);
    drawer(`Sign-in link for ${m.name}`, [el("p", {}, "It works once, for 5 minutes."), linkBox(r.url), localOnly(r.url)]);
  } catch (e) { say(e.message, "bad"); }
}

// ---------------------------------------------------------------- device pool

function poolCard(pool) {
  if (!isTeam()) return null;
  return card("Shared with the team", "A machine runs other people's tasks only while its owner shares it, and always in the sandbox. Personal accounts never do.", null,
    table(["Machine", "Owner", "Accounts", "For others today", "Shared"], pool.map((d) => [
      el("span", { class: "primary" }, d.worker_id), nameOf(d.owner_id),
      d.adapters.length ? d.adapters.map((a) => el("div", { class: "nowrap" }, `${a.adapter} · ${a.account_alias || "?"} `, a.account === "local" ? chip("local model", "ok")
        : a.login === "subscription" ? chip("subscription: owner's tasks only")
        : d.mine ? picker([["personal", "Personal: my tasks only"], ["org", "Org key or team plan"]], a.account,
          (v, e) => { e.target.blur(); act("Account", () => api("PUT", `/v1/pool/${encodeURIComponent(d.worker_id)}/accounts/${encodeURIComponent(a.adapter)}`, { account_alias: a.account_alias, kind: v }))(); })
          : chip(a.account === "org" ? "org" : "personal", a.account === "org" ? "ok" : ""))) : el("span", { class: "muted" }, "Not seen yet"),
      `${d.lent_today}${d.daily_tasks === null ? "" : ` of ${d.daily_tasks}`}`,
      d.mine ? el("span", { class: "nowrap" }, chip(d.shared ? (d.projects ? d.projects.join(", ") : "all projects") : "only me", d.shared ? "ok" : ""),
        el("button", { type: "button", class: "small", onclick: () => openShare(d) }, d.shared ? "Change" : "Share"))
        : d.shared && rank() >= 2 ? button("Pull out", () => api("PUT", `/v1/pool/${encodeURIComponent(d.worker_id)}`, { shared: false }), "small") : chip(d.shared ? "shared" : "not shared", d.shared ? "ok" : ""),
    ]), null, "No machines yet"));
}
function openShare(d) {
  const names = [...new Set([...d.serves, ...(d.projects || [])])].sort();
  const boxes = names.map((n) => el("input", { type: "checkbox", value: n, checked: !d.projects || d.projects.includes(n) }));
  const limit = el("input", { type: "number", min: "0", max: "1000", value: d.daily_tasks === null ? "" : d.daily_tasks, placeholder: "no limit" });
  const stop = el("input", { type: "checkbox", checked: true });
  const send = (label, body, cls) => el("button", { type: "button", class: cls, onclick: act(label, () => api("PUT", `/v1/pool/${encodeURIComponent(d.worker_id)}`, body()),
    () => { closeOverlay(); render(); }) }, label);
  drawer(`Share ${d.worker_id}`, [
    el("p", {}, "Teammates' tasks will run on this machine in the sandbox, using only accounts you marked as an org key or team plan. You can pull it out at any time."),
    d.adapters.every((a) => a.account === "personal") ? el("p", { class: "warn-text" }, "All accounts here are personal, so it would take no team work yet. Mark an org account first.") : null,
    el("div", { class: "field" }, el("strong", {}, "Projects"), boxes.length ? el("div", { class: "checks" }, boxes.map((b) => el("label", {}, b, b.value)))
      : el("p", { class: "muted" }, "Any project this machine serves.")),
    labelled("Tasks per day for others", limit),
    d.shared ? el("div", { class: "checks" }, el("label", {}, stop, "When I pull it out, also stop other people's tasks running now")) : null],
  d.shared ? send("Pull out", () => ({ shared: false, stop_running: stop.checked }), "danger") : null,
  send(d.shared ? "Save" : "Share", () => {
    const picked = boxes.filter((b) => b.checked).map((b) => b.value);
    if (boxes.length && !picked.length) throw new Error("Pick at least one project");
    return { shared: true, projects: picked.length === boxes.length ? null : picked, daily_tasks: amount(limit) };
  }, "primary"));
}

function profileCard() {
  const name = el("input", { type: "text", maxlength: "60", value: me().name, "aria-label": "Your name" });
  return card("You", `@${me().handle} · ${me().role}`, null, el("div", { class: "card-body toolbar flush" }, name,
    button("Save", async () => {
      if (!name.value.trim()) throw new Error("Write a name");
      session.member = await api("PATCH", "/v1/team/me", { name: name.value.trim() });
      await loadTeam();
      drawWho();
    })));
}

// ---------------------------------------------------------------- notifications and signing in

const NOTICE = { handoff: "handed you", mention: "mentioned you on", review_requested: "asked you to review", accepted: "accepted",
  changes: "asked for changes on", approval: "Needs your approval:", review: "Ready for review:",
  account_stopped: "A provider suspended one of your accounts. Its tasks are stopped." };
async function openNotifications() {
  let list = [];
  try { [list] = await Promise.all([api("GET", "/v1/notifications"), loadTeam()]); } catch (e) { say(e.message, "bad"); return; }
  drawer("Notifications", list.length ? el("ul", { class: "timeline" }, list.map((n) => el("li", {},
    el("span", { class: `dot ${n.read ? "" : "info"}` }), el("a", { href: n.task_id ? `#/task/${encodeURIComponent(n.task_id)}` : "#/agents", onclick: closeOverlay },
      el("div", {}, n.actor ? `${nameOf(n.actor)} ` : "", NOTICE[n.kind] || n.kind, " ", el("strong", {}, n.title)), el("div", { class: "muted" }, ago(n.created))))))
    : el("div", { class: "empty" }, el("strong", {}, "Nothing yet"), "Handoffs, mentions and reviews show up here."));
  if (list.some((n) => !n.read)) {
    await api("POST", "/v1/notifications/read", { up_to: list[0].id }).catch(() => null);
    cache.unread = 0;
    drawWho();
  }
}

async function signInWithPasskey() {
  const post = (path, body) => api("POST", path, body);
  const opts = await post("/dashboard/signin/begin");
  const cred = await navigator.credentials.get({ publicKey: { challenge: b64u.dec(opts.challenge), rpId: opts.rp_id, userVerification: "required", timeout: opts.timeout } });
  return post("/dashboard/signin/finish", { challenge: opts.challenge, credential_id: b64u.enc(cred.rawId),
    authenticator_data: b64u.enc(cred.response.authenticatorData), client_data_json: b64u.enc(cred.response.clientDataJSON), signature: b64u.enc(cred.response.signature) });
}

start();  // app.js defines it; it runs once both files are loaded
