# Open questions

Items that need a decision. Move each one into an [ADR](adr/README.md) once it is decided.

| Question | Why it matters | Needed by |
| --- | --- | --- |
| Which license should the project use? | No downstream license is selected, so nobody else can legally reuse the code. Options include MIT or Apache-2.0 for permissive use, or AGPL-3.0 if hosted forks should stay open. Apache-2.0 adds an explicit patent grant. | Before the repository is made public or code is shared |
| Which OS does phase 3 support first? | Sandboxing differs a lot between Linux, macOS and Windows. | Phase 3 |
| Subscription login or API keys for Claude Code? | Bare mode needs an API key. Subscription logins have different terms for automated use. | Phase 3 |
| Which notification channel comes first? | Push needs an app or a service. Telegram and Slack need bot tokens on the hub. | Phase 5 |
| Is the Claude Agent SDK a better adapter base than the CLI? | Native message objects and interrupts versus one more dependency. | Phase 3 |
| How long are handoffs and artifacts kept? | Retention affects storage, backups and deletion guarantees. | Phase 2 |
| Should steering be allowed in autonomous mode? | Mid-run input without the owner watching could be abused through triggers. | Phase 5 |
