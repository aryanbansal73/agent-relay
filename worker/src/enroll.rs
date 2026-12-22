//! `relay-worker enroll`: pair this worker with a hub (docs/pairing-protocol.md,
//! "Enrollment").
//!
//! ```text
//! relay-worker enroll --config worker.json --code CODE --hub-fingerprint sha256:HEX [--wait-seconds 600] [--force]
//! relay-worker enroll --config worker.json --resume [--wait-seconds 600]
//! ```
//!
//! Generates the device key (mode 0600) and a CSR with CN = worker_id,
//! connects to `hub_url` trusting only a server whose chain includes the CA
//! with the pinned fingerprint, sends `POST /v1/enroll`, prints the device
//! fingerprint for the owner to compare, then polls `GET /v1/enroll/{id}`
//! until the certificate is issued, the enrollment is rejected or expires,
//! or `--wait-seconds` pass. The pairing code, the enrollment ID and the key
//! are never printed.

use crate::config::Config;
use crate::hub::{HubError, Transport};
use crate::identity::{self, Enrollment, IdentityPaths};
use crate::redact::Redactor;
use crate::tls;
use serde_json::{json, Value};
use std::io::Write;
use std::path::PathBuf;
use std::time::{Duration, Instant};

pub const DEFAULT_WAIT_SECONDS: u64 = 600;
const MAX_WAIT_SECONDS: u64 = 24 * 3600;

#[derive(Debug, Clone)]
pub struct Options {
    pub wait: Duration,
    pub poll: Duration,
    pub force: bool,
}

impl Default for Options {
    fn default() -> Self {
        Self { wait: Duration::from_secs(DEFAULT_WAIT_SECONDS), poll: Duration::from_secs(3), force: false }
    }
}

/// How an enrollment ended.
#[derive(Debug, PartialEq, Eq)]
pub enum Outcome {
    Issued { not_after: i64 },
    Rejected,
    Expired,
    /// Still pending when the wait ran out; `--resume` continues.
    StillPending,
}

/// The canonical pairing code: separators and whitespace removed, upper
/// case, 20 characters from A-Z and 0-9.
pub fn normalize_code(code: &str) -> Result<String, String> {
    let c: String = code.chars().filter(|ch| !ch.is_whitespace() && *ch != '-').collect::<String>().to_ascii_uppercase();
    if c.len() != 20 || !c.bytes().all(|b| b.is_ascii_uppercase() || b.is_ascii_digit()) {
        return Err("the pairing code must be 20 letters and digits (groups of 4, separated by - or spaces, are fine)".into());
    }
    Ok(c)
}

fn hub_error(e: HubError, redactor: &Redactor) -> String {
    redactor.redact(&e.to_string())
}

fn enrollment_transport(config: &Config, pin: [u8; 32]) -> Result<Transport, String> {
    Ok(Transport::tls(&config.hub_url, tls::enrollment_config(pin)?))
}

fn require_tls(config: &Config) -> Result<(), String> {
    if !config.is_tls() {
        return Err("enroll needs an https:// hub_url (the hub's worker listener); http:// hubs use token_file".into());
    }
    Ok(())
}

