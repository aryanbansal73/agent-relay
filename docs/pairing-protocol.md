# Phase 4 pairing and transport protocol

This is the contract between the hub (`relay/`) and the Rust worker (`worker/`) for workers on other machines. It implements the [security design](security.md) sections "Enrollment and transport" and the phase 4 work package in the [roadmap](roadmap.md). Phase 3's [worker protocol](worker-protocol.md) still applies to everything that happens after a request is authenticated.

## Listeners

| Listener | Default | Who | Authentication |
| --- | --- | --- | --- |
| Owner | `127.0.0.1:8765`, plain HTTP, loopback only | Owner CLI, local workers | Owner bearer token. The phase 1-3 shared worker token keeps working here for workers on the hub machine. |
| Worker | `--worker-listen HOST:PORT`, TLS 1.3, off unless the flag is given; a bare `--worker-listen` means `127.0.0.1:8766` | Remote workers | Mutual TLS with a device certificate issued by the hub CA, except the two enrollment routes, which use server-authenticated TLS and a pairing code. |

The worker listener serves only `/v1/enroll`, `/v1/enroll/{enrollment_id}`, `/v1/devices/renew`, `/v1/workers/heartbeat`, `/v1/leases/claim`, `/v1/leases/{id}/events`, `/v1/leases/{id}/artifacts` and the `/v1/memory/*` routes. Owner routes answer 404 there. The owner listener never accepts device certificates.

TLS is terminated by the hub process with the Python `ssl` module and certificates verified against the hub CA. The app learns the authenticated device only from the terminating layer, never from a client-supplied header. If the terminating layer forwards to the app internally it must strip any incoming copy of its identity header and authenticate the hop with a per-process random secret. The hub's layer (`relay/gateway.py`) does not forward over a socket: it parses HTTP/1.1 itself and calls the worker app in process, passing the verified certificate in the ASGI scope next to a per-process seal object, so there is no hop or identity header to forge. It still strips incoming `X-Relay-*`, `X-Forwarded-*`, `X-Client-Cert*` and `X-SSL-*` headers.

## Hub CA and server identity

- On first `serve`, the hub creates `state/ca/` (mode 0700): an EC P-256 CA key and a self-signed CA certificate valid for 10 years, and an EC P-256 server key and certificate signed by the CA, valid for 90 days, with DNS SAN `relay-hub` plus every listen host given (IP SANs for IP literals). The server certificate is reissued automatically when less than 30 days remain.
- The **hub fingerprint** is `sha256:` plus the hex SHA-256 of the CA certificate DER. Workers pin it during enrollment and verify the server certificate chains to that CA with name `relay-hub` afterwards.
- The CA key is only read by the issuing code. It is never logged, never sent and never readable by workers or agents.

## Device certificates

- EC P-256 keys generated on the worker. The private key never leaves the worker.
- Issued by the hub CA, validity **24 hours**, subject CN = `worker_id`, URI SAN `relay://worker/<worker_id>`, extended key usage clientAuth only, random 128-bit serial.
- The hub stores each issued serial with its device, `not_after` and state (`active`, `revoked`). Every request on the worker listener looks the serial up: unknown, revoked or expired serials and revoked devices get 403, checked on every heartbeat, claim, event, artifact, memory and renewal request.

## Enrollment

1. **Pairing code.** The owner runs `python -m relay pair WORKER_ID` (owner listener, `POST /v1/devices/pairing-codes` `{"worker_id"}`). The hub returns `{"code", "worker_id", "expires_at", "hub_fingerprint", "worker_url"}`. The code is 20 random base32 characters shown in groups of 4 (100 bits), valid for 10 minutes and usable once. The hub stores only its SHA-256. `worker_id` must be a slug, must not be `local-mock` and must not belong to an active device.
2. **Request.** On the worker, `relay-worker enroll --config worker.json --code CODE --hub-fingerprint FP` generates the key locally (file mode 0600 in `state_dir/identity/`), builds a CSR with CN = `worker_id`, connects to `worker_url` trusting only a server whose chain ends at the CA with fingerprint `FP`, and sends `POST /v1/enroll` `{"code", "csr_pem"}`. The hub burns the code on first use, success or not. A reused, expired or unknown code, or a CSR whose CN differs from the code's `worker_id`, gets 403. The hub answers `{"enrollment_id", "device_fingerprint", "expires_at"}`, where `enrollment_id` is a random 128-bit secret and `device_fingerprint` is `sha256:` plus the hex SHA-256 of the CSR's SubjectPublicKeyInfo DER. The worker prints the device fingerprint and saves the enrollment ID.
3. **Owner check.** The owner lists pending enrollments with `python -m relay devices` (`GET /v1/devices`) and approves one with `python -m relay devices approve ENROLLMENT_ID DEVICE_FINGERPRINT` (`POST /v1/devices/enrollments/{id}/decision` `{"decision": "approve" | "reject", "device_fingerprint"}`). A fingerprint mismatch is refused. Pending enrollments expire after 10 minutes.
4. **Certificate pickup.** The worker polls `GET /v1/enroll/{enrollment_id}` over the pinned connection until it gets `{"status": "issued", "certificate_pem", "ca_pem"}`, `{"status": "rejected"}` or `{"status": "expired"}`. While the owner has not decided it gets `{"status": "pending", "expires_at"}`. After pickup the enrollment ID stops working (404). The worker stores the certificate and the CA next to its key.

