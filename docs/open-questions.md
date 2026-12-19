# Release decisions and outstanding checks

The owner chose to keep the repository private without a distribution license. No public release is planned. See [ADR 0005](adr/0005-private-prototype.md).

Before connecting sensitive projects, validate the following with synthetic inputs.

- Run dedicated Claude Code and Codex profiles under the Linux sandbox. Confirm current automation terms and verify budget enforcement before enabling any paid path. Keep Codex ineligible wherever it cannot enforce the requested cap.
- Exercise enrollment across two physical networks, including a lease interrupted by restart, certificate expiry while offline and CA rotation.
- Register a physical phone passkey through a private HTTPS origin. Approve and reject separate plans, and verify stale prompts fail.
- Restore on a different clean Linux host and rehearse loss of a worker and compromise of the hub. Verify the package with an independently pinned public key and reconcile credentials and grants from outside the backup.
- Reassess the upstream licenses and dependency inventory for the actual distribution environment before sharing code. The inventory records versions and does not grant redistribution rights.
