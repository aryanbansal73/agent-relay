// The invite page. The code sits in the address fragment, which browsers never send, and is posted once.
"use strict";
const banner = document.getElementById("banner");
const go = document.getElementById("go");
const code = location.hash.slice(1);
history.replaceState(null, "", location.pathname);  // keep the code out of the history

document.getElementById("join").addEventListener("submit", async (event) => {
  event.preventDefault();
  go.disabled = true;
  const name = document.getElementById("name").value.trim();
  try {
    const res = await fetch("/dashboard/join", { method: "POST", headers: { "Content-Type": "application/json" },
      credentials: "same-origin", body: JSON.stringify(name ? { code, name } : { code }) });
    const data = await res.json().catch(() => ({}));
    if (res.ok) { location.href = "/dashboard/#/settings"; return; }
    banner.textContent = typeof data.detail === "string" ? data.detail : "That did not work. Check your name and try again.";
  } catch (e) {
    banner.textContent = `Could not reach the hub: ${e.message}`;
  }
  go.disabled = false;
});
if (!code) { banner.textContent = "This link has no invite code. Open the full link you were sent."; go.disabled = true; }
