//! Phase 4 worker-side tests: enrollment, mutual TLS, renewal, the memory
//! forwarder, lease loss on disconnect and loopback-only listening. The hub is
//! emulated by `testpki::TlsHub` (TLS) or `testutil::FakeHub` (HTTP).

use crate::config::Config;
use crate::enroll::{self, Options, Outcome};
use crate::hub::{Hub, HubError, Transport};
use crate::identity::{Enrollment, Identity, IdentityPaths};
use crate::launcher::HostLauncher;
use crate::memory_forward::Forwarder;
use crate::sandbox::{Destination, Egress};
use crate::supervisor::{Timings, Worker};
use crate::testpki::{Pki, ServerOpts, TlsHub};
use crate::testutil::FakeHub;
use crate::util;
use serde_json::{json, Value};
use std::io::{Read, Write};
use std::net::TcpStream;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::sync::Arc;
use std::time::{Duration, Instant};

const CODE: &str = "ABCD-EFGH-IJKL-MNOP-QRST";
const CANONICAL: &str = "ABCDEFGHIJKLMNOPQRST";
const WORKER: &str = "remote-a";
const MEMORY_TOKEN: &str = "lease0001.0123456789abcdef0123456789abcdef";

fn fast_opts() -> Options {
    Options { wait: Duration::from_secs(20), poll: Duration::from_millis(50), force: false }
}

fn fast() -> Timings {
    Timings {
        progress_interval: Duration::from_millis(100),
        renew_interval: Duration::from_millis(400),
        grace: Duration::from_millis(300),
        poll: Duration::from_millis(50),
        heartbeat_interval: Duration::from_secs(10),
        idle_poll: Duration::from_millis(100),
    }
}

fn tls_config(dir: &Path, hub: &TlsHub) -> Config {
    let mut v = crate::testpki::tls_config_json(dir, &hub.url, WORKER, None);
    v["projects"] = json!({"demo": {}});
    Config::parse(&v.to_string()).unwrap()
}

/// Enroll `WORKER` against `hub`, approving as the owner would. Returns the
/// config and what enroll printed.
fn enrolled(dir: &Path, hub: &TlsHub) -> (Config, String) {
    hub.add_code(CANONICAL, WORKER);
    let config = tls_config(dir, hub);
    let approver = hub.decide_when_pending(true);
    let mut out = Vec::new();
    let outcome = enroll::enroll(&config, CODE, &hub.pki.fingerprint(), &fast_opts(), &mut out).unwrap();
    assert!(matches!(outcome, Outcome::Issued { .. }), "{outcome:?}");
    let shown = approver.join().unwrap().expect("the hub saw a pending enrollment");
    let out = String::from_utf8(out).unwrap();
    assert!(out.contains(&shown), "the owner sees the fingerprint the worker printed");
    (config, out)
}

fn tls_worker(config: Config, launcher: HostLauncher) -> Worker {
    let (hub, renewer, token) = Worker::connect(&config).unwrap();
    assert!(token.is_none());
    Worker::with_hub(config, hub, renewer, Box::new(launcher), fast(), Ok(()))
}

fn mode(p: &Path) -> u32 {
    std::fs::metadata(p).unwrap().permissions().mode() & 0o777
}

fn task(wall: u64) -> Value {
    json!({
        "schema_version": 1, "project": "demo", "objective": "Check the demo project", "mode": "assisted",
        "classification": "restricted", "allowed_adapters": ["claude-code"], "account_scope": "personal",
        "required_tools": [], "inputs": [], "allowed_actions": ["read_inputs"],
        "limits": {"max_attempts": 2, "wall_seconds": wall, "max_cost_usd": 3},
    })
}

fn claim(worker: &str, expires_in: i64) -> Value {
    json!({
        "lease_id": "lease0001", "attempt_id": "att0001", "task_id": "task0001", "task": task(120),
        "plan": {"worker_id": worker, "adapter": "claude-code", "reason": "test"},
        "expires_at": util::unix_to_rfc3339(util::now_unix() + expires_in).unwrap(),
    })
}

// ---------------------------------------------------------- enrollment ----