## Renewal and revocation

- **Renewal.** When less than a third of its certificate's lifetime remains, the worker generates a new key and sends `POST /v1/devices/renew` `{"csr_pem"}` over mutual TLS with its current certificate. The hub issues a new 24-hour certificate for the same device, records it, and answers `{"certificate_pem", "ca_pem"}`. The old certificate stays valid until it expires. Renewal is refused for revoked devices and for a CSR whose CN differs.
- **Revocation.** `python -m relay devices revoke WORKER_ID` (`POST /v1/devices/{worker_id}/revoke`) marks the device and all its certificates revoked. The hub immediately expires every running lease of that device, which turns those tasks `uncertain`. A revoked worker ID can enroll again only with a new pairing code and a new key. A worker that is running a job stops at its next lease event: over mutual TLS a 403 on an event or artifact request ends the lease on the worker (sandbox stopped, results discarded) at once, without waiting for the lease timer.

## Device identity in the worker API

On the worker listener, the device's `worker_id` comes from its certificate. A heartbeat or claim whose body `worker_id` differs gets 403. Heartbeats on the worker listener record the device's certificate expiry, which the dashboard will show.

## Disconnects, expiry and reassignment

- **Worker side.** The supervisor treats a lease as lost when it cannot renew it before `expires_at` (transport errors count). It then interrupts the agent, kills the sandbox after the 5 second grace, discards the job's results and sends nothing for that lease, even after the hub becomes reachable again.
- **Hub side.** An expired running lease turns the task `uncertain` (phase 1 behavior). Events and artifacts for it are refused (phase 3 behavior).
- **Safe reassignment.** When the task's allowed actions have no effects outside the discarded sandbox (all in `read_inputs`, `edit_sandbox`, `run_scoped_tests`, `return_patch`, `review_patch`) and attempts remain, the hub re-plans it with every policy check. A new plan needs approval as usual. An identical pair returns it to `queued` with its approval kept.
- **Reconciliation.** Tasks that allowed `propose_handoff` may have written to project memory, so they stay `uncertain`. `GET /v1/tasks/{id}/reconcile` lists handoffs recorded for the uncertain attempt. The owner then sends `POST /v1/tasks/{id}/reconcile` `{"digest", "resolution": "retry" | "fail"}`. `retry` re-plans like a safe reassignment, `fail` marks the task `failed`. A stale digest is refused.

## Network grants

Workers only make outbound connections to the worker listener. They listen on no non-loopback port. Deployments put the hub and workers on a private network and grant workers access to the worker listener port only, for example with a Tailscale grant:

```json
{"grants": [{"src": ["tag:relay-worker"], "dst": ["tag:relay-hub"], "ip": ["tcp:8766"]},
            {"src": ["autogroup:owner"], "dst": ["tag:relay-hub"], "ip": ["tcp:8765"]}]}
```

No grant lets one worker reach another.

## Memory access from a remote worker's sandbox

The in-sandbox agent cannot hold the device key. When a lease has a memory token, the supervisor starts a forwarder on a random host loopback port that accepts plain HTTP requests for `/v1/memory/*` only, forwards them to the worker listener over mutual TLS, and refuses every other path. That forwarder's `127.0.0.1:<port>` becomes the agent's only allowed destination and its `http://` URL becomes `hub_url` in `job.json`. It stops when the job ends.

## Wire details the worker relies on

These make the sections above precise. The worker (`worker/src/enroll.rs`, `tls.rs`, `renew.rs`, `memory_forward.rs`) is built against them.