/// Start a new enrollment with a pairing code, then wait for the certificate.
pub fn enroll(config: &Config, code: &str, hub_fingerprint: &str, opts: &Options, out: &mut dyn Write) -> Result<Outcome, String> {
    require_tls(config)?;
    let redactor = Redactor::new();
    let code = normalize_code(code)?;
    redactor.add(&code);
    let pin = tls::parse_fingerprint(hub_fingerprint)?;
    let pin_text = format!("sha256:{}", pin.iter().map(|b| format!("{b:02x}")).collect::<String>());
    let paths = config.identity_paths();
    if paths.dir.exists() && std::fs::read_dir(&paths.dir).map(|mut d| d.next().is_some()).unwrap_or(true) {
        if !opts.force {
            return Err(format!(
                "{} already holds an identity. Use --resume to continue a pending enrollment, or --force to set it aside and enroll again",
                paths.dir.display()
            ));
        }
        let aside = paths.dir.with_file_name(format!("identity.replaced-{}", crate::util::now_unix()));
        std::fs::rename(&paths.dir, &aside).map_err(|e| format!("cannot move the old identity aside: {e}"))?;
        let _ = writeln!(out, "Moved the old identity to {}", aside.display());
    }
    paths.ensure_dir()?;
    let csr = identity::generate_key_and_csr(&paths.key, &config.worker_id)?;
    let device_fingerprint = identity::device_fingerprint(&csr)?;
    let transport = enrollment_transport(config, pin)?;

    let answer = transport.post_json("/v1/enroll", &json!({ "code": code, "csr_pem": csr }), None).map_err(|e| {
        let _ = std::fs::remove_file(&paths.key);
        match e {
            HubError::Status(403, _) => "the hub refused the pairing code: it was already used, has expired or is unknown, \
                 or it was made for another worker_id. Ask the owner for a new code (python -m relay pair WORKER_ID)"
                .to_string(),
            other => format!("enrollment request failed: {}", hub_error(other, &redactor)),
        }
    })?;
    let enrollment_id = answer.get("enrollment_id").and_then(Value::as_str).unwrap_or("").to_string();
    if !crate::util::is_safe_id(&enrollment_id) {
        let _ = std::fs::remove_file(&paths.key);
        return Err("the hub's answer has no usable enrollment_id".into());
    }
    let theirs = answer.get("device_fingerprint").and_then(Value::as_str).unwrap_or("");
    if theirs != device_fingerprint {
        let _ = std::fs::remove_file(&paths.key);
        return Err("the hub computed a different device fingerprint for this CSR; not continuing".into());
    }
    let enrollment = Enrollment {
        worker_id: config.worker_id.clone(),
        hub_url: config.hub_url.clone(),
        hub_fingerprint: pin_text,
        device_fingerprint: device_fingerprint.clone(),
        status: "pending".into(),
        enrollment_id: Some(enrollment_id),
        expires_at: answer.get("expires_at").and_then(Value::as_str).map(str::to_string),
        updated_at: crate::util::now_rfc3339(),
    };
    enrollment.save(&paths)?;
    let _ = writeln!(out, "Enrollment requested for worker {}.", config.worker_id);
    let _ = writeln!(out, "Device fingerprint: {device_fingerprint}");
    let _ = writeln!(
        out,
        "On the hub, check that `python -m relay devices` lists this fingerprint, then approve it with\n  \
         python -m relay devices approve <ENROLLMENT_ID shown there> {device_fingerprint}"
    );
    if let Some(e) = &enrollment.expires_at {
        let _ = writeln!(out, "The request expires at {e}.");
    }
    poll(config, &paths, transport, enrollment, opts, out)
}

/// Continue waiting for a pending enrollment.
pub fn resume(config: &Config, hub_fingerprint: Option<&str>, opts: &Options, out: &mut dyn Write) -> Result<Outcome, String> {
    require_tls(config)?;
    let paths = config.identity_paths();
    let enrollment = Enrollment::load(&paths)?;
    if enrollment.status != "pending" || enrollment.enrollment_id.is_none() {
        return Err(format!("there is no pending enrollment to resume (status: {})", enrollment.status));
    }
    if enrollment.worker_id != config.worker_id || enrollment.hub_url != config.hub_url {
        return Err("the pending enrollment was made for another worker_id or hub_url".into());
    }
    let pin = tls::parse_fingerprint(&enrollment.hub_fingerprint)?;
    if let Some(fp) = hub_fingerprint {
        if tls::parse_fingerprint(fp)? != pin {
            return Err("--hub-fingerprint differs from the one pinned when the enrollment was requested".into());
        }
    }
    identity::load_key(&paths.key)?;
    let _ = writeln!(out, "Waiting for approval of device fingerprint {}", enrollment.device_fingerprint);
    let transport = enrollment_transport(config, pin)?;
    poll(config, &paths, transport, enrollment, opts, out)
}

fn finish(paths: &IdentityPaths, mut enrollment: Enrollment, status: &str) -> Result<(), String> {
    enrollment.status = status.into();
    enrollment.enrollment_id = None;
    enrollment.updated_at = crate::util::now_rfc3339();
    enrollment.save(paths)
}

