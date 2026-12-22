# Architecture decision records

Each file records one decision: the context, the choice, and what it costs. Number them in order and never rewrite an accepted record. Supersede it with a new one instead.

| ADR | Decision | Status |
| --- | --- | --- |
| [0001](0001-record-architecture-decisions.md) | Record architecture decisions | Accepted |
| [0002](0002-python-worker-until-phase-3.md) | Prototype the worker in Python until phase 3 | Proposed |
| [0003](0003-own-worker-protocol-evaluate-a2a.md) | Keep the lease protocol, evaluate A2A as a facade | Proposed |
| [0004](0004-dashboard-static-no-build.md) | Serve the dashboard as static files with no build step | Accepted |
| [0005](0005-private-prototype.md) | Operate as a private prototype | Accepted |
| [0006](0006-deterministic-effort-routing.md) | Classify tasks deterministically and climb an effort ladder on retries | Accepted |

Template:

```markdown
# NNNN. Title

- Status: Proposed | Accepted | Superseded by NNNN
- Date: YYYY-MM-DD

## Context
## Decision
## Consequences
```
