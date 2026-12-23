# Security design

This started as the target design. Most controls below are now implemented and tested against mock agents (see the pairing protocol, worker protocol, dashboard and backend roadmap docs); none has been audited externally. Treat repositories, agent output, retrieved memory and tool responses as untrusted inputs.

## Trust boundaries

| Threat | Required control | Remaining exposure |
| --- | --- | --- |
| Traffic interception or impersonation | Private WireGuard network, explicit port grants and mutual TLS with certificate verification | Endpoints can read authorized content |
| Stolen worker | Device revocation, short leases, encrypted disks and project-scoped access | An unlocked host may disclose cached data and local accounts |
| Compromised hub | Worker-local ceilings on paths, providers, spend and actions. Require independent local confirmation for sensitive operations | Hub can read stored context and misuse previously allowed operations |
| Malicious task or document | Treat content as data, isolate execution and mediate tool calls outside the model | Generated patches still require review |
| Cross-account leakage | Separate OS identities, storage, retrieval scopes and destination policies | An authorized cloud provider receives submitted content |

## Enrollment and transport

1. Bind the first prototype to loopback. Require authenticated owner sessions, CSRF protection and origin checks. Before remote use, enable passkey authentication and require fresh verification for enrollment and permission changes.
2. Use a private network with explicit grants. Only owner devices reach the dashboard. Workers initiate connections to the worker endpoint only. Remove broad default grants and deny worker-to-worker traffic. Keep PostgreSQL and administrative endpoints private.
3. Generate a key locally on each worker using the OS keystore where supported. Pair with a short-lived single-use challenge. Verify the displayed fingerprint on both devices before the owner approves. Pin the expected service identity during enrollment.
4. Issue a short-lived device certificate through an established CA implementation. Protect the signing key separately from the application. Map certificates to active device records and check revocation on every claim, renewal and artifact request. Rotate automatically before expiry. Require new enrollment after revocation.
5. Use standard TLS libraries. Reject unknown issuers, mismatched names, expired credentials and replayed requests. Never log pairing codes, bearer tokens or private keys.

## Execution and approvals

Effective permissions are the intersection of owner policy, project policy, worker-local rules and the specific approved task. Default to denial. Agents cannot edit these rules. Worker-local settings require a separate administrative path.

Run untrusted code under a dedicated unprivileged identity inside an isolated sandbox. Mount only the assigned snapshot and scratch space. Exclude home directories, SSH agents, browser profiles, host sockets and unrelated repositories. Bound CPU, memory, disk, process count and time. Disable network access by default, including for tests and package scripts.

Use a separate provider adapter with a dedicated credential profile. Only the adapter may contact approved provider endpoints. Never pass a raw token to the planner or task shell. If a CLI combines authentication and unrestricted execution, disable that integration for restricted projects until isolation is demonstrated. Reject unsupported environments instead of falling back to host execution.

Bind approval to the exact action, project, input digest, destination, device, account, cost cap and expiry. Consume it once. For external writes, require worker-side verification independent of the hub or keep the operation disabled. In v1 return patches for manual merge. Do not allow arbitrary remote shell commands.

### Approvals away from the desk

Assisted mode waits on the owner, so the notifier can send approval requests to a phone. A notification is only a pointer: it carries the task title, the assignment, the spend cap and a link, never repository content or secrets.

- The approve action opens the dashboard over the private network and asks for a passkey. A one-tap approve inside the notification is not allowed for restricted projects.
- The approval binds to the plan digest shown in the request. If the plan changes before the owner answers, the old request becomes invalid.
- Channels such as Telegram or Slack are delivery only. Messages sent back through them never count as approval, and their bot tokens live on the hub with no access to project data.
- Unanswered requests expire, and the task stays in `AwaitingApproval` with the reason shown.

### Steering and triggers

A steering message is untrusted text passed to the agent. It cannot change permissions, budgets or destinations, and it is logged with the attempt. Triggers from GitHub webhooks require signature checks and an owner-authored label or comment, and always need approval in v1.

## Data handling

- **Standard** permits project-approved providers and scoped context.
- **Restricted** requires review of the exact filtered payload before release. Block CLI integrations that cannot enforce this boundary.
- **Local only** requires local inference, local embeddings and no external egress or telemetry. Transfer among owner machines requires explicit project authorization. Pin to one device if the data cannot leave it.

Redaction is a secondary safeguard. Minimize input collection, encrypt disks and backups, and keep recovery keys separately. Log actor, task, device, policy version, action digest, decision and result. Exclude raw prompts and secrets by default. Protect logs from worker edits and periodically export to an independent location.

## Incident response

Pause dispatch, invalidate device sessions and leases, revoke network access, and isolate the affected host. Offline workers must stop at lease expiry. A stop request cannot undo an already completed action. Rotate potentially exposed provider credentials at the provider. Review audit events and artifact provenance before restoring trusted snapshots. Re-enroll rebuilt workers with fresh keys. If the hub was compromised, verify worker policies locally and replace any exposed signing authority before reconnecting.

Design references include [network grants](https://tailscale.com/docs/features/access-control/grants), [WireGuard transport](https://tailscale.com/security-policies/encryption-cryptography) and [OWASP guidance on agent permissions](https://genai.owasp.org/llm2026/llm032026-excessive-agency/).