- **TLS.** TLS 1.3 only. The worker offers ALPN `http/1.1` and speaks HTTP/1.1 with `Content-Length` bodies. It verifies the server certificate for the DNS name `relay-hub` whatever host `hub_url` names, so IP SANs are not needed for workers. The worker's `hub_url` is the pairing code's `worker_url` (`https://host:port`, no path).
- **The server chain includes the CA.** The worker listener presents its certificate followed by the CA certificate (with Python `ssl`, the `certfile` given to `load_cert_chain` holds both, server first). During enrollment the worker has nothing but the fingerprint, so it looks for a certificate in the presented chain whose SHA-256 is the pinned fingerprint, uses it as the only trust anchor and verifies the server certificate against it (signature, validity, server-auth usage, name). A chain without the CA, a self-signed server certificate or the CA certificate presented as the server certificate fails the handshake. *Added in phase 4 implementation: pinning a CA fingerprint is impossible unless the CA certificate is sent.*
- **Pairing code form.** The worker sends `code` in canonical form: separators (`-`, spaces) removed and upper case, 20 characters. The hub normalizes the same way before hashing and comparing. *Added because the code is shown in groups of 4 but stored as a hash.*
- **Enrollment answers.** `POST /v1/enroll` answers 200 (or 201) with `{"enrollment_id", "device_fingerprint", "expires_at"}`; the worker stops if `device_fingerprint` differs from its own. `GET /v1/enroll/{id}` answers 200 with `{"status": "pending"}` while waiting, then `issued`, `rejected` or `expired` as above. 403, 404 or 410 end the wait (unknown, expired or already picked up). `enrollment_id` is used as a URL path segment, so it is letters, digits, `-`, `_` or `.`. The worker checks that `ca_pem` has the pinned fingerprint and that `certificate_pem` verifies against it as a client certificate valid now, carries the CSR's key and has CN = `worker_id`.
- **Renewal answers.** `POST /v1/devices/renew` answers 200 with `{"certificate_pem", "ca_pem"}`. The worker refuses an answer whose CA differs from the stored one (CA rotation needs re-enrollment) or whose certificate fails the checks above, and keeps its old pair. Renewal uses the current certificate even in its last third; an expired certificate is refused by the hub, so the worker reports that it must enroll again.
- **Device identity on every route.** In mutual TLS mode the worker sends no `Authorization` header except on forwarded memory requests, which carry the agent's lease token unchanged.
- **Memory forwarder.** It forwards exactly `POST /v1/memory/search`, `/v1/memory/artifact` and `/v1/memory/handoffs` (the owner-only delete route is not needed by agents), and only with the lease's own memory token; it refuses requests with an `Origin` header, as the hub does. Requests are at most 1 MiB, answers 4 MiB. The hub's status and JSON body are passed back unchanged; an unreachable hub is 502.
- **Lease expiry.** The worker tracks each lease from the claim's `expires_at` and assumes a successful renewal extends it by the same length from when it was sent. Worker and hub clocks are assumed to agree to within a few seconds.

## Limitations

- Keys are files with mode 0600, not OS keystore entries.
- No CRL or OCSP. Revocation is enforced by the hub's own serial lookup on every request, which is sufficient because the hub is the only relying party.
- One hub CA, no intermediate. Rotating the CA requires re-enrolling every worker.

## Hub implementation notes

Phase 4 hub code: `relay/ca.py`, `relay/devices.py`, `relay/gateway.py`, `relay/device_api.py` and `relay/reconcile.py`. These notes record choices the contract above left open, and the exact shapes the worker relies on.

### Transport

- TLS 1.3 only, HTTP/1.1 only. ALPN offers `http/1.1`; a client that offers no ALPN is accepted. No session tickets, so every connection presents and verifies its certificate again. Keep-alive is supported and the device check runs on every request, so a certificate that expires or is revoked stops working on an open connection too.
- The server sends its certificate followed by the CA certificate. During enrollment the worker finds the certificate in that chain whose DER SHA-256 equals the pinned fingerprint, then verifies the server certificate against it. The server certificate has DNS SANs `relay-hub` and every non-IP listen host, IP SANs for IP literals (not `0.0.0.0`), EKU serverAuth only, and is reissued at startup and hourly when fewer than 30 days remain or a listen host is missing.
- The server requests a client certificate but does not require one, because the two enrollment routes have none. A presented certificate that does not chain to the hub CA, has expired in real time or lacks clientAuth fails the handshake. In TLS 1.3 the client may only see this as an alert on its first read.
- `serve --worker-url URL` sets the `worker_url` printed by `pair` (default `https://HOST:PORT` of `--worker-listen`). `pair` answers 409 while the worker listener is off.

### Registry

- The registry is a separate SQLite file, `hub.sqlite.devices.sqlite`, so the task queue keeps its own migrations. Revocation writes the registry first, so the device's certificates get 403 at once, and then expires its leases in `hub.sqlite`.
- Pairing codes are accepted in any case, with or without the dashes. Only their SHA-256 is stored.
- The hub signs the certificate when the owner approves, and the worker collects it once. A certificate not collected before the enrollment expires is revoked with its device, so the owner can pair that ID again.
- Re-enrollment of a revoked worker ID refuses any key that was certified for that ID before (403).
- Certificates are backdated by 5 minutes for clock skew, so `not_after - not_before` is 24 hours 5 minutes.