fn poll(config: &Config, paths: &IdentityPaths, transport: Transport, enrollment: Enrollment, opts: &Options, out: &mut dyn Write)
    -> Result<Outcome, String> {
    let id = enrollment.enrollment_id.clone().unwrap_or_default();
    let redactor = Redactor::new();
    redactor.add(&id);
    let pin = tls::parse_fingerprint(&enrollment.hub_fingerprint)?;
    let expected_spki = identity::key_spki(&identity::load_key(&paths.key)?)?;
    let deadline = Instant::now() + opts.wait;
    let mut reported_transport = false;
    loop {
        match transport.get_json(&format!("/v1/enroll/{id}")) {
            Ok(v) => match v.get("status").and_then(Value::as_str).unwrap_or("") {
                "issued" => {
                    let cert_pem = v.get("certificate_pem").and_then(Value::as_str).ok_or("the hub issued no certificate_pem")?;
                    let ca_pem = v.get("ca_pem").and_then(Value::as_str).ok_or("the hub sent no ca_pem")?;
                    let ca = identity::cert_from_pem(ca_pem)?;
                    if tls::sha256(&ca) != pin {
                        return Err("the hub sent a CA whose fingerprint is not the pinned one; not storing it".into());
                    }
                    let cert = identity::cert_from_pem(cert_pem)?;
                    let (_, not_after) = identity::check_issued(&cert, &ca, &expected_spki, &config.worker_id)?;
                    identity::write_atomic(&paths.ca, ca_pem.as_bytes(), 0o644)?;
                    identity::write_atomic(&paths.cert, cert_pem.as_bytes(), 0o644)?;
                    finish(paths, enrollment, "issued")?;
                    let until = crate::util::unix_to_rfc3339(not_after).unwrap_or_default();
                    let _ = writeln!(out, "Enrolled as {}. The device certificate is valid until {until} and renews automatically.", config.worker_id);
                    return Ok(Outcome::Issued { not_after });
                }
                "rejected" => {
                    let _ = std::fs::remove_file(&paths.key);
                    finish(paths, enrollment, "rejected")?;
                    let _ = writeln!(out, "The owner rejected this enrollment. Ask for a new pairing code to try again.");
                    return Ok(Outcome::Rejected);
                }
                "expired" => {
                    let _ = std::fs::remove_file(&paths.key);
                    finish(paths, enrollment, "expired")?;
                    let _ = writeln!(out, "The enrollment expired before it was approved. Ask for a new pairing code.");
                    return Ok(Outcome::Expired);
                }
                "pending" | "" => {}
                other => return Err(format!("the hub reported an unknown enrollment status {:?}", crate::util::truncate_chars(other, 40))),
            },
            Err(HubError::Status(code @ (403 | 404 | 410), _)) => {
                return Err(format!(
                    "the hub no longer accepts this enrollment ({code}): it was picked up, expired or never existed. Enroll again with a new pairing code"
                ));
            }
            Err(HubError::Transport(e)) => {
                if !reported_transport {
                    let _ = writeln!(out, "The hub is unreachable for now ({}); still trying.", redactor.redact(&e));
                    reported_transport = true;
                }
            }
            Err(e) => return Err(format!("checking the enrollment failed: {}", hub_error(e, &redactor))),
        }
        if Instant::now() + opts.poll > deadline {
            let _ = writeln!(
                out,
                "Still waiting for approval. Run `relay-worker enroll --config FILE --resume` to keep waiting."
            );
            return Ok(Outcome::StillPending);
        }
        std::thread::sleep(opts.poll);
    }
}

// ------------------------------------------------------------------ CLI ---

#[derive(Debug, Default)]
struct Args {
    config: Option<PathBuf>,
    code: Option<String>,
    fingerprint: Option<String>,
    wait_seconds: Option<u64>,
    resume: bool,
    force: bool,
}

