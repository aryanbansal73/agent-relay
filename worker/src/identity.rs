//! The device identity kept in `state_dir/identity/` (docs/pairing-protocol.md):
//!
//! | File | Contents |
//! | --- | --- |
//! | `key.pem` | EC P-256 private key (PKCS#8), mode 0600. Never leaves the worker. |
//! | `cert.pem` | Device certificate issued by the hub CA. |
//! | `ca.pem` | Hub CA certificate, pinned at enrollment. |
//! | `enrollment.json` | Worker ID, hub URL, hub and device fingerprints, enrollment state. |
//!
//! Keys and CSRs are made by the `openssl` command line tool, run with
//! explicit arguments, a cleared environment and no configuration file. The
//! key is written to stdout and saved here into a file created with mode
//! 0600, so it never exists with wider permissions.
//!
//! Renewal writes `key.pem.next` and `cert.pem.next`, fsyncs both, then
//! renames key and certificate into place. [`recover`] completes or discards
//! an interrupted swap on the next start, so the pair on disk always matches.

use crate::der;
use crate::tls;
use rustls::pki_types::{CertificateDer, PrivateKeyDer};
use serde::{Deserialize, Serialize};
use std::io::Write;
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

pub const OPENSSL: &str = "/usr/bin/openssl";

#[derive(Debug, Clone)]
pub struct IdentityPaths {
    pub dir: PathBuf,
    pub key: PathBuf,
    pub cert: PathBuf,
    pub ca: PathBuf,
    pub enrollment: PathBuf,
    pub key_next: PathBuf,
    pub cert_next: PathBuf,
}

impl IdentityPaths {
    pub fn new(state_dir: &Path) -> Self {
        let dir = state_dir.join("identity");
        Self {
            key: dir.join("key.pem"),
            cert: dir.join("cert.pem"),
            ca: dir.join("ca.pem"),
            enrollment: dir.join("enrollment.json"),
            key_next: dir.join("key.pem.next"),
            cert_next: dir.join("cert.pem.next"),
            dir,
        }
    }

    /// Create the directory with mode 0700 (and tighten it if it exists).
    pub fn ensure_dir(&self) -> Result<(), String> {
        std::fs::create_dir_all(&self.dir).map_err(|e| format!("cannot create {}: {e}", self.dir.display()))?;
        std::fs::set_permissions(&self.dir, std::fs::Permissions::from_mode(0o700))
            .map_err(|e| format!("cannot restrict {}: {e}", self.dir.display()))
    }
}

/// What `enrollment.json` records. The enrollment ID is a pickup secret: it
/// is kept only while the enrollment is pending and is never printed.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Enrollment {
    pub worker_id: String,
    pub hub_url: String,
    pub hub_fingerprint: String,
    pub device_fingerprint: String,
    /// pending | issued | rejected | expired
    pub status: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub enrollment_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub expires_at: Option<String>,
    pub updated_at: String,
}

impl Enrollment {
    pub fn load(paths: &IdentityPaths) -> Result<Self, String> {
        let text = std::fs::read_to_string(&paths.enrollment)
            .map_err(|e| format!("{} is unreadable ({}): run relay-worker enroll first", paths.enrollment.display(), e.kind()))?;
        serde_json::from_str(&text).map_err(|e| format!("{} is invalid: {e}", paths.enrollment.display()))
    }

    pub fn save(&self, paths: &IdentityPaths) -> Result<(), String> {
        let text = serde_json::to_string_pretty(self).map_err(|e| e.to_string())?;
        write_atomic(&paths.enrollment, text.as_bytes(), 0o600)
    }
}

// --------------------------------------------------------------- files ----

/// Create `path` with `mode` (failing if it exists), write, fsync.
pub fn write_new(path: &Path, bytes: &[u8], mode: u32) -> Result<(), String> {
    let mut f = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(mode)
        .open(path)
        .map_err(|e| format!("cannot create {}: {e}", path.display()))?;
    // The mode given to open() is filtered by the umask; set it exactly
    // before any content is written.
    f.set_permissions(std::fs::Permissions::from_mode(mode)).map_err(|e| format!("cannot chmod {}: {e}", path.display()))?;
    f.write_all(bytes).map_err(|e| format!("cannot write {}: {e}", path.display()))?;
    f.sync_all().map_err(|e| format!("cannot sync {}: {e}", path.display()))
}