### Status codes on the worker listener

| Route | Success | Refusals |
| --- | --- | --- |
| `POST /v1/enroll` `{"code", "csr_pem"}` | 200 `{"enrollment_id", "worker_id", "device_fingerprint", "expires_at"}` | 403 unknown, used or expired code, CN mismatch, a key certified before, or an active device with that ID. 422 malformed CSR or a key other than EC P-256 (the code is still burned). |
| `GET /v1/enroll/{enrollment_id}` | 200 with `status` `pending`, `issued`, `rejected` or `expired` | 404 unknown or already collected. |
| `POST /v1/devices/renew` `{"csr_pem"}` | 200 `{"certificate_pem", "ca_pem"}` | 403 no, unknown, expired or revoked certificate, or a CSR CN that is not the device. 422 malformed CSR. |
| `POST /v1/workers/heartbeat` | as in phase 3 | 403 as for renew, or a body `worker_id` that is not the certificate's. The stored heartbeat's `health.cert_expires_at` is the presented certificate's expiry. |
| `POST /v1/leases/claim` | as in phase 3 | 403 as for heartbeat. |
| `POST /v1/leases/{id}/events`, `.../artifacts` | as in phase 3 | 403 when the lease was not claimed by this device over the worker listener. 409 once the lease has expired. |
| `POST /v1/memory/{search,artifact,handoffs}` | as in phase 2 | 403 when the memory token's lease was not claimed by this device. |
| any other path | | 404, with or without a certificate. Requests carrying `Origin` get 403. |

Errors are JSON `{"detail": "..."}`. On the owner listener the shared worker token is refused (403) for any worker ID that belongs to an enrolled device, active or revoked, so it cannot speak for a remote device.

### Owner routes

- `GET /v1/devices` answers `{"devices": [{"worker_id", "state", "device_fingerprint", "enrolled_at", "revoked_at", "last_seen", "cert_expires_at", "active_certificates": [{"serial", "not_after"}]}], "enrollments": [{"enrollment_id", "worker_id", "device_fingerprint", "status", "expires_at"}]}` with pending enrollments only.
- The decision body's `device_fingerprint` is required to approve and optional to reject. A mismatch, or a decision on an enrollment that is not pending, gets 409.
- `POST /v1/devices/{worker_id}/revoke` answers `{"worker_id", "state", "revoked_serials", "expired_leases", "replanned"}`. Besides expiring running leases, revocation drops the device's last heartbeat, so routing stops choosing it at once, and re-plans its queued and awaiting-approval tasks.
- `GET /v1/tasks/{id}/reconcile` answers `{"task_id", "status", "attempt_id", "worker_id", "attempts", "max_attempts", "allowed_actions", "plan_digest", "handoffs", "digest"}` for any `uncertain` task and 409 otherwise. The digest covers the attempt, the plan digest and the handoffs, so removing a handoff makes an earlier digest stale. Safe tasks with no attempts left also stay `uncertain` and are resolved here. `retry` with no attempts left gets 409.

## Testing notes

- Unit and emulation tests: `tests/test_pairing.py`, `tests/test_mtls.py`, `tests/test_reconcile.py` (hub against synthetic devices) and `worker/src/pairing_tests.rs` (worker against a fake hub).
- End to end: `tests/test_phase4_e2e.py` runs the real hub (owner app, mutual TLS worker listener, CA, owner CLI) against the real `relay-worker` binary and mock adapters. It proves: `relay pair`, `relay-worker enroll`, `relay devices approve`, then heartbeat, `run-once` and a memory-writing handoff task over mutual TLS to `review`; killing the worker mid-task (lease expiry, safe reassignment, `uncertain` plus `relay reconcile` for `propose_handoff` tasks, late results refused); revoking mid-task (sandbox stopped within seconds, heartbeat, claim and raw requests refused afterwards); certificate renewal with a 16 second lifetime across the original expiry; two enrolled workers with different account aliases that cannot claim, report or upload for each other, and a copied identity that the worker rejects.
- The tests move the hub's clock forward instead of waiting out the 60 second lease, and shorten the certificate lifetime by patching `relay.ca.DEVICE_SECONDS` in the test process (the default stays 24 hours).
- Not covered: two machines on separate networks, certificate expiry of a worker that was offline for longer than its certificate lifetime, and a hub restart while a lease is running.