#[test]
fn enroll_pickup_mtls_heartbeat_and_renew() {
    let pki = Arc::new(Pki::new());
    let hub = TlsHub::start(pki.clone());
    // The first certificate has 7 of its 24 hours left, so the first
    // heartbeat renews it.
    hub.state.lock().unwrap().issue_validity = Some((-17 * 3600, 7 * 3600));
    let dir = tempfile::tempdir().unwrap();
    let (config, out) = enrolled(dir.path(), &hub);
    let paths = IdentityPaths::new(&config.state_dir);

    // Files and modes; enrollment.json no longer holds the pickup secret.
    assert_eq!(mode(&paths.dir), 0o700);
    assert_eq!(mode(&paths.key), 0o600);
    let enrollment = Enrollment::load(&paths).unwrap();
    assert_eq!(enrollment.status, "issued");
    assert!(enrollment.enrollment_id.is_none());
    assert_eq!(enrollment.hub_fingerprint, pki.fingerprint());
    assert_eq!(std::fs::read_to_string(&paths.ca).unwrap(), pki.ca_pem);

    // The printed device fingerprint is the one the hub computed with openssl.
    let requests = hub.requests();
    let enroll_req = requests.iter().find(|r| r.path == "/v1/enroll").unwrap();
    assert_eq!(enroll_req.body["code"], CANONICAL, "the canonical code is sent");
    assert!(enroll_req.peer_cn.is_none(), "enrollment presents no client certificate");
    let fp = crate::testpki::openssl_csr_fingerprint(enroll_req.body["csr_pem"].as_str().unwrap());
    assert_eq!(enrollment.device_fingerprint, fp);
    assert!(out.contains(&format!("Device fingerprint: {fp}")), "{out}");
    let id = hub.state.lock().unwrap().enrollments.keys().next().unwrap().clone();
    assert!(!out.contains(CANONICAL) && !out.contains(&CODE[..9]) && !out.contains(&id), "{out}");
    assert!(!out.contains("PRIVATE KEY"));
    assert!(requests.iter().filter(|r| r.path.starts_with("/v1/enroll/")).all(|r| r.peer_cn.is_none()));
    // The enrollment ID stopped working after pickup.
    assert_eq!(hub.state.lock().unwrap().enrollments[&id].status, "picked");

    // mTLS: the first heartbeat renews, then goes out with the new certificate.
    let old_key = std::fs::read(&paths.key).unwrap();
    let old_cert = std::fs::read_to_string(&paths.cert).unwrap();
    let w = tls_worker(config.clone(), HostLauncher::default());
    let old_not_after = w.renewer.as_ref().unwrap().not_after();
    assert!(w.heartbeat().unwrap()["accepted"].as_bool().unwrap());
    let requests = hub.requests();
    let renew = requests.iter().find(|r| r.path == "/v1/devices/renew").expect("a renewal");
    assert_eq!(renew.peer_cn.as_deref(), Some(WORKER));
    assert_eq!(renew.peer_cert.as_deref(), Some(crate::identity::cert_from_pem(&old_cert).unwrap().as_ref()));
    let hb = requests.iter().rfind(|r| r.path == "/v1/workers/heartbeat").unwrap();
    let new_cert = crate::identity::cert_from_pem(&std::fs::read_to_string(&paths.cert).unwrap()).unwrap();
    assert_eq!(hb.peer_cert.as_deref(), Some(new_cert.as_ref()), "heartbeat uses the renewed certificate");
    assert!(hb.authorization.is_none(), "no bearer token in mutual TLS mode");
    assert_ne!(std::fs::read(&paths.key).unwrap(), old_key, "a new key was generated");
    assert_eq!(mode(&paths.key), 0o600);
    assert!(!paths.key_next.exists() && !paths.cert_next.exists());
    let id = Identity::load(&paths, WORKER).unwrap();
    assert!(id.not_after > old_not_after + 3600);
    assert!(w.renewer.as_ref().unwrap().not_after() == id.not_after);

    // The renewed certificate is not due, so the next heartbeat does not renew.
    w.heartbeat().unwrap();
    assert_eq!(hub.requests().iter().filter(|r| r.path == "/v1/devices/renew").count(), 1);

    // Claims carry the certificate's identity too.
    assert!(w.hub.claim(WORKER).unwrap().is_none());
    assert_eq!(hub.requests().last().unwrap().peer_cn.as_deref(), Some(WORKER));
}

