//! TEST ONLY: a hub CA and certificates made with the openssl command line
//! tool, and [`TlsHub`], an in-process rustls server that emulates the hub's
//! worker listener (enrollment, pickup, renewal and the mutual TLS worker
//! routes) closely enough to test the worker side of docs/pairing-protocol.md
//! without the Python hub.

/// The test CA needs full OpenSSL (`openssl ca`, -addext). macOS ships LibreSSL as
/// /usr/bin/openssl, so tests there use Homebrew's OpenSSL 3 when it is installed.
fn test_openssl() -> &'static str {
    const BREW: &str = "/opt/homebrew/opt/openssl@3/bin/openssl";
    if cfg!(target_os = "macos") && std::path::Path::new(BREW).exists() { BREW } else { crate::identity::OPENSSL }
}
use rustls::pki_types::{CertificateDer, PrivateKeyDer};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};

pub fn openssl(args: &[&str], cwd: &Path) -> Vec<u8> {
    let out = Command::new(test_openssl())
        .args(args)
        .current_dir(cwd)
        .env_clear()
        .env("PATH", "/usr/bin:/bin")
        .env("OPENSSL_CONF", "/dev/null")
        .stdin(Stdio::null())
        .output()
        .unwrap();
    assert!(out.status.success(), "openssl {args:?}: {}", String::from_utf8_lossy(&out.stderr));
    out.stdout
}

fn pem_cert(pem: &str) -> CertificateDer<'static> {
    crate::identity::cert_from_pem(pem).unwrap()
}

fn pem_key(pem: &str) -> PrivateKeyDer<'static> {
    rustls_pemfile::private_key(&mut pem.as_bytes()).unwrap().unwrap()
}

fn random_hex(n: usize) -> String {
    let mut b = vec![0u8; n];
    std::fs::File::open("/dev/urandom").unwrap().read_exact(&mut b).unwrap();
    b.iter().map(|x| format!("{x:02x}")).collect()
}

fn asn1_time(unix: i64) -> String {
    let t = time::OffsetDateTime::from_unix_timestamp(unix).unwrap();
    format!("{:04}{:02}{:02}{:02}{:02}{:02}Z", t.year(), t.month() as u8, t.day(), t.hour(), t.minute(), t.second())
}

pub struct ServerOpts {
    pub dns: String,
    pub ip: Option<String>,
}

impl Default for ServerOpts {
    fn default() -> Self {
        Self { dns: crate::tls::HUB_SERVER_NAME.into(), ip: Some("127.0.0.1".into()) }
    }
}

pub struct ServerCert {
    /// [leaf, CA]
    pub chain: Vec<CertificateDer<'static>>,
    pub key: PrivateKeyDer<'static>,
}

pub struct Device {
    pub key_pem: String,
    pub cert_pem: String,
    pub cert_der: CertificateDer<'static>,
}

impl Device {
    pub fn key(&self) -> PrivateKeyDer<'static> {
        pem_key(&self.key_pem)
    }
}

/// A CA in a temporary directory. `openssl ca` keeps a database there, so
/// signing is serialized.
pub struct Pki {
    pub dir: tempfile::TempDir,
    pub ca_pem: String,
    pub ca_der: CertificateDer<'static>,
    lock: Mutex<()>,
}

const CA_CONF: &str = "[ca]\ndefault_ca = hubca\n[hubca]\ndatabase = ./index.txt\nnew_certs_dir = ./issued\n\
serial = ./serial\ndefault_md = sha256\npolicy = pol\nunique_subject = no\ncopy_extensions = none\n\
[pol]\ncommonName = supplied\n";

impl Pki {
    pub fn new() -> Self {
        let dir = tempfile::tempdir().unwrap();
        let d = dir.path();
        openssl(&["genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", "ca.key"], d);
        openssl(
            &["req", "-x509", "-new", "-key", "ca.key", "-subj", "/CN=Agent Relay test hub CA", "-days", "3650", "-sha256",
              "-config", "/dev/null", "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
              "-out", "ca.pem"],
            d,
        );
        std::fs::write(d.join("index.txt"), "").unwrap();
        std::fs::write(d.join("serial"), format!("{}\n", random_hex(16))).unwrap();
        std::fs::create_dir(d.join("issued")).unwrap();
        let ca_pem = std::fs::read_to_string(d.join("ca.pem")).unwrap();
        let ca_der = pem_cert(&ca_pem);
        Self { dir, ca_pem, ca_der, lock: Mutex::new(()) }
    }

