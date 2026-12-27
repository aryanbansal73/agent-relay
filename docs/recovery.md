# Recover the synthetic demo

Use Python 3.12 with SQLite FTS5 and serialization support. The recovery tests target a clean private directory on the same host. They do not establish disaster recovery across hosts. The [Rust worker](../worker/README.md) requires Linux. Keep the worker and hub stopped during the snapshot.

## Make and test an encrypted backup

Use a trusted OS account and a private key directory outside the checkout. Generate the recovery key once. Keep an independent offline copy of that key separate from the backup. Loss of the key prevents restoration.

```sh
mkdir -m 700 "$HOME/relay-keys"
python -m relay.recovery keygen "$HOME/relay-keys/backup.key"
python -m relay.recovery backup rehearsal.backup --key "$HOME/relay-keys/backup.key"
python -m relay.recovery restore rehearsal.backup --key "$HOME/relay-keys/backup.key" --state .relay-rehearsal
python -m relay --state .relay-rehearsal --port 8875 serve
```

For a real recovery drill first stop the original gateway, workers and hub. Use a known-good copy of the code. Confirm the backup date and source independently. Backup reserves SQLite write locks across the hub, memory and optional device, trace and trigger databases, uses SQLite's backup API and encrypts the in-memory archive with Fernet. Both backup and restore check database integrity, search document links, project consistency and referenced artifact digests. Backup files and restore directories must be new. The archive includes task and event content, grants and device records. It excludes dashboard sessions, approval nonces, passkey registration, credential files, CA keys, models, executable files and network settings. Data inside tasks, memory and traces may still be sensitive. SQLite may retain deleted data. This whole-archive approach is for small test databases.

## Before resuming dispatch

1. Run `python -m relay --state .relay-rehearsal --port 8875 dashboard` and open the single-use link privately. Confirm dispatch is paused. Check representative handoffs, artifacts and membership grants against an independent record. Reapply deletions and membership changes that occurred after the backup.
2. Reconcile tasks marked `uncertain` against actual side effects. Previously running leases have expired. Assigned queued and pending tasks have new approval digests. Review each destination and limit before approving again.
3. Check `python -m relay --state .relay-rehearsal --port 8875 devices`. Restored devices are all revoked, including devices that were valid at backup time. Old invitations and lease bindings have been discarded. A new hub identity is created on startup. Verify its new fingerprint independently and [pair workers again](pairing-protocol.md). Replace tasks targeting retired IDs. Re-enroll any phone credential and rotate webhook secrets separately. Relay Code machines of the team are disconnected and no longer shared: each one [joins again](team-sessions.md).
4. Standing policies are revoked and worker heartbeats cleared. Repository triggers and schedules must be configured again. Restore the intended network grants. Test an approved synthetic task before returning to ordinary use. Resume from the dashboard only after the checks above.

If a worker is stolen, pause dispatch, revoke its ID and private-network access, cancel active tasks and rotate exposed credentials. Test the old device's next heartbeat and renewal for denial. For suspected hub compromise, disconnect the hub, independently stop workers and rebuild from trusted sources. Treat the old CA, backup key and grants as compromised until independently checked. An authenticated backup can still contain malicious state or be rolled back. Do not rely on an attacker-controlled archive. The Linux worker independently enforces sandbox and egress restrictions. The incident drills in tests/test_phase4_e2e.py and tests/test_rust_worker.py cover revocation and prohibited resource access. These checks cannot protect information already disclosed.

## Sign and verify a worker source package

Build in a clean environment with only intended dependencies installed. Inspect the source tree and bundled fixtures first. Generate a separate release key once on the signing host.

```sh
mkdir -p dist
python -m relay.recovery sign-keygen "$HOME/relay-keys/release.key"
python -m relay.recovery package dist/relay.zip --key "$HOME/relay-keys/release.key"
python -m relay.recovery verify dist/relay.zip --key "$HOME/relay-keys/release.key.pub"
```

Distribute the ZIP and its detached `.sig`. Provision the Ed25519 public key independently. Verify using a previously trusted checkout before unpacking into a new directory. The verification command prints `inventory.json`, which lists installed Python distributions and Cargo lockfile entries. A signature authenticates the exact archive bytes. Check the intended release independently to prevent rollback. Installation, signing-key rotation, revocation and version selection remain manual.

The source bundle includes the Python service and worker, UI, schemas, synthetic examples and benchmark sources, Rust supervisor source and dependency declarations. Install Python dependencies with `python -m pip install -r requirements.txt` in a fresh environment. Build the supervisor separately where supported. The inventory does not pin Python installs or certify license compliance. Model weights, third-party executables and state directories are excluded.

Run `python -m pytest -q tests/test_recovery.py tests/test_fleet.py` to exercise the local restoration and device-denial drills.