#[test]
fn enrollment_refusals_and_resume() {
    let pki = Arc::new(Pki::new());
    let hub = TlsHub::start(pki.clone());

    // A wrong pin: the TLS handshake fails, nothing reaches the hub's HTTP layer.
    let dir = tempfile::tempdir().unwrap();
    hub.add_code(CANONICAL, WORKER);
    let config = tls_config(dir.path(), &hub);
    let other = Pki::new();
    let err = enroll::enroll(&config, CODE, &other.fingerprint(), &fast_opts(), &mut Vec::new()).unwrap_err();
    assert!(err.contains("enrollment request failed"), "{err}");
    assert!(!err.contains(CANONICAL));
    assert!(hub.requests().is_empty());
    assert!(!config.identity_paths().key.exists(), "a failed request leaves no key behind");

    // A hub that leaves its CA out of the chain cannot be pinned.
    let server = pki.server(ServerOpts::default());
    let no_ca = TlsHub::start_with(pki.clone(), server.chain[..1].to_vec(), server.key);
    no_ca.add_code(CANONICAL, WORKER);
    let d = tempfile::tempdir().unwrap();
    assert!(enroll::enroll(&tls_config(d.path(), &no_ca), CODE, &pki.fingerprint(), &fast_opts(), &mut Vec::new()).is_err());
    assert!(no_ca.requests().is_empty());

    // A self-signed hub.
    let (chain, key) = Pki::self_signed_server_with_key();
    let fake = TlsHub::start_with(pki.clone(), chain, key);
    let d = tempfile::tempdir().unwrap();
    assert!(enroll::enroll(&tls_config(d.path(), &fake), CODE, &pki.fingerprint(), &fast_opts(), &mut Vec::new()).is_err());
    assert!(fake.requests().is_empty());

    // A hub certificate for another name.
    let misnamed = pki.server(ServerOpts { dns: "elsewhere".into(), ip: Some("127.0.0.1".into()) });
    let wrong_name = TlsHub::start_with(pki.clone(), misnamed.chain, misnamed.key);
    let d = tempfile::tempdir().unwrap();
    assert!(enroll::enroll(&tls_config(d.path(), &wrong_name), CODE, &pki.fingerprint(), &fast_opts(), &mut Vec::new()).is_err());
    assert!(wrong_name.requests().is_empty());

    // An unknown code gets 403 and a clear message without the code.
    let d = tempfile::tempdir().unwrap();
    let err = enroll::enroll(&tls_config(d.path(), &hub), "ZZZZ-ZZZZ-ZZZZ-ZZZZ-ZZZZ", &pki.fingerprint(), &fast_opts(), &mut Vec::new())
        .unwrap_err();
    assert!(err.contains("refused the pairing code") && !err.contains("ZZZZ"), "{err}");

    // A code for another worker_id gets 403 too.
    hub.add_code("BBBBBBBBBBBBBBBBBBBB", "someone-else");
    let d = tempfile::tempdir().unwrap();
    let err = enroll::enroll(&tls_config(d.path(), &hub), "BBBBBBBBBBBBBBBBBBBB", &pki.fingerprint(), &fast_opts(), &mut Vec::new())
        .unwrap_err();
    assert!(err.contains("refused the pairing code"), "{err}");

    // Rejected by the owner: the key is removed.
    hub.add_code("CCCCCCCCCCCCCCCCCCCC", WORKER);
    let d = tempfile::tempdir().unwrap();
    let c = tls_config(d.path(), &hub);
    let decider = hub.decide_when_pending(false);
    assert_eq!(enroll::enroll(&c, "CCCCCCCCCCCCCCCCCCCC", &pki.fingerprint(), &fast_opts(), &mut Vec::new()).unwrap(), Outcome::Rejected);
    decider.join().unwrap();
    assert!(!c.identity_paths().key.exists());
    assert_eq!(Enrollment::load(&c.identity_paths()).unwrap().status, "rejected");

    // Still pending when the wait runs out; --resume picks it up later.
    hub.add_code("DDDDDDDDDDDDDDDDDDDD", WORKER);
    let d = tempfile::tempdir().unwrap();
    let c = tls_config(d.path(), &hub);
    let short = Options { wait: Duration::from_millis(200), ..fast_opts() };
    assert_eq!(enroll::enroll(&c, "DDDDDDDDDDDDDDDDDDDD", &pki.fingerprint(), &short, &mut Vec::new()).unwrap(), Outcome::StillPending);
    let pending = Enrollment::load(&c.identity_paths()).unwrap();
    assert_eq!(pending.status, "pending");
    assert_eq!(mode(&c.identity_paths().enrollment), 0o600, "the enrollment ID is a secret");
    // A second enroll refuses to overwrite the pending identity.
    let err = enroll::enroll(&c, "DDDDDDDDDDDDDDDDDDDD", &pki.fingerprint(), &short, &mut Vec::new()).unwrap_err();
    assert!(err.contains("--resume"), "{err}");
    assert!(enroll::resume(&c, Some(&other.fingerprint()), &short, &mut Vec::new()).unwrap_err().contains("differs"));
    let approver = hub.decide_when_pending(true);
    assert!(matches!(enroll::resume(&c, None, &fast_opts(), &mut Vec::new()).unwrap(), Outcome::Issued { .. }));
    approver.join().unwrap();
    Identity::load(&c.identity_paths(), WORKER).unwrap();
    // The pickup ID is gone: resuming again has nothing to do.
    assert!(enroll::resume(&c, None, &short, &mut Vec::new()).is_err());

    // An http:// config cannot enroll.
    let mut v: Value = serde_json::from_str(crate::config::tests::DOC_EXAMPLE).unwrap();
    v["state_dir"] = json!(d.path().join("s2"));
    let http = Config::parse(&v.to_string()).unwrap();
    assert!(enroll::enroll(&http, CODE, &pki.fingerprint(), &short, &mut Vec::new()).unwrap_err().contains("https://"));
}