    pub fn fingerprint(&self) -> String {
        crate::tls::fingerprint(&self.ca_der)
    }

    fn path(&self) -> &Path {
        self.dir.path()
    }

    /// Sign a CSR with `openssl ca`. `ext` is the extension section body.
    fn sign(&self, csr_pem: &str, ext: &str, not_before: i64, not_after: i64) -> String {
        let _g = self.lock.lock().unwrap();
        let id = random_hex(8);
        let d = self.path();
        std::fs::write(d.join(format!("{id}.csr")), csr_pem).unwrap();
        std::fs::write(d.join(format!("{id}.cnf")), format!("{CA_CONF}[ext]\n{ext}\n")).unwrap();
        std::fs::write(d.join("serial"), format!("{}\n", random_hex(16))).unwrap();
        let (cnf, csr, out) = (format!("{id}.cnf"), format!("{id}.csr"), format!("{id}.pem"));
        let (sd, ed) = (asn1_time(not_before), asn1_time(not_after));
        openssl(
            &["ca", "-batch", "-notext", "-config", &cnf, "-cert", "ca.pem", "-keyfile", "ca.key", "-in", &csr, "-out", &out,
              "-startdate", &sd, "-enddate", &ed, "-extensions", "ext"],
            d,
        );
        std::fs::read_to_string(d.join(out)).unwrap()
    }

    /// A device certificate as the hub issues it: CN = worker_id, URI SAN,
    /// clientAuth only. Validity defaults to the next 24 hours.
    pub fn sign_device(&self, csr_pem: &str, worker_id: &str, validity: Option<(i64, i64)>) -> String {
        let now = crate::util::now_unix();
        let (nb, na) = validity.unwrap_or((now - 60, now + 86_400));
        let ext = format!(
            "basicConstraints = critical,CA:FALSE\nkeyUsage = critical,digitalSignature\nextendedKeyUsage = clientAuth\n\
             subjectAltName = URI:relay://worker/{worker_id}"
        );
        self.sign(csr_pem, &ext, nb, na)
    }

    fn new_key_and_csr(&self, cn: &str) -> (String, String) {
        let d = self.path();
        let id = random_hex(8);
        let key = format!("{id}.key");
        openssl(&["genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", &key], d);
        std::fs::write(d.join("req.cnf"), crate::identity::req_config(cn)).unwrap();
        let csr = openssl(&["req", "-new", "-key", &key, "-subj", &format!("/CN={cn}"), "-config", "req.cnf"], d);
        (std::fs::read_to_string(d.join(key)).unwrap(), String::from_utf8(csr).unwrap())
    }

    pub fn device(&self, worker_id: &str, validity: Option<(i64, i64)>) -> Device {
        let (key_pem, csr_pem) = self.new_key_and_csr(worker_id);
        let cert_pem = self.sign_device(&csr_pem, worker_id, validity);
        Device { cert_der: pem_cert(&cert_pem), key_pem, cert_pem }
    }

    pub fn server(&self, opts: ServerOpts) -> ServerCert {
        let (key_pem, csr) = self.new_key_and_csr("relay hub");
        let mut san = format!("DNS:{}", opts.dns);
        if let Some(ip) = &opts.ip {
            san.push_str(&format!(",IP:{ip}"));
        }
        let ext = format!(
            "basicConstraints = critical,CA:FALSE\nkeyUsage = critical,digitalSignature\nextendedKeyUsage = serverAuth\nsubjectAltName = {san}"
        );
        let now = crate::util::now_unix();
        let pem = self.sign(&csr, &ext, now - 60, now + 90 * 86_400);
        ServerCert { chain: vec![pem_cert(&pem), self.ca_der.clone()], key: pem_key(&key_pem) }
    }

