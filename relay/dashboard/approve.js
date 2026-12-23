// Phone approval page. Signs the hub's challenge with a passkey. Hub data is rendered with textContent only.
"use strict";
const view = document.getElementById("view");
const banner = document.getElementById("banner");
const requestId = location.pathname.split("/").pop();
const b64u = {
  dec: (s) => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0)),
  enc: (buf) => btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, ""),
};

function row(label, value) {
  const dt = document.createElement("dt");
  dt.textContent = label;
  const dd = document.createElement("dd");
  dd.textContent = value === null || value === undefined ? "none" : String(value);
  return [dt, dd];
}

async function decide(info, decision) {
  banner.textContent = "Waiting for your passkey...";
  const challenge = new Uint8Array(await crypto.subtle.digest("SHA-256",
    new TextEncoder().encode(info.request_id + info.digest + info.nonce + decision)));
  const cred = await navigator.credentials.get({ publicKey: { challenge, rpId: info.rp_id, userVerification: "required",
    timeout: 120000, allowCredentials: info.credential_ids.map((id) => ({ type: "public-key", id: b64u.dec(id) })) } });
  const res = await fetch(`/v1/approvals/${requestId}`, { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ nonce: info.nonce, decision, credential_id: b64u.enc(cred.rawId),
      authenticator_data: b64u.enc(cred.response.authenticatorData), client_data_json: b64u.enc(cred.response.clientDataJSON),
      signature: b64u.enc(cred.response.signature) }) });
  const data = await res.json().catch(() => ({}));
  banner.textContent = res.ok && data.status === "awaiting_approval" ? "Recorded. One more person has to approve this plan."
    : res.ok ? `Recorded: task is now ${data.status}.` : `Refused: ${data.detail || res.status}`;
  if (res.ok) view.replaceChildren();
}

async function start() {
  const res = await fetch(`/v1/approvals/${requestId}`, { credentials: "omit" });
  const info = await res.json().catch(() => ({}));
  if (!res.ok) { banner.textContent = `Cannot approve: ${info.detail || res.status}`; return; }
  const list = document.createElement("dl");
  list.className = "kv";
  list.append(...row("Task", info.title), ...row("Project", info.project), ...row("Assignment", info.assignment),
    ...row("Spend cap (USD)", info.max_cost_usd), ...row("Plan digest", info.digest),
    ...row("Expires", new Date(info.expires_at * 1000).toLocaleString()));
  const buttons = document.createElement("div");
  buttons.className = "buttons";
  for (const decision of ["approve", "reject"]) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = decision === "approve" ? "primary" : "danger";
    b.textContent = decision === "approve" ? "Approve with passkey" : "Reject";
    b.addEventListener("click", () => decide(info, decision).catch((e) => { banner.textContent = `Failed: ${e.message}`; }));
    buttons.append(b);
  }
  view.replaceChildren(list, buttons);
}
start();