#[test]
fn renewal_failures_keep_the_old_pair() {
    let pki = Arc::new(Pki::new());
    let hub = TlsHub::start(pki.clone());
    hub.state.lock().unwrap().issue_validity = Some((-20 * 3600, 4 * 3600));
    let dir = tempfile::tempdir().unwrap();
    let (config, _) = enrolled(dir.path(), &hub);
    let paths = IdentityPaths::new(&config.state_dir);
    let (key, cert) = (std::fs::read(&paths.key).unwrap(), std::fs::read(&paths.cert).unwrap());

    for wrong_key in [true, false] {
        {
            let mut s = hub.state.lock().unwrap();
            s.renew_wrong_key = wrong_key;
            s.renew_fails = !wrong_key;
        }
        let w = tls_worker(config.clone(), HostLauncher::default());
        let before = hub.requests().len();
        // The heartbeat still goes out, with the old certificate.
        w.heartbeat().unwrap();
        let reqs = hub.requests();
        assert_eq!(reqs[before].path, "/v1/devices/renew");
        assert_eq!(reqs.last().unwrap().path, "/v1/workers/heartbeat");
        assert_eq!(reqs.last().unwrap().peer_cert.as_deref(), Some(crate::identity::cert_from_pem(std::str::from_utf8(&cert).unwrap()).unwrap().as_ref()));
        assert_eq!(std::fs::read(&paths.key).unwrap(), key);
        assert_eq!(std::fs::read(&paths.cert).unwrap(), cert);
        assert!(!paths.key_next.exists() && !paths.cert_next.exists());
        // The next heartbeat waits before trying again.
        w.heartbeat().unwrap();
        assert_eq!(hub.requests().iter().skip(before).filter(|r| r.path == "/v1/devices/renew").count(), 1);
    }
}

#[test]
fn revoked_devices_and_wrong_identities_are_refused() {
    let pki = Arc::new(Pki::new());
    let hub = TlsHub::start(pki.clone());
    let dir = tempfile::tempdir().unwrap();
    let (config, _) = enrolled(dir.path(), &hub);
    let w = tls_worker(config.clone(), HostLauncher::default());
    w.heartbeat().unwrap();
    hub.state.lock().unwrap().revoked.insert(WORKER.into());
    assert!(matches!(w.heartbeat(), Err(HubError::Status(403, _))));

    // An identity enrolled under another worker_id is not loaded.
    let mut v: Value = serde_json::from_str(&std::fs::read_to_string(config.identity_paths().enrollment).unwrap()).unwrap();
    v["worker_id"] = json!("remote-b");
    std::fs::write(config.identity_paths().enrollment, v.to_string()).unwrap();
    assert!(Worker::connect(&config).err().unwrap().contains("remote-b"));

    // A CA file swapped after enrollment no longer matches the pin.
    v["worker_id"] = json!(WORKER);
    std::fs::write(config.identity_paths().enrollment, v.to_string()).unwrap();
    std::fs::write(config.identity_paths().ca, Pki::new().ca_pem).unwrap();
    assert!(Worker::connect(&config).err().unwrap().contains("pinned"));
}

// ------------------------------------------------------ memory forwarder ----

fn raw_request(addr: std::net::SocketAddr, text: &str) -> (u16, String) {
    let mut s = TcpStream::connect(addr).unwrap();
    s.set_read_timeout(Some(Duration::from_secs(10))).unwrap();
    s.write_all(text.as_bytes()).unwrap();
    let mut out = String::new();
    let _ = s.read_to_string(&mut out);
    let status = out.split_whitespace().nth(1).and_then(|c| c.parse().ok()).unwrap_or(0);
    (status, out)
}