    /// A self-signed server certificate for relay-hub (no CA at all).
    pub fn self_signed_server() -> Vec<CertificateDer<'static>> {
        Self::self_signed_server_with_key().0
    }

    pub fn self_signed_server_with_key() -> (Vec<CertificateDer<'static>>, PrivateKeyDer<'static>) {
        let dir = tempfile::tempdir().unwrap();
        let d = dir.path();
        openssl(&["genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", "k.pem"], d);
        openssl(
            &["req", "-x509", "-new", "-key", "k.pem", "-subj", "/CN=relay-hub", "-days", "2", "-config", "/dev/null",
              "-addext", "subjectAltName=DNS:relay-hub,IP:127.0.0.1", "-addext", "extendedKeyUsage=serverAuth", "-out", "c.pem"],
            d,
        );
        let cert = pem_cert(&std::fs::read_to_string(d.join("c.pem")).unwrap());
        (vec![cert], pem_key(&std::fs::read_to_string(d.join("k.pem")).unwrap()))
    }
}

/// The SPKI fingerprint of a CSR computed with openssl, independently of
/// the worker's DER code.
pub fn openssl_csr_fingerprint(csr_pem: &str) -> String {
    let dir = tempfile::tempdir().unwrap();
    std::fs::write(dir.path().join("r.csr"), csr_pem).unwrap();
    let pubkey = openssl(&["req", "-in", "r.csr", "-noout", "-pubkey"], dir.path());
    std::fs::write(dir.path().join("pub.pem"), pubkey).unwrap();
    let der = openssl(&["pkey", "-pubin", "-in", "pub.pem", "-outform", "DER"], dir.path());
    format!("sha256:{}", crate::util::sha256_hex(&der))
}

fn openssl_csr_cn(csr_pem: &str) -> String {
    let dir = tempfile::tempdir().unwrap();
    std::fs::write(dir.path().join("r.csr"), csr_pem).unwrap();
    let out = String::from_utf8(openssl(&["req", "-in", "r.csr", "-noout", "-subject", "-nameopt", "multiline"], dir.path())).unwrap();
    out.lines().find_map(|l| l.trim().strip_prefix("commonName").map(|v| v.trim_start_matches([' ', '=']).trim().to_string())).unwrap_or_default()
}

// ------------------------------------------------------------- TLS hub ----

#[derive(Debug, Clone)]
pub struct HubRequest {
    pub method: String,
    pub path: String,
    /// CN of the client certificate, when one was presented.
    pub peer_cn: Option<String>,
    pub peer_cert: Option<Vec<u8>>,
    pub authorization: Option<String>,
    pub body: Value,
}

#[derive(Debug, Clone)]
pub struct PendingEnrollment {
    pub worker_id: String,
    pub csr_pem: String,
    pub device_fingerprint: String,
    /// pending | approved | rejected | expired | picked
    pub status: String,
}

#[derive(Default)]
pub struct HubState {
    /// Pairing codes (canonical form) -> worker_id. Burned on first use.
    pub codes: HashMap<String, String>,
    pub enrollments: HashMap<String, PendingEnrollment>,
    /// Validity of certificates issued at pickup, relative to now.
    pub issue_validity: Option<(i64, i64)>,
    /// Answer renewals with a certificate for some other key.
    pub renew_wrong_key: bool,
    /// Answer renewals with 500.
    pub renew_fails: bool,
    pub revoked: HashSet<String>,
    pub claim: Option<Value>,
    pub requests: Vec<HubRequest>,
}

pub struct TlsHub {
    pub url: String,
    pub port: u16,
    pub state: Arc<Mutex<HubState>>,
    pub pki: Arc<Pki>,
}

impl TlsHub {
    pub fn start(pki: Arc<Pki>) -> Self {
        let server = pki.server(ServerOpts::default());
        Self::start_with(pki, server.chain, server.key)
    }