fn sync_dir(dir: &Path) {
    if let Ok(d) = std::fs::File::open(dir) {
        let _ = d.sync_all();
    }
}

/// Write `path.tmp` (mode `mode`), fsync, rename over `path`, fsync the directory.
pub fn write_atomic(path: &Path, bytes: &[u8], mode: u32) -> Result<(), String> {
    let tmp = path.with_extension(format!(
        "{}.tmp",
        path.extension().map(|e| e.to_string_lossy().into_owned()).unwrap_or_default()
    ));
    let _ = std::fs::remove_file(&tmp);
    write_new(&tmp, bytes, mode)?;
    std::fs::rename(&tmp, path).map_err(|e| format!("cannot replace {}: {e}", path.display()))?;
    if let Some(dir) = path.parent() {
        sync_dir(dir);
    }
    Ok(())
}

/// Finish or discard an interrupted renewal swap. `cert.pem.next` is written
/// only after `key.pem.next` is complete, so its presence means the new pair
/// is whole and the swap rolls forward; a lone `key.pem.next` is discarded.
pub fn recover(paths: &IdentityPaths) -> Result<(), String> {
    if paths.cert_next.exists() {
        if paths.key_next.exists() {
            std::fs::rename(&paths.key_next, &paths.key).map_err(|e| format!("cannot finish the key swap: {e}"))?;
        }
        std::fs::rename(&paths.cert_next, &paths.cert).map_err(|e| format!("cannot finish the certificate swap: {e}"))?;
        sync_dir(&paths.dir);
    } else if paths.key_next.exists() {
        let _ = std::fs::remove_file(&paths.key_next);
    }
    Ok(())
}

/// Swap in a renewed pair whose key is already in `key.pem.next`.
pub fn install_renewed(paths: &IdentityPaths, cert_pem: &str) -> Result<(), String> {
    let _ = std::fs::remove_file(&paths.cert_next);
    write_new(&paths.cert_next, cert_pem.as_bytes(), 0o644)?;
    sync_dir(&paths.dir);
    std::fs::rename(&paths.key_next, &paths.key).map_err(|e| format!("cannot install the new key: {e}"))?;
    std::fs::rename(&paths.cert_next, &paths.cert).map_err(|e| format!("cannot install the new certificate: {e}"))?;
    sync_dir(&paths.dir);
    Ok(())
}

// ------------------------------------------------------------- openssl ----

/// A config for `openssl req` that works on OpenSSL and LibreSSL. LibreSSL ignores -subj when
/// prompt = no, so the CN (a checked slug) is written into the config as well.
pub(crate) fn req_config(cn: &str) -> String {
    format!("[req]\ndistinguished_name = dn\nprompt = no\n[dn]\nCN = {cn}\n")
}

fn openssl(args: &[&str]) -> Result<Vec<u8>, String> {
    let out = Command::new(OPENSSL)
        .args(args)
        .env_clear()
        .env("PATH", "/usr/bin:/bin")
        .env("OPENSSL_CONF", "/dev/null")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .output()
        .map_err(|e| format!("cannot run {OPENSSL}: {e}"))?;
    if !out.status.success() {
        let err = String::from_utf8_lossy(&out.stderr);
        return Err(format!("openssl {} failed: {}", args.first().unwrap_or(&""), crate::util::truncate_chars(err.trim(), 300)));
    }
    Ok(out.stdout)
}

