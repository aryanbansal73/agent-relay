# Agent Relay

Give one task to a coordinator, review its proposed assignments, and let Claude Code, Codex or a local model pick up where another agent left off. Each machine uses its own accounts and tools.

**Design proposal · No runnable software yet.** The first milestone is a single-machine handoff with synthetic data. Remote machines and real credentials come later.

## A task from start to finish

Suppose you ask, “Investigate the failing parser test, fix it and have another agent review the patch.”

1. The coordinator checks which workers can read the project, run the test suite and use an approved provider. It proposes Claude Code for diagnosis and Codex for the fix. You can change either assignment.
2. Claude records a failing input, a hypothesis and the source revision. Codex retrieves that handoff and reproduces the failure in an isolated checkout.
3. Codex returns a patch and test evidence. A reviewer checks the diff against the original brief and flags any gaps. You decide whether to merge.
4. A future task can retrieve the accepted decision and its supporting evidence. Raw conversations stay on the originating machine by default.

For a local-only project, cloud agents are ineligible. If no suitable worker is online, the task waits and the dashboard explains why.

## System design

```mermaid
flowchart TD
  U[Owner dashboard or CLI] -->|Submit and approve| H[Hub on an owner-controlled machine]
  H --> P[Policy checks and scheduler]
  P --> Q[(Task queue and event log)]
  H --> M[(Project memory and artifacts)]
  A[Worker A] -->|Outbound authenticated session| H
  B[Worker B] -->|Outbound authenticated session| H
  A --> X[Local policy and sandbox]
  B --> Y[Local policy and sandbox]
  X --> C[Claude Code with account A]
  Y --> D[Codex with account B or local model]
```

**Manual** lets you pick an eligible worker. **Assisted** shows the assignment and waits for approval, which you can give from your phone. **Autonomous** dispatches within a policy you have already approved. All three modes enforce the same restrictions on data and actions.

Tasks can also start from a GitHub label, a pull request comment or a schedule, follow a reusable pipeline such as diagnose, fix and cross-provider review, and take short steering messages while they run.

| Where to start | What it covers |
| --- | --- |
| [Architecture](docs/architecture.md) | Routing, worker protocol, storage, memory and recovery |
| [Security model](docs/security.md) | Device pairing, credentials, network boundaries and incident response |
| [Implementation plan](docs/roadmap.md) | Work packages, dependencies and release tests |
| [Adapter contract](docs/adapters.md) | How Claude Code, Codex and local models are run headless, failure categories and quota-aware routing |
| [Schemas](schemas/) and [examples](examples/) | Task, handoff, worker heartbeat, lease event and pipeline formats, validated in CI |
| [Benchmark](docs/benchmark.md) | The fixed task set and metrics used to judge routing and handoffs |
| [Decisions](docs/adr/README.md) and [open questions](docs/open-questions.md) | What has been decided, and what still needs a decision |
| [Reuse assessment](docs/reuse.md) | Candidate upstream projects and licensing checks |

The proposed v1 serves one owner across their own devices. Public hosting, multi-tenant access, automatic merging and account pooling are outside the first release.

## Checks

```bash
pip install "jsonschema[format]>=4.18"
python scripts/validate_examples.py   # every example matches its schema
scripts/check_mermaid.sh             # every Mermaid diagram renders
```