    /// Serve with an explicit server chain (to test bad chains).
    pub fn start_with(pki: Arc<Pki>, chain: Vec<CertificateDer<'static>>, key: PrivateKeyDer<'static>) -> Self {
        let mut roots = rustls::RootCertStore::empty();
        roots.add(pki.ca_der.clone()).unwrap();
        let verifier = rustls::server::WebPkiClientVerifier::builder_with_provider(Arc::new(roots), crate::tls::provider())
            .allow_unauthenticated()
            .build()
            .unwrap();
        let config = rustls::ServerConfig::builder_with_provider(crate::tls::provider())
            .with_protocol_versions(&[&rustls::version::TLS13])
            .unwrap()
            .with_client_cert_verifier(verifier)
            .with_single_cert(chain, key)
            .unwrap();
        let config = Arc::new(config);
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let state: Arc<Mutex<HubState>> = Arc::default();
        let (st, p) = (state.clone(), pki.clone());
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(stream) = stream else { continue };
                let (st, p, config) = (st.clone(), p.clone(), config.clone());
                std::thread::spawn(move || serve_one(stream, config, &st, &p));
            }
        });
        Self { url: format!("https://127.0.0.1:{port}"), port, state, pki }
    }

    pub fn add_code(&self, code: &str, worker_id: &str) {
        self.state.lock().unwrap().codes.insert(code.into(), worker_id.into());
    }

    pub fn requests(&self) -> Vec<HubRequest> {
        self.state.lock().unwrap().requests.clone()
    }

    /// Wait for one pending enrollment and decide it, as the owner would
    /// after comparing fingerprints. Returns the fingerprint the hub showed.
    pub fn decide_when_pending(&self, approve: bool) -> std::thread::JoinHandle<Option<String>> {
        let st = self.state.clone();
        std::thread::spawn(move || {
            for _ in 0..400 {
                {
                    let mut s = st.lock().unwrap();
                    if let Some(e) = s.enrollments.values_mut().find(|e| e.status == "pending") {
                        e.status = if approve { "approved" } else { "rejected" }.into();
                        return Some(e.device_fingerprint.clone());
                    }
                }
                std::thread::sleep(std::time::Duration::from_millis(25));
            }
            None
        })
    }
}

fn serve_one(tcp: std::net::TcpStream, config: Arc<rustls::ServerConfig>, state: &Mutex<HubState>, pki: &Pki) {
    let _ = tcp.set_read_timeout(Some(std::time::Duration::from_secs(10)));
    let Ok(conn) = rustls::ServerConnection::new(config) else { return };
    let mut tls = rustls::StreamOwned::new(conn, tcp);
    // Complete the handshake before reading so peer certificates are known.
    while tls.conn.is_handshaking() {
        if tls.conn.complete_io(&mut tls.sock).is_err() {
            return;
        }
    }
    let peer_cert = tls.conn.peer_certificates().and_then(|c| c.first()).map(|c| c.as_ref().to_vec());
    let peer_cn = peer_cert.as_ref().and_then(|c| {
        let info = crate::der::cert_info(c).ok()?;
        crate::der::common_name(info.subject).ok()
    });
    let mut reader = BufReader::new(&mut tls);
    let mut line = String::new();
    if reader.read_line(&mut line).is_err() {
        return;
    }
    let mut parts = line.split_whitespace();
    let (method, path) = (parts.next().unwrap_or("").to_string(), parts.next().unwrap_or("").to_string());
    let (mut len, mut authorization) = (0usize, None);
    loop {
        let mut h = String::new();
        if reader.read_line(&mut h).is_err() || h.trim().is_empty() {
            break;
        }
        let (k, v) = h.split_once(':').unwrap_or(("", ""));
        match k.trim().to_ascii_lowercase().as_str() {
            "content-length" => len = v.trim().parse().unwrap_or(0),
            "authorization" => authorization = Some(v.trim().to_string()),
            _ => {}
        }
    }
    let mut raw = vec![0; len];
    let _ = reader.read_exact(&mut raw);
    drop(reader);
    let body: Value = serde_json::from_slice(&raw).unwrap_or(Value::Null);
    let req = HubRequest { method: method.clone(), path: path.clone(), peer_cn: peer_cn.clone(), peer_cert, authorization, body: body.clone() };
    state.lock().unwrap().requests.push(req.clone());
    let (status, answer) = route(&req, state, pki);
    let text = answer.to_string();
    let _ = write!(
        tls,
        "HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{text}",
        text.len()
    );
    tls.conn.send_close_notify();
    let _ = tls.flush();
}

