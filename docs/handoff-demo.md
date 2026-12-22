# Reproduce a parser failure across two approved tasks

Use the [local setup](../README.md#run-the-local-demo) with Python 3.12 and SQLite FTS5. Keep the hub running. Use a fresh queue so each worker poll picks up the intended task. Both adapters are simulations.

## 1. Record the failure

```sh
python -m relay submit examples/diagnose.json --key diagnosis-1
```

Inspect the proposed Claude Code mock assignment. Replace the placeholders with the ID and digest from that response.

```sh
python -m relay approve TASK_ID DIGEST
python -m relay work
```

The worker runs only the bundled B01 parser. Save the handoff ID from the result. The hub can now be restarted without losing this handoff.

## 2. Reproduce independently

```sh
python -m relay submit examples/reproduce.json --key reproduction-1
python -m relay approve SECOND_TASK_ID SECOND_DIGEST
python -m relay work
```

The Codex mock searches for a parser observation from another adapter at the same revision. It reads the sample by digest, verifies its bytes and runs the parser again. The result must reference the same handoff ID. Look for the following difference in the progress field.

- Input was `red,green,`
- Expected fields were `['red', 'green', '']`
- Observed fields were `['red', 'green,']`

No transcript, shell command or model-generated code is needed. The bundled fixture is trusted checkout code. This demo cannot safely run arbitrary repositories.

## 3. Remove the handoff

```sh
python -m relay forget parser-demo HANDOFF_ID
```

Repeat step 2 with a fresh key. With no other matching handoffs, the worker reports a failed task. Removing a handoff removes its searchable record and artifact references. It does not erase previous task events, independent copies, backups or deleted SQLite pages.

## Scope and lifetime

The first hub start creates a separate SQLite memory database. The demo grants both simulated adapters and the owner membership in parser-demo and parser-alt. Access through the API is narrower. Each approved parser-handoff lease sees only its assigned restricted project. The read_inputs action permits project-wide memory reads in this demo. Only propose_handoff permits writes. Treat retrieved prose as untrusted data. All proposals are provisional, and claims without evidence become guesses. Supplying evidence does not establish its truth.

No result cache is maintained. Each search and read rechecks membership, lease state and expiry. Handoffs without expires_at persist until deleted. Expired entries are hidden without physical removal. Only UTF-8 artifacts are supported. Local processes under the same OS user can read the database and CLI tokens directly.

## MCP integration

An approved worker claim for this pipeline includes a short-lived memory_token. An MCP host can launch `python -m relay.mcp_server` with that value in RELAY_LEASE_TOKEN and the matching --port. Never pass the permanent worker or owner token. The hub derives the project and adapter from the active assignment. Completion, cancellation, expiry or hub restart invalidates the memory capability.

| Tool | Input | Result |
| --- | --- | --- |
| search_memory | Literal search terms | Matching provisional handoffs, newest first |
| read_artifact | SHA-256 digest | Verified text from a visible handoff |
| propose_handoff | Handoff and digest-to-text map | Validated record with server-assigned author |

The built-in worker uses the loopback API directly. Run `python -m pytest tests/test_cli.py tests/test_mcp.py -q` to exercise the stdio bridge, including a live hub read and owner deletion.
