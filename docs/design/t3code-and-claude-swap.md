# Agent Relay vs t3code and claude-swap (26 Dec 2026)

t3code: MIT, "the open-source control plane for coding agents". ~30,900 TypeScript files: server, web, Electron desktop, iOS/Android apps. Drives the agents you're signed in to (no token resale), interactive threads, runs agents directly on the host under the agent's own permission modes.

Agent Relay: task queue + approvals bound to a plan digest + OS sandbox + per-account balancing across machines. Agents run with nothing loaded from the repo, network only through an allowlisting proxy.

## Already taken from t3code
- Command palette (Ctrl/Cmd+K), access presets (after permission modes), activity filter, `relay doctor` (after provider health checks)
- Phone app with QR pairing, approve from phone, instant push (UnifiedPush)
- Pairing new machines with a code, Tailscale access, background service
- Load balancing across machines (ours is per account, t3's per machine with Prefer/Normal/Less often/Manual)
- Handoffs between agents (portable handoffs), workflows ≈ pipelines + cron/GitHub triggers with approvals, steering, OpenTelemetry

## Not taken
High value, small–medium:
1. Real plan limits: Claude Code's `rate_limit_event` (utilization 0–1, five_hour / seven_day, resetsAt) and Codex's rate-limit snapshot (primary/secondary usedPercent). Feed into routing instead of guessing from tokens. (t3: apps/server/src/provider/claudeUsageLimits.ts, codexUsageLimits.ts)
2. Usage page: tokens, cache hit rate, API-equivalent cost, remaining % per account, `relay usage limits` CLI.
3. Diff review in the dashboard + line comments sent back to the agent; one-button commit/push/open PR (GitHub first).
4. Live activity log per task (commands, edits, searches as they happen), not only the final report.
5. Follow-ups on a finished task (continue the thread) and queued follow-ups.
6. Text generation for titles, branch names, commit and PR text.
7. Project file (t3.json-style): setup/test/cleanup scripts and worktree defaults checked into the repo.
8. Welcome page / guided first run; sign-in from the dashboard.
Medium–large:
9. Interactive threads (chat) with mid-turn steering and model switch mid-thread.
10. More agents through ACP (OpenCode, Copilot, Grok Build, Kiro, Pi ...).
11. Integrated terminal; preview browser; device simulators; screen snapshot attach.
12. Desktop app; iOS app; hosted web client; T3-Connect-style relay.
13. Guest links, prompt links, managed policy, 1Password secrets, multi-repo projects, MCP for outside agents, voice input, HTML renders, themes/keybindings.

## Key difference and recommendation
t3code trusts the agent on the host; Agent Relay assumes the repo may be hostile and sandboxes. Rebuilding t3code is months of work. Better: expose Agent Relay as an ACP agent so t3code's UI can drive sandboxed, balanced, approval-gated runs, and port only items 1–8 into our own dashboard/phone app.

## claude-swap (realiti4/claude-swap, bbfdb20, MIT)
Multi-account switcher for Claude Code: stores several sign-ins, reads 5-hour and 7-day usage from the OAuth usage endpoint, `cswap auto` switches account at a threshold, live TUI, menu-bar app, dead-token quarantine.
Taken (ideas): real usage per account, pause at a threshold, dead sign-in detection, safe sign-in rules, a menu-bar app later.
Not taken: automatic rotation between one person's Claude accounts to stay under limits (against Anthropic's consumer terms).

See [relay-mesh.md](relay-mesh.md) for the design that builds on both.