fn route(req: &HubRequest, state: &Mutex<HubState>, pki: &Pki) -> (u16, Value) {
    let forbidden = (403, json!({"detail": "Forbidden"}));
    let path = req.path.as_str();
    if req.method == "POST" && path == "/v1/enroll" {
        let code = req.body["code"].as_str().unwrap_or("").to_string();
        let csr = req.body["csr_pem"].as_str().unwrap_or("").to_string();
        let mut s = state.lock().unwrap();
        let Some(worker_id) = s.codes.remove(&code) else { return forbidden };
        if openssl_csr_cn(&csr) != worker_id {
            return forbidden;
        }
        let id = random_hex(16);
        let fp = openssl_csr_fingerprint(&csr);
        s.enrollments.insert(id.clone(), PendingEnrollment { worker_id, csr_pem: csr, device_fingerprint: fp.clone(), status: "pending".into() });
        let expires = crate::util::unix_to_rfc3339(crate::util::now_unix() + 600).unwrap();
        return (200, json!({"enrollment_id": id, "device_fingerprint": fp, "expires_at": expires}));
    }
    if req.method == "GET" {
        if let Some(id) = path.strip_prefix("/v1/enroll/") {
            let mut s = state.lock().unwrap();
            let validity = s.issue_validity.map(|(a, b)| (crate::util::now_unix() + a, crate::util::now_unix() + b));
            let Some(e) = s.enrollments.get_mut(id) else { return (404, json!({"detail": "Unknown enrollment"})) };
            return match e.status.as_str() {
                "pending" => (200, json!({"status": "pending"})),
                "approved" => {
                    e.status = "picked".into();
                    let cert = pki.sign_device(&e.csr_pem, &e.worker_id, validity);
                    (200, json!({"status": "issued", "certificate_pem": cert, "ca_pem": pki.ca_pem}))
                }
                "rejected" => (200, json!({"status": "rejected"})),
                "expired" => (200, json!({"status": "expired"})),
                _ => (404, json!({"detail": "Unknown enrollment"})),
            };
        }
    }
    // Everything else needs a device certificate that is not revoked.
    let Some(cn) = req.peer_cn.clone() else { return forbidden };
    if state.lock().unwrap().revoked.contains(&cn) {
        return forbidden;
    }
    if path == "/v1/devices/renew" {
        let csr = req.body["csr_pem"].as_str().unwrap_or("").to_string();
        if openssl_csr_cn(&csr) != cn {
            return forbidden;
        }
        let (wrong, fails) = {
            let s = state.lock().unwrap();
            (s.renew_wrong_key, s.renew_fails)
        };
        if fails {
            return (500, json!({"detail": "Internal Server Error"}));
        }
        let cert = if wrong { pki.device(&cn, None).cert_pem } else { pki.sign_device(&csr, &cn, None) };
        return (200, json!({"certificate_pem": cert, "ca_pem": pki.ca_pem}));
    }
    if path == "/v1/workers/heartbeat" {
        if req.body["worker_id"].as_str() != Some(cn.as_str()) {
            return forbidden;
        }
        return (200, json!({"accepted": true, "limits": []}));
    }
    if path == "/v1/leases/claim" {
        if req.body["worker_id"].as_str() != Some(cn.as_str()) {
            return forbidden;
        }
        return (200, state.lock().unwrap().claim.take().unwrap_or(Value::Null));
    }
    if path.starts_with("/v1/leases/") && path.ends_with("/events") {
        return (200, json!({"accepted": true}));
    }
    if path.starts_with("/v1/leases/") && path.ends_with("/artifacts") {
        let content = req.body["content"].as_str().unwrap_or("");
        return (200, json!({"digest": crate::util::sha256_digest(content.as_bytes()), "bytes": content.len()}));
    }
    if path.starts_with("/v1/memory/") {
        return (200, json!({"route": path, "worker": cn}));
    }
    (404, json!({"detail": "Not Found"}))
}

/// Paths for a TLS-mode worker config in `dir`.
pub fn tls_config_json(dir: &Path, hub_url: &str, worker_id: &str, repo: Option<&PathBuf>) -> Value {
    let mut projects = json!({});
    if let Some(r) = repo {
        projects = json!({"demo": {"checkout": r}});
    }
    json!({
        "worker_id": worker_id,
        "hub_url": hub_url,
        "state_dir": dir.join("state"),
        "tools": ["git", "python"],
        "projects": projects,
        "adapters": [{"adapter": "claude-code", "kind": "mock", "account_alias": "personal"}],
    })
}