fn memory_post(path: &str, auth: &str, body: &str) -> String {
    format!("POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: {auth}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len())
}

#[test]
fn memory_forwarder_filters_and_forwards_over_mtls() {
    let pki = Arc::new(Pki::new());
    let hub = TlsHub::start(pki.clone());
    let dir = tempfile::tempdir().unwrap();
    let (config, _) = enrolled(dir.path(), &hub);
    let id = Identity::load(&config.identity_paths(), WORKER).unwrap();
    let transport = Transport::tls(&config.hub_url, id.client_config().unwrap());
    let h = Hub::with_transport(transport.clone());
    h.leases.track("lease0001", Some(&util::unix_to_rfc3339(util::now_unix() + 600).unwrap()));
    let leases = h.leases.clone();
    let f = Forwarder::start(transport, MEMORY_TOKEN, leases.clone(), "lease0001").unwrap();
    let addr = f.local_addr();
    assert!(addr.ip().is_loopback());
    assert_eq!(f.url(), format!("http://127.0.0.1:{}", addr.port()));
    assert_eq!(f.destination(), Destination { host: "127.0.0.1".into(), port: addr.port() });
    let auth = format!("Bearer {MEMORY_TOKEN}");
    let before = hub.requests().len();

    for path in crate::memory_forward::PATHS {
        let (status, out) = raw_request(addr, &memory_post(path, &auth, r#"{"query": "parser"}"#));
        assert_eq!(status, 200, "{out}");
        assert!(out.contains(&format!("\"route\":\"{path}\"")) && out.contains(WORKER), "{out}");
    }
    let forwarded: Vec<_> = hub.requests().into_iter().skip(before).collect();
    assert_eq!(forwarded.len(), 3);
    for r in &forwarded {
        assert_eq!(r.peer_cn.as_deref(), Some(WORKER), "forwarded over mutual TLS");
        assert_eq!(r.authorization.as_deref(), Some(auth.as_str()), "the lease token is passed through");
        assert_eq!(r.body, json!({"query": "parser"}));
    }

    // Refusals never reach the hub.
    let refused = [
        memory_post("/v1/leases/claim", &auth, "{}"),
        memory_post("/v1/workers/heartbeat", &auth, "{}"),
        memory_post("/v1/devices/renew", &auth, "{}"),
        memory_post("/v1/memory/search?x=1", &auth, "{}"),
        memory_post("/v1/memory/search", "Bearer lease0001.wrong", "{}"),
        format!("GET /v1/memory/search HTTP/1.1\r\nAuthorization: {auth}\r\n\r\n"),
        "CONNECT 127.0.0.1:1 HTTP/1.1\r\n\r\n".to_string(),
        format!("POST http://127.0.0.1:{}/v1/memory/search HTTP/1.1\r\nAuthorization: {auth}\r\nContent-Length: 2\r\n\r\n{{}}", hub.port),
    ];
    for r in &refused {
        assert_eq!(raw_request(addr, r).0, 403, "{r}");
    }
    let (status, _) = raw_request(addr, &format!("POST /v1/memory/handoffs HTTP/1.1\r\nAuthorization: {auth}\r\nContent-Length: 2000000\r\n\r\n"));
    assert_eq!(status, 413);
    assert_eq!(raw_request(addr, "garbage\r\n\r\n").0, 400);
    assert_eq!(hub.requests().len(), before + 3, "nothing else was forwarded");

    // Once the lease is lost, nothing is forwarded.
    leases.mark_lost("lease0001");
    assert_eq!(raw_request(addr, &memory_post("/v1/memory/search", &auth, "{}")).0, 403);
    assert_eq!(hub.requests().len(), before + 3);

    // It stops with the job.
    drop(f);
    assert!(TcpStream::connect_timeout(&addr, Duration::from_millis(500)).is_err(), "the forwarder port must be closed");
}

/// (local address, port) of every LISTEN socket of this process.
fn own_listeners() -> Vec<(std::net::IpAddr, u16)> {
    listeners_of(std::process::id())
}

#[test]
fn tls_job_uses_the_forwarder_and_listens_only_on_loopback() {
    let pki = Arc::new(Pki::new());
    let hub = TlsHub::start(pki.clone());
    let dir = tempfile::tempdir().unwrap();
    let (mut config, _) = enrolled(dir.path(), &hub);
    config.keep_jobs = true;
    config.adapters[0].simulate = Some(crate::config::Simulate { rate_limited: None, sleep_seconds: Some(2) });
    let launcher = HostLauncher::default();
    let w = Arc::new(tls_worker(config, launcher.clone()));
    let mut c = claim(WORKER, 600);
    c["memory_token"] = json!(MEMORY_TOKEN);
    let job = {
        let w = w.clone();
        std::thread::spawn(move || w.run_claim(serde_json::from_value(c).unwrap()))
    };
    // While the agent runs: the forwarder is the agent's only destination.
    let started = Instant::now();
    while launcher.specs.lock().unwrap().is_empty() {
        assert!(started.elapsed() < Duration::from_secs(10), "the job did not start");
        std::thread::sleep(Duration::from_millis(20));
    }
    let spec = launcher.specs.lock().unwrap()[0].clone();
    let Egress::Allow(dests) = &spec.egress else { panic!("{:?}", spec.egress) };
    assert_eq!(dests.len(), 1);
    assert_eq!(dests[0].host, "127.0.0.1");
    assert_ne!(dests[0].port, hub.port, "the agent never reaches the hub directly");
    let listeners = own_listeners();
    assert!(listeners.iter().any(|(ip, port)| ip.is_loopback() && *port == dests[0].port), "{listeners:?}");
    let job_json: Value = serde_json::from_str(&std::fs::read_to_string(spec.job_dir.join("job.json")).unwrap()).unwrap();
    assert_eq!(job_json["hub_url"], json!(format!("http://127.0.0.1:{}", dests[0].port)));
    assert!(spec.env.contains(&("RELAY_LEASE_TOKEN".into(), MEMORY_TOKEN.into())));
    // The forwarder answers the agent while the job runs.
    let fwd: std::net::SocketAddr = format!("127.0.0.1:{}", dests[0].port).parse().unwrap();
    assert_eq!(raw_request(fwd, &memory_post("/v1/memory/search", &format!("Bearer {MEMORY_TOKEN}"), r#"{"query":"x"}"#)).0, 200);

    // Every listening socket of the worker process is loopback.
    for (ip, port) in &listeners {
        assert!(ip.is_loopback(), "non-loopback listener {ip}:{port}");
    }

    let r = job.join().unwrap();
    assert_eq!(r.terminal.as_ref().unwrap()["type"], "result", "{:?}", r.terminal);
    // The forwarder stopped with the job.
    assert!(TcpStream::connect_timeout(&fwd, Duration::from_millis(500)).is_err());
    assert!(own_listeners().iter().all(|(ip, _)| ip.is_loopback()));
    // Events went over mutual TLS.
    let events: Vec<_> = hub.requests().into_iter().filter(|r| r.path.ends_with("/events")).collect();
    assert!(!events.is_empty() && events.iter().all(|e| e.peer_cn.as_deref() == Some(WORKER) && e.authorization.is_none()));
    for r in hub.requests() {
        assert!(!r.body.to_string().contains("0123456789abcdef0123456789abcdef"), "memory token leaked to {}", r.path);
    }
}

// ------------------------------------------------------------ lease loss ----

fn http_worker(hub: &FakeHub, dir: &Path, sleep: u64) -> Worker {
    std::fs::write(dir.join("token"), "worker-token-ABCDEFGHIJ\n").unwrap();
    let v = json!({
        "worker_id": "test-worker", "hub_url": hub.url, "token_file": dir.join("token"), "state_dir": dir.join("state"),
        "projects": {"demo": {}},
        "adapters": [{"adapter": "claude-code", "kind": "mock", "account_alias": "personal", "simulate": {"sleep_seconds": sleep}}],
    });
    let config = Config::parse(&v.to_string()).unwrap();
    Worker::new(config, "worker-token-ABCDEFGHIJ".into(), Box::new(HostLauncher::default()), fast(), Ok(()))
}

fn alive(pgid: i32) -> bool {
    #[cfg(target_os = "macos")]
    return !crate::testutil::macproc::live_in_group(pgid).is_empty();
    #[cfg(not(target_os = "macos"))]
    std::fs::read_dir("/proc").unwrap().flatten().any(|e| {
        let Ok(pid) = e.file_name().to_string_lossy().parse::<i32>() else { return false };
        let Ok(stat) = std::fs::read_to_string(format!("/proc/{pid}/stat")) else { return false };
        let Some(close) = stat.rfind(')') else { return false };
        let f: Vec<&str> = stat[close + 2..].split_whitespace().collect();
        f.len() > 2 && f[2].parse::<i32>().ok() == Some(pgid) && f[0] != "Z" && f[0] != "X"
    })
}

#[test]
fn an_unreachable_hub_mid_job_loses_the_lease_and_nothing_more_is_sent() {
    let hub = FakeHub::start();
    let dir = tempfile::tempdir().unwrap();
    let w = Arc::new(http_worker(&hub, dir.path(), 30));
    // A 2 second lease, renewed every 400 ms while the hub answers.
    let job = {
        let w = w.clone();
        std::thread::spawn(move || w.run_claim(serde_json::from_value(claim("test-worker", 2)).unwrap()))
    };
    std::thread::sleep(Duration::from_millis(1500));
    let renewed = hub.events().iter().filter(|e| e["type"] == "renew").count();
    assert!(renewed >= 2, "renewals while the hub was up: {renewed}");
    // The network goes away. Renewals now fail with transport errors.
    let down_at = Instant::now();
    hub.behavior.lock().unwrap().down = true;
    std::thread::sleep(Duration::from_millis(100)); // let a request already in flight land
    let sent_before = hub.requests.lock().unwrap().len();
    // Bring the hub back once the lease must be lost, while the job may still be stopping.
    let back = {
        let b = hub.behavior.clone();
        std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(2600));
            b.lock().unwrap().down = false;
        })
    };
    let r = job.join().unwrap();
    let took = down_at.elapsed();
    back.join().unwrap();
    std::thread::sleep(Duration::from_millis(800));
    assert!(took < Duration::from_secs(6), "the job ran {took:?} after the hub went away");
    assert!(r.stopped_by_hub, "the lease is lost");
    assert!(r.terminal.is_none(), "results are discarded: {:?}", r.terminal);
    assert!(!alive(r.host_pid.unwrap()), "the agent was killed");
    // Nothing reached the hub after it went down: no failure, no result, no
    // late renewals or uploads once it came back.
    assert_eq!(hub.requests.lock().unwrap().len(), sent_before, "{:?}", hub.events());
    assert!(hub.events().iter().all(|e| e["type"] == "renew" || e["type"] == "progress"));
}

#[test]
fn a_locally_lost_lease_sends_nothing_even_when_the_hub_answers() {
    let hub = FakeHub::start();
    let h = Hub::new(&hub.url, "worker-token-ABCDEFGHIJ");
    h.leases.track("lease0001", Some(&util::unix_to_rfc3339(util::now_unix() - 1).unwrap()));
    let body = json!({"type": "result"});
    assert!(matches!(h.event("lease0001", &body), Err(HubError::LeaseGone(_))));
    assert!(matches!(h.artifact("lease0001", "patch", "x"), Err(HubError::LeaseGone(_))));
    assert!(hub.requests.lock().unwrap().is_empty());
    // A refusal from the hub makes the lease lost too.
    h.leases.track("lease0002", Some(&util::unix_to_rfc3339(util::now_unix() + 600).unwrap()));
    hub.behavior.lock().unwrap().refuse_renew = true;
    assert!(matches!(h.event("lease0002", &json!({"type": "renew"})), Err(HubError::LeaseGone(_))));
    hub.behavior.lock().unwrap().refuse_renew = false;
    assert!(matches!(h.event("lease0002", &json!({"type": "renew"})), Err(HubError::LeaseGone(_))));
    assert_eq!(hub.requests.lock().unwrap().len(), 1);
    // Untracked leases are left to the hub.
    assert!(h.event("other", &json!({"type": "progress"})).is_ok());
}

// ------------------------------------------------ real sandbox, end to end ----

/// The relay-worker binary cargo builds next to the test binary (it is the
/// sandbox's init).
fn init_exe() -> std::path::PathBuf {
    let exe = std::env::current_exe().unwrap();
    // Cargo's build directory layout differs between versions: look upwards.
    let bin = exe.ancestors().map(|d| d.join("relay-worker")).find(|b| b.is_file());
    bin.expect("build the relay-worker binary first")
}

#[test]
fn a_sandboxed_agent_reaches_memory_only_through_the_forwarder() {
    use crate::sandbox::{Limits, SandboxSpec};
    let pki = Arc::new(Pki::new());
    let hub = TlsHub::start(pki.clone());
    let dir = tempfile::tempdir().unwrap();
    let (config, _) = enrolled(dir.path(), &hub);
    let id = Identity::load(&config.identity_paths(), WORKER).unwrap();
    let transport = Transport::tls(&config.hub_url, id.client_config().unwrap());
    let h = Hub::with_transport(transport.clone());
    h.leases.track("lease0001", Some(&util::unix_to_rfc3339(util::now_unix() + 600).unwrap()));
    let f = Forwarder::start(transport, MEMORY_TOKEN, h.leases.clone(), "lease0001").unwrap();
    let (work, job) = (dir.path().join("work"), dir.path().join("job"));
    std::fs::create_dir(&work).unwrap();
    std::fs::create_dir(&job).unwrap();
    std::fs::write(job.join("job.json"), json!({"hub_url": f.url()}).to_string()).unwrap();
    // The sandbox refuses host uid 0, so a root test run maps the agent to 65534.
    let ids = (unsafe { libc::geteuid() } == 0).then_some(65534u32);
    if ids.is_some() {
        for p in [dir.path(), work.as_path(), job.as_path()] {
            std::os::unix::fs::chown(p, Some(65534), Some(65534)).unwrap();
        }
    }
    let code = format!(
        r#"
import json, os, urllib.request, urllib.error
hub = json.load(open("/job/job.json"))["hub_url"]
opener = urllib.request.build_opener(urllib.request.ProxyHandler({{"http": os.environ["HTTP_PROXY"]}}))
def post(url, path):
    req = urllib.request.Request(url + path, data=b'{{"query": "parser"}}', method="POST",
        headers={{"Authorization": "Bearer " + os.environ["RELAY_LEASE_TOKEN"], "Content-Type": "application/json"}})
    try:
        r = opener.open(req, timeout=10); return [r.status, json.loads(r.read())]
    except urllib.error.HTTPError as e:
        return [e.code, None]
    except OSError as e:
        return [type(e).__name__, None]
print(json.dumps({{"search": post(hub, "/v1/memory/search"), "claim": post(hub, "/v1/leases/claim"),
  "direct_hub": post("http://127.0.0.1:{hub_port}", "/v1/memory/search")}}))
"#,
        hub_port = hub.port
    );
    let spec = SandboxSpec {
        work_dir: work,
        job_dir: job,
        home_dir: None,
        ro_binds: ["/usr", "/lib", "/lib64", "/bin", "/etc/alternatives"].iter().map(|p| (p.into(), p.into())).collect(),
        argv: vec!["python3".into(), "-I".into(), "-c".into(), code],
        env: vec![
            ("PATH".into(), "/usr/local/bin:/usr/bin:/bin".into()),
            ("HOME".into(), "/home/agent".into()),
            ("HTTP_PROXY".into(), crate::supervisor::PROXY_URL.into()),
            ("RELAY_LEASE_TOKEN".into(), MEMORY_TOKEN.into()),
        ],
        cwd: None,
        egress: Egress::Allow(vec![f.destination()]),
        limits: Limits::default(),
        host_uid: ids,
        host_gid: ids,
        init_exe: Some(init_exe()),
        session: None,
        broker: None,
    };
    let mut running = crate::sandbox::spawn(&spec).expect("spawn sandbox");
    let mut stdout = running.stdout().unwrap();
    let mut stderr = running.stderr().unwrap();
    let err_thread = std::thread::spawn(move || { let mut e = String::new(); let _ = stderr.read_to_string(&mut e); e });
    let mut out = String::new();
    stdout.read_to_string(&mut out).unwrap();
    let code = running.wait_timeout(Duration::from_secs(60)).unwrap();
    let err = err_thread.join().unwrap();
    assert_eq!(code, Some(0), "{out}{err}");
    let v: Value = serde_json::from_str(out.trim()).unwrap_or_else(|e| panic!("{out:?}: {e}"));
    assert_eq!(v["search"], json!([200, {"route": "/v1/memory/search", "worker": WORKER}]), "{v}");
    assert_eq!(v["claim"][0], 403, "non-memory routes are refused by the forwarder: {v}");
    assert_eq!(v["direct_hub"][0], 403, "the hub itself is not an allowed destination: {v}");
    assert_eq!(running.denied_destinations(), vec![format!("127.0.0.1:{}", hub.port)]);
    let forwarded: Vec<_> = hub.requests().into_iter().filter(|r| r.path.starts_with("/v1/memory/") || r.path == "/v1/leases/claim").collect();
    assert_eq!(forwarded.len(), 1, "{forwarded:?}");
    assert_eq!(forwarded[0].peer_cn.as_deref(), Some(WORKER));
}

/// LISTEN sockets of another process, from /proc/<pid>/fd and /proc/<pid>/net/tcp{,6}.
#[cfg(target_os = "macos")]
fn listeners_of(pid: u32) -> Vec<(std::net::IpAddr, u16)> {
    crate::testutil::macproc::listeners_of(pid)
}

#[cfg(not(target_os = "macos"))]
fn listeners_of(pid: u32) -> Vec<(std::net::IpAddr, u16)> {
    let inodes: std::collections::HashSet<u64> = std::fs::read_dir(format!("/proc/{pid}/fd"))
        .map(|d| {
            d.flatten()
                .filter_map(|e| std::fs::read_link(e.path()).ok())
                .filter_map(|l| l.to_string_lossy().strip_prefix("socket:[")?.strip_suffix(']')?.parse().ok())
                .collect()
        })
        .unwrap_or_default();
    let mut out = vec![];
    for (file, v6) in [(format!("/proc/{pid}/net/tcp"), false), (format!("/proc/{pid}/net/tcp6"), true)] {
        let Ok(text) = std::fs::read_to_string(file) else { continue };
        for line in text.lines().skip(1) {
            let f: Vec<&str> = line.split_whitespace().collect();
            if f.len() < 10 || f[3] != "0A" || !inodes.contains(&f[9].parse().unwrap_or(0)) {
                continue;
            }
            let (addr, port) = f[1].split_once(':').unwrap();
            let port = u16::from_str_radix(port, 16).unwrap();
            let ip: std::net::IpAddr = if v6 {
                let mut bytes = [0u8; 16];
                for i in 0..4 {
                    let word = u32::from_str_radix(&addr[i * 8..i * 8 + 8], 16).unwrap();
                    bytes[i * 4..i * 4 + 4].copy_from_slice(&word.to_ne_bytes());
                }
                std::net::Ipv6Addr::from(bytes).into()
            } else {
                std::net::Ipv4Addr::from(u32::from_str_radix(addr, 16).unwrap().to_ne_bytes()).into()
            };
            out.push((ip, port));
        }
    }
    out
}

#[test]
fn the_worker_binary_listens_only_on_loopback_during_a_tls_job() {
    let pki = Arc::new(Pki::new());
    let hub = TlsHub::start(pki.clone());
    let dir = tempfile::tempdir().unwrap();
    let _ = enrolled(dir.path(), &hub);
    let mut v = crate::testpki::tls_config_json(dir.path(), &hub.url, WORKER, None);
    v["projects"] = json!({"demo": {}});
    v["adapters"][0]["simulate"] = json!({"sleep_seconds": 3});
    let cfg_path = dir.path().join("worker.json");
    std::fs::write(&cfg_path, v.to_string()).unwrap();
    let mut c = claim(WORKER, 600);
    c["memory_token"] = json!(MEMORY_TOKEN);
    hub.state.lock().unwrap().claim = Some(c);

    let child = std::process::Command::new(init_exe())
        .args(["run-once", "--config"])
        .arg(&cfg_path)
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .unwrap();
    let pid = child.id();
    // Wait until the job runs (the agent sent progress), then look.
    let started = Instant::now();
    let mut seen = vec![];
    while started.elapsed() < Duration::from_secs(20) {
        if hub.requests().iter().any(|r| r.path.ends_with("/events")) {
            seen = listeners_of(pid);
            break;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    let out = child.wait_with_output().unwrap();
    let stdout = String::from_utf8_lossy(&out.stdout);
    assert!(out.status.success(), "{stdout}\n{}", String::from_utf8_lossy(&out.stderr));
    let report: Value = serde_json::from_str(&stdout).unwrap_or_else(|e| panic!("{stdout}: {e}"));
    assert_eq!(report["terminal"]["type"], "result", "{report}");
    assert!(!seen.is_empty(), "the memory forwarder should be listening during the job");
    for (ip, port) in &seen {
        assert!(ip.is_loopback(), "the worker listens on {ip}:{port}");
    }
    assert!(hub.requests().iter().filter(|r| r.path != "/v1/enroll" && !r.path.starts_with("/v1/enroll/")).all(|r| r.peer_cn.as_deref() == Some(WORKER)));
}