/// Generate an EC P-256 key into `key_path` (created with mode 0600; it must
/// not exist) and return a CSR with CN = `worker_id`, as PEM.
pub fn generate_key_and_csr(key_path: &Path, worker_id: &str) -> Result<String, String> {
    if !crate::util::is_slug(worker_id) {
        return Err("worker_id must be a slug".into());
    }
    let mut key = openssl(&["genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-pkeyopt", "ec_param_enc:named_curve"])?;
    if !key.starts_with(b"-----BEGIN PRIVATE KEY-----") {
        key.iter_mut().for_each(|b| *b = 0);
        return Err("openssl did not produce a PKCS#8 key".into());
    }
    let written = write_new(key_path, &key, 0o600);
    key.iter_mut().for_each(|b| *b = 0);
    written?;
    let key_arg = key_path.to_str().ok_or("the identity path is not UTF-8")?;
    let subject = format!("/CN={worker_id}");
    // A minimal config file instead of /dev/null: LibreSSL (macOS /usr/bin/openssl) insists
    // on a distinguished_name section even when -subj gives the whole subject.
    let config = key_path.with_extension("req.cnf");
    let config_arg = config.to_str().ok_or("the identity path is not UTF-8")?.to_string();
    let csr = write_new(&config, req_config(worker_id).as_bytes(), 0o600)
        .and_then(|_| openssl(&["req", "-new", "-key", key_arg, "-subj", &subject, "-sha256", "-config", &config_arg]));
    let _ = std::fs::remove_file(&config);
    let csr = csr.inspect_err(|_| {
        let _ = std::fs::remove_file(key_path);
    })?;
    let csr = String::from_utf8(csr).map_err(|_| "openssl produced a non-UTF-8 CSR")?;
    // Sanity: the CSR carries our CN and the key's public key.
    let der = csr_der(&csr)?;
    if der::common_name(der::csr_subject(&der)?)? != worker_id {
        return Err("the CSR's common name is not the worker_id".into());
    }
    if der::csr_spki(&der)? != key_spki(&load_key(key_path)?)?.as_slice() {
        return Err("the CSR does not carry the generated key".into());
    }
    Ok(csr)
}

// ---------------------------------------------------------------- PEM -----

pub fn csr_der(pem: &str) -> Result<Vec<u8>, String> {
    match rustls_pemfile::read_one(&mut pem.as_bytes()).map_err(|e| format!("bad CSR PEM: {e}"))? {
        Some(rustls_pemfile::Item::Csr(c)) => Ok(c.as_ref().to_vec()),
        _ => Err("expected a CERTIFICATE REQUEST".into()),
    }
}

pub fn certs_from_pem(pem: &str) -> Result<Vec<CertificateDer<'static>>, String> {
    let certs: Vec<CertificateDer<'static>> = rustls_pemfile::certs(&mut pem.as_bytes())
        .collect::<Result<_, _>>()
        .map_err(|e| format!("bad certificate PEM: {e}"))?;
    if certs.is_empty() {
        return Err("no CERTIFICATE in PEM".into());
    }
    Ok(certs)
}

/// Exactly one certificate.
pub fn cert_from_pem(pem: &str) -> Result<CertificateDer<'static>, String> {
    let mut certs = certs_from_pem(pem)?;
    if certs.len() != 1 {
        return Err("expected exactly one certificate".into());
    }
    Ok(certs.remove(0))
}

pub fn load_key(path: &Path) -> Result<PrivateKeyDer<'static>, String> {
    let meta = std::fs::metadata(path).map_err(|e| format!("{} is unreadable: {}", path.display(), e.kind()))?;
    if meta.permissions().mode() & 0o077 != 0 {
        return Err(format!("{} must not be readable by group or others (chmod 600)", path.display()));
    }
    let pem = std::fs::read(path).map_err(|e| format!("{} is unreadable: {}", path.display(), e.kind()))?;
    rustls_pemfile::private_key(&mut pem.as_slice())
        .map_err(|_| format!("{} is not a PEM private key", path.display()))?
        .ok_or_else(|| format!("{} holds no private key", path.display()))
}

/// The SubjectPublicKeyInfo DER of a private key.
pub fn key_spki(key: &PrivateKeyDer<'static>) -> Result<Vec<u8>, String> {
    let signer = tls::provider()
        .key_provider
        .load_private_key(key.clone_key())
        .map_err(|e| format!("the private key is unusable: {e}"))?;
    signer.public_key().map(|s| s.as_ref().to_vec()).ok_or_else(|| "cannot derive the public key".into())
}

/// `sha256:<hex>` of the CSR's SubjectPublicKeyInfo DER (the device fingerprint).
pub fn device_fingerprint(csr_pem: &str) -> Result<String, String> {
    Ok(tls::fingerprint(der::csr_spki(&csr_der(csr_pem)?)?))
}

// ------------------------------------------------------------- checks -----