fn parse_args(args: &[String]) -> Result<Args, String> {
    let mut a = Args::default();
    let mut i = 0;
    while i < args.len() {
        let (key, inline) = match args[i].split_once('=') {
            Some((k, v)) if k.starts_with("--") => (k.to_string(), Some(v.to_string())),
            _ => (args[i].clone(), None),
        };
        let value = |i: &mut usize| -> Result<String, String> {
            if let Some(v) = inline.clone() {
                return Ok(v);
            }
            *i += 1;
            args.get(*i).cloned().ok_or_else(|| format!("{key} needs a value"))
        };
        match key.as_str() {
            "--config" => a.config = Some(PathBuf::from(value(&mut i)?)),
            "--code" => a.code = Some(value(&mut i)?),
            "--hub-fingerprint" => a.fingerprint = Some(value(&mut i)?),
            "--wait-seconds" => {
                let v = value(&mut i)?;
                let n: u64 = v.parse().map_err(|_| "--wait-seconds needs a whole number".to_string())?;
                if n > MAX_WAIT_SECONDS {
                    return Err(format!("--wait-seconds may be at most {MAX_WAIT_SECONDS}"));
                }
                a.wait_seconds = Some(n);
            }
            "--resume" if inline.is_none() => a.resume = true,
            "--force" if inline.is_none() => a.force = true,
            // Never echo the argument: it may be a mistyped code.
            _ => return Err("unknown argument".into()),
        }
        i += 1;
    }
    Ok(a)
}

pub fn main(args: &[String]) -> u8 {
    let a = match parse_args(args) {
        Ok(a) => a,
        Err(e) => {
            eprintln!("relay-worker enroll: {e}");
            return 2;
        }
    };
    let Some(config_path) = a.config else {
        eprintln!("relay-worker enroll: --config FILE is required");
        return 2;
    };
    let config = match Config::load(&config_path) {
        Ok(c) => c,
        Err(e) => {
            eprintln!("relay-worker: {e}");
            return 2;
        }
    };
    let opts = Options { wait: Duration::from_secs(a.wait_seconds.unwrap_or(DEFAULT_WAIT_SECONDS)), force: a.force, ..Default::default() };
    let mut out = std::io::stdout();
    let result = if a.resume {
        if a.code.is_some() || a.force {
            eprintln!("relay-worker enroll: --resume takes no --code or --force");
            return 2;
        }
        resume(&config, a.fingerprint.as_deref(), &opts, &mut out)
    } else {
        match (&a.code, &a.fingerprint) {
            (Some(code), Some(fp)) => enroll(&config, code, fp, &opts, &mut out),
            _ => {
                eprintln!("relay-worker enroll: --code CODE and --hub-fingerprint sha256:HEX are required (or --resume)");
                return 2;
            }
        }
    };
    match result {
        Ok(Outcome::Issued { .. }) => 0,
        Ok(Outcome::StillPending) => 3,
        Ok(Outcome::Rejected | Outcome::Expired) => 1,
        Err(e) => {
            eprintln!("relay-worker enroll: {e}");
            1
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn codes_are_normalized_and_checked() {
        assert_eq!(normalize_code("abcd-efgh-ijkl-mnop-qr27").unwrap(), "ABCDEFGHIJKLMNOPQR27");
        assert_eq!(normalize_code(" ABCD EFGH IJKL MNOP QR27\n").unwrap(), "ABCDEFGHIJKLMNOPQR27");
        for bad in ["ABCD", "ABCD-EFGH-IJKL-MNOP-QR27-X", "ABCD-EFGH-IJKL-MNOP-QR2!", "ÄBCD-EFGH-IJKL-MNOP-QR27"] {
            let err = normalize_code(bad).unwrap_err();
            assert!(!err.contains(bad), "the error must not echo the code");
        }
    }

    #[test]
    fn arguments() {
        let s = |v: &[&str]| v.iter().map(|x| x.to_string()).collect::<Vec<_>>();
        let a = parse_args(&s(&["--config", "/w.json", "--code=ABCD", "--hub-fingerprint", "sha256:00", "--wait-seconds", "5"])).unwrap();
        assert_eq!((a.config.unwrap(), a.code.unwrap(), a.wait_seconds), (PathBuf::from("/w.json"), "ABCD".to_string(), Some(5)));
        assert!(parse_args(&s(&["--resume", "--force"])).unwrap().resume);
        let err = parse_args(&s(&["SECRETCODE"])).unwrap_err();
        assert!(!err.contains("SECRETCODE"));
        assert!(parse_args(&s(&["--wait-seconds", "x"])).is_err());
        assert!(parse_args(&s(&["--wait-seconds", "999999"])).is_err());
        assert!(parse_args(&s(&["--code"])).is_err());
        assert!(parse_args(&s(&["--resume=1"])).is_err());
    }
}