/// Check a certificate the hub issued: it chains to `ca` as a client
/// certificate valid now, carries `expected_spki` and CN = `worker_id`.
/// Returns (not_before, not_after).
pub fn check_issued(cert: &CertificateDer<'_>, ca: &CertificateDer<'_>, expected_spki: &[u8], worker_id: &str)
    -> Result<(i64, i64), String> {
    let mut roots = rustls::RootCertStore::empty();
    roots.add(ca.clone().into_owned()).map_err(|e| format!("the hub CA is unusable: {e}"))?;
    let verifier = rustls::server::WebPkiClientVerifier::builder_with_provider(std::sync::Arc::new(roots), tls::provider())
        .build()
        .map_err(|e| format!("cannot build a certificate checker: {e}"))?;
    verifier
        .verify_client_cert(cert, &[], rustls::pki_types::UnixTime::now())
        .map_err(|e| format!("the issued certificate does not verify against the hub CA: {e}"))?;
    let info = der::cert_info(cert)?;
    if info.spki != expected_spki {
        return Err("the issued certificate is for another key".into());
    }
    let cn = der::common_name(info.subject)?;
    if cn != worker_id {
        return Err(format!("the issued certificate names {cn:?}, not {worker_id}"));
    }
    Ok((info.not_before, info.not_after))
}

/// True when less than a third of the certificate's lifetime remains.
pub fn renewal_due(not_before: i64, not_after: i64, now: i64) -> bool {
    let lifetime = not_after - not_before;
    if lifetime <= 0 {
        return true;
    }
    // remaining < lifetime / 3  <=>  3 * remaining < lifetime
    3 * (not_after - now) < lifetime
}

/// A loaded, checked identity for mutual TLS.
#[derive(Debug)]
pub struct Identity {
    pub cert: CertificateDer<'static>,
    pub key: PrivateKeyDer<'static>,
    pub ca: CertificateDer<'static>,
    pub not_before: i64,
    pub not_after: i64,
    pub hub_fingerprint: String,
}

impl Identity {
    /// Load the identity, finishing an interrupted renewal first. Checks that
    /// the stored CA still has the fingerprint pinned at enrollment, that the
    /// certificate chains to it and matches the key, and that it names `worker_id`.
    pub fn load(paths: &IdentityPaths, worker_id: &str) -> Result<Self, String> {
        recover(paths)?;
        let enrollment = Enrollment::load(paths)?;
        if enrollment.worker_id != worker_id {
            return Err(format!("the identity was enrolled as {}, not {worker_id}", enrollment.worker_id));
        }
        if enrollment.status != "issued" {
            return Err(format!("enrollment is {}: finish relay-worker enroll first", enrollment.status));
        }
        let read = |p: &Path| std::fs::read_to_string(p).map_err(|e| format!("{} is unreadable: {}", p.display(), e.kind()));
        let ca = cert_from_pem(&read(&paths.ca)?)?;
        if tls::fingerprint(&ca) != enrollment.hub_fingerprint {
            return Err("ca.pem does not match the hub fingerprint pinned at enrollment".into());
        }
        let cert = cert_from_pem(&read(&paths.cert)?)?;
        let key = load_key(&paths.key)?;
        let spki = key_spki(&key)?;
        let info = der::cert_info(&cert)?;
        if info.spki != spki.as_slice() {
            return Err("cert.pem does not match key.pem".into());
        }
        if der::common_name(info.subject)? != worker_id {
            return Err("cert.pem does not name this worker_id".into());
        }
        let (not_before, not_after) = (info.not_before, info.not_after);
        Ok(Self { cert, key, ca, not_before, not_after, hub_fingerprint: enrollment.hub_fingerprint })
    }

    pub fn client_config(&self) -> Result<rustls::ClientConfig, String> {
        tls::mtls_config(&self.ca, vec![self.cert.clone()], self.key.clone_key())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn openssl_test(args: &[&str]) -> Vec<u8> {
        openssl(args).unwrap()
    }

    #[test]
    fn key_is_0600_and_the_fingerprint_matches_openssl() {
        let dir = tempfile::tempdir().unwrap();
        let paths = IdentityPaths::new(dir.path());
        paths.ensure_dir().unwrap();
        assert_eq!(std::fs::metadata(&paths.dir).unwrap().permissions().mode() & 0o777, 0o700);
        let csr = generate_key_and_csr(&paths.key, "desktop-a").unwrap();
        assert_eq!(std::fs::metadata(&paths.key).unwrap().permissions().mode() & 0o777, 0o600);
        assert!(csr.starts_with("-----BEGIN CERTIFICATE REQUEST-----"));
        assert!(!csr.contains("PRIVATE KEY"));

        // Independent computation: openssl extracts the CSR's public key as
        // SPKI DER, and the key's public key separately.
        let csr_file = dir.path().join("d.csr");
        std::fs::write(&csr_file, &csr).unwrap();
        let pub_pem = openssl_test(&["req", "-in", csr_file.to_str().unwrap(), "-noout", "-pubkey"]);
        let pub_file = dir.path().join("pub.pem");
        std::fs::write(&pub_file, pub_pem).unwrap();
        let spki_from_csr = openssl_test(&["pkey", "-pubin", "-in", pub_file.to_str().unwrap(), "-outform", "DER"]);
        let spki_from_key = openssl_test(&["pkey", "-in", paths.key.to_str().unwrap(), "-pubout", "-outform", "DER"]);
        assert_eq!(spki_from_csr, spki_from_key);
        let want = format!("sha256:{}", crate::util::sha256_hex(&spki_from_key));
        assert_eq!(device_fingerprint(&csr).unwrap(), want);
        assert_eq!(tls::fingerprint(&key_spki(&load_key(&paths.key).unwrap()).unwrap()), want);
        let subject = String::from_utf8(openssl_test(&["req", "-in", csr_file.to_str().unwrap(), "-noout", "-subject"])).unwrap();
        assert!(subject.contains("CN = desktop-a") || subject.contains("CN=desktop-a"), "{subject}");

        // Refuses to overwrite an existing key, and rejects non-slugs.
        assert!(generate_key_and_csr(&paths.key, "desktop-a").is_err());
        assert!(generate_key_and_csr(&dir.path().join("k2"), "/CN=evil").is_err());

        // A key readable by others is refused.
        std::fs::set_permissions(&paths.key, std::fs::Permissions::from_mode(0o644)).unwrap();
        assert!(load_key(&paths.key).unwrap_err().contains("chmod 600"));
    }

    #[test]
    fn renewal_timing() {
        let day = 86_400;
        // 24 h certificate: renew once less than 8 h remain.
        assert!(!renewal_due(0, day, 0));
        assert!(!renewal_due(0, day, 16 * 3600));
        assert!(renewal_due(0, day, 16 * 3600 + 1));
        assert!(renewal_due(0, day, day));
        assert!(renewal_due(0, day, day + 10));
        // A certificate whose notBefore is in the future is not due.
        assert!(!renewal_due(100, 100 + day, 0));
        // Degenerate validity is always due.
        assert!(renewal_due(10, 10, 0));
    }

    #[test]
    fn recover_rolls_forward_only_complete_pairs() {
        let dir = tempfile::tempdir().unwrap();
        let paths = IdentityPaths::new(dir.path());
        paths.ensure_dir().unwrap();
        std::fs::write(&paths.key, "old key").unwrap();
        std::fs::write(&paths.cert, "old cert").unwrap();

        // Crash after the new key but before the new certificate: discard.
        std::fs::write(&paths.key_next, "new key").unwrap();
        recover(&paths).unwrap();
        assert_eq!(std::fs::read_to_string(&paths.key).unwrap(), "old key");
        assert!(!paths.key_next.exists());

        // Both written, neither renamed: roll forward.
        std::fs::write(&paths.key_next, "new key").unwrap();
        std::fs::write(&paths.cert_next, "new cert").unwrap();
        recover(&paths).unwrap();
        assert_eq!(std::fs::read_to_string(&paths.key).unwrap(), "new key");
        assert_eq!(std::fs::read_to_string(&paths.cert).unwrap(), "new cert");

        // Key renamed, certificate not yet: roll forward.
        std::fs::write(&paths.key, "newer key").unwrap();
        std::fs::write(&paths.cert_next, "newer cert").unwrap();
        recover(&paths).unwrap();
        assert_eq!(std::fs::read_to_string(&paths.cert).unwrap(), "newer cert");
        assert!(!paths.cert_next.exists() && !paths.key_next.exists());
    }

    #[test]
    fn atomic_writes_set_the_mode_before_content() {
        let dir = tempfile::tempdir().unwrap();
        let p = dir.path().join("enrollment.json");
        write_atomic(&p, b"one", 0o600).unwrap();
        write_atomic(&p, b"two", 0o600).unwrap();
        assert_eq!(std::fs::read_to_string(&p).unwrap(), "two");
        assert_eq!(std::fs::metadata(&p).unwrap().permissions().mode() & 0o777, 0o600);
        assert!(write_new(&p, b"three", 0o600).is_err(), "create_new refuses to overwrite");
    }
}
