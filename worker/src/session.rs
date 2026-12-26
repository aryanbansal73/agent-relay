//! `relay-worker session --spec FILE -- PROGRAM [ARGS]`: one interactive agent CLI in the
//! sandbox, for as long as its caller wants it (docs/linked-sessions.md).
//!
//! The caller (Relay Code) starts this in place of the CLI and talks to it over the same stdin
//! and stdout. Differences from a job:
//! - paths are the same inside and outside, because the caller names files by their real path;
//! - the environment is a list of names the caller lets through, never the whole of it;
//! - there is no time, CPU or file size limit, since a session may live for days;
//! - an unlisted destination is a question to the caller, not a failure;
//! - the program ends with this process, and this process ends with its caller.

use crate::sandbox::{self, Broker, BrokerHeader, Destination, Egress, Limits, SandboxSpec, SessionMounts};
use serde::Deserialize;
use std::collections::BTreeMap;
use std::path::PathBuf;
use std::sync::atomic::{AtomicI32, Ordering};
use std::time::{Duration, Instant};

/// Exit code when the sandbox itself could not start. The program never ran.
pub const SETUP_FAILED: u8 = 125;
/// After SIGTERM or SIGINT the program has this long before it is killed.
const GRACE: Duration = Duration::from_secs(5);
const TICK: Duration = Duration::from_millis(100);

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct SessionFile {
    version: u32,
    /// Working directory of the program; must be inside `write` or `read`.
    cwd: PathBuf,
    /// Empty folder of the caller's, private to this session.
    scratch: PathBuf,
    /// The program's `$HOME`, kept by the caller for as long as the session can resume.
    home: PathBuf,
    /// Readable paths.
    read: Vec<PathBuf>,
    /// Writable paths.
    write: Vec<PathBuf>,
    /// Paths inside `write` that stay read-only. All of them must exist.
    protect: Vec<PathBuf>,
    /// Kept for the session's `/tmp` (Linux) or `$TMPDIR` (macOS).
    tmp: PathBuf,
    /// Set for the program, over anything it would inherit.
    env: BTreeMap<String, String>,
    /// Names let through from our own environment; a trailing `*` matches a prefix.
    pass_env: Vec<String>,
    /// Destinations reached without asking, as `host:port`.
    allow: Vec<String>,
    ask: Option<PathBuf>,
    broker: Option<BrokerFile>,
    max_procs: Option<u64>,
    /// Only for a caller that runs as root: the unprivileged ids the program gets.
    host_uid: Option<u32>,
    host_gid: Option<u32>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct BrokerFile {
    host: String,
    upstream: String,
    #[serde(default)]
    header: BrokerHeader,
    placeholder: String,
    /// Our own environment variable that holds the real sign-in. Never passed on.
    secret_env: String,
}

fn passes(name: &str, patterns: &[String]) -> bool {
    patterns.iter().any(|p| match p.strip_suffix('*') {
        Some(prefix) => name.starts_with(prefix),
        None => name == p,
    })
}

/// The sandbox for one session, from the caller's file and our own environment.
fn build(file: SessionFile, argv: Vec<String>, own_env: Vec<(String, String)>) -> Result<SandboxSpec, String> {
    if file.version != 1 {
        return Err(format!("session file version {} is not supported", file.version));
    }
    if argv.is_empty() {
        return Err("no program to run".into());
    }
    for p in file.read.iter().chain(&file.write).chain(&file.protect).chain([&file.cwd, &file.home, &file.scratch, &file.tmp]) {
        if !p.is_absolute() {
            return Err(format!("{} is not an absolute path", p.display()));
        }
    }
    // A missing bind is skipped later on. For these that would leave the path unprotected.
    for p in &file.protect {
        if !p.exists() {
            return Err(format!("{} is to be protected but does not exist", p.display()));
        }
    }
    let secret_env = file.broker.as_ref().map(|b| b.secret_env.clone());
    let broker = file.broker.map(|b| {
        let secret = own_env.iter().find(|(k, _)| *k == b.secret_env).map(|(_, v)| v.trim().to_string()).unwrap_or_default();
        if secret.is_empty() || secret.contains(['\r', '\n']) {
            return Err(format!("{} holds no sign-in", b.secret_env));
        }
        let bearer = |v: String| if b.header == BrokerHeader::Authorization { format!("Bearer {v}") } else { v };
        Ok(Broker { host: b.host, upstream: Destination::parse(&b.upstream)?, placeholder: bearer(b.placeholder), secret: bearer(secret), header: b.header, trust: None })
    }).transpose()?;
    let mut env: BTreeMap<String, String> = own_env.into_iter()
        .filter(|(k, _)| passes(k, &file.pass_env) && Some(k) != secret_env.as_ref())
        .collect();
    env.extend(file.env);
    env.insert("HOME".into(), file.home.to_string_lossy().into_owned());
    let same = |p: PathBuf| -> Result<(PathBuf, PathBuf), String> {
        // Inside, a symlink has nothing to point at, so the real path is bound under the given name.
        let real = p.canonicalize().map_err(|e| format!("{}: {e}", p.display()))?;
        Ok((real, p))
    };
    let mut rw_binds = file.write.into_iter().chain([file.home]).map(same).collect::<Result<Vec<_>, _>>()?;
    if cfg!(target_os = "linux") {
        // A folder above a protected path could be renamed away and replaced. Mounted on itself it
        // is a mount point, which cannot be renamed or removed.
        let mut above: Vec<PathBuf> = vec![];
        for p in &file.protect {
            for a in p.ancestors().skip(1) {
                let inside = rw_binds.iter().any(|(_, w)| a.starts_with(w) && a != w);
                if inside && !above.iter().any(|x| x == a) {
                    above.push(a.to_path_buf());
                }
            }
        }
        for a in above {
            rw_binds.push(same(a)?);
        }
        rw_binds.push((file.tmp.clone(), "/tmp".into()));
    } else {
        env.insert("TMPDIR".into(), file.tmp.to_string_lossy().into_owned());
        rw_binds.push((file.tmp.clone(), file.tmp));
    }
    Ok(SandboxSpec {
        work_dir: file.scratch.clone(),
        job_dir: file.scratch,
        home_dir: None,
        ro_binds: file.read.into_iter().chain(file.protect).filter_map(|p| same(p).ok()).collect(),
        argv,
        env: env.into_iter().collect(),
        cwd: Some(file.cwd),
        egress: Egress::Allow(file.allow.iter().map(|d| Destination::parse(d)).collect::<Result<_, _>>()?),
        broker,
        limits: Limits { max_procs: file.max_procs, ..Limits::default() },
        host_uid: file.host_uid,
        host_gid: file.host_gid,
        init_exe: None,
        session: Some(SessionMounts { rw_binds, inherit_stdio: true, ask: file.ask }),
    })
}

static SIGNAL: AtomicI32 = AtomicI32::new(0);

extern "C" fn remember(sig: libc::c_int) {
    SIGNAL.store(sig, Ordering::SeqCst);
}

pub fn main(args: &[String]) -> u8 {
    let (file, argv) = match args {
        [check] if check == "--check" => {
            return match sandbox::probe() {
                Ok(()) => {
                    println!("{}", serde_json::json!({ "session": 1 }));
                    0
                }
                Err(e) => {
                    eprintln!("relay-sandbox: {e}");
                    SETUP_FAILED
                }
            };
        }
        [flag, file, dashes, argv @ ..] if flag == "--spec" && dashes == "--" => (file, argv.to_vec()),
        _ => {
            eprintln!("usage: relay-worker session --spec FILE -- PROGRAM [ARGS]\n       relay-worker session --check");
            return 2;
        }
    };
    let spec = std::fs::read_to_string(file)
        .map_err(|e| format!("cannot read {file}: {e}"))
        .and_then(|t| serde_json::from_str::<SessionFile>(&t).map_err(|e| format!("bad session file: {e}")))
        .and_then(|f| build(f, argv, std::env::vars().collect()));
    let spec = match spec {
        Ok(s) => s,
        Err(e) => {
            eprintln!("relay-sandbox: {e}");
            return SETUP_FAILED;
        }
    };
    // SAFETY: getppid and signal have no memory preconditions; the handler only stores an integer.
    let parent = unsafe {
        for sig in [libc::SIGTERM, libc::SIGINT, libc::SIGHUP] {
            libc::signal(sig, remember as extern "C" fn(libc::c_int) as libc::sighandler_t);
        }
        libc::getppid()
    };
    let mut job = match sandbox::spawn(&spec) {
        Ok(j) => j,
        Err(e) => {
            eprintln!("relay-sandbox: {e}");
            return SETUP_FAILED;
        }
    };
    let mut kill_at: Option<Instant> = None;
    loop {
        match job.wait_timeout(TICK) {
            Ok(Some(code)) => return code.clamp(0, 255) as u8,
            Ok(None) => {}
            Err(e) => {
                eprintln!("relay-sandbox: wait: {e}");
                return SETUP_FAILED;
            }
        }
        match SIGNAL.swap(0, Ordering::SeqCst) {
            0 => {}
            libc::SIGINT => job.interrupt(),
            _ => {
                job.terminate();
                kill_at.get_or_insert(Instant::now() + GRACE);
            }
        }
        // SAFETY: getppid has no preconditions. A new parent means our caller died.
        if unsafe { libc::getppid() } != parent || kill_at.is_some_and(|t| Instant::now() >= t) {
            job.kill();
            kill_at = Some(Instant::now() + GRACE);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn file(dir: &std::path::Path, extra: serde_json::Value) -> SessionFile {
        let mut v = serde_json::json!({
            "version": 1, "cwd": dir, "scratch": dir, "home": dir, "read": [], "write": [dir], "protect": [], "tmp": dir,
            "env": { "SET": "file" }, "pass_env": ["PATH", "CLAUDE_*"], "allow": ["api.example.com:443"],
        });
        v.as_object_mut().unwrap().extend(extra.as_object().unwrap().clone());
        serde_json::from_value(v).unwrap()
    }
    fn vars(pairs: &[(&str, &str)]) -> Vec<(String, String)> {
        pairs.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect()
    }

    #[test]
    fn only_named_variables_pass_and_the_sign_in_stays_with_the_broker() {
        let dir = tempfile::tempdir().unwrap();
        let own = vars(&[("PATH", "/bin"), ("CLAUDE_X", "1"), ("CLAUDE_TOKEN", "real"), ("GITHUB_TOKEN", "secret"), ("SET", "own"), ("HOME", "/home/me")]);
        let broker = serde_json::json!({ "broker": { "host": "a.relay", "upstream": "api.example.com:443", "placeholder": "ph", "secret_env": "CLAUDE_TOKEN" } });
        let spec = build(file(dir.path(), broker.clone()), vec!["x".into()], own).unwrap();
        let home = dir.path().to_string_lossy().into_owned();
        for (k, v) in [("PATH", Some("/bin")), ("CLAUDE_X", Some("1")), ("SET", Some("file")), ("HOME", Some(home.as_str())), ("CLAUDE_TOKEN", None), ("GITHUB_TOKEN", None)] {
            assert_eq!(spec.env.iter().find(|(n, _)| n == k).map(|(_, v)| v.as_str()), v, "{k}");
        }
        let b = spec.broker.unwrap();
        assert_eq!((b.placeholder.as_str(), b.secret.as_str()), ("Bearer ph", "Bearer real"));
        assert!(build(file(dir.path(), broker), vec!["x".into()], vec![]).unwrap_err().contains("no sign-in"));
    }

    #[test]
    fn a_protected_path_must_exist_and_an_unknown_field_is_refused() {
        let dir = tempfile::tempdir().unwrap();
        let missing = serde_json::json!({ "protect": [dir.path().join("missing")] });
        assert!(build(file(dir.path(), missing), vec!["x".into()], vec![]).unwrap_err().contains("does not exist"));
        assert!(serde_json::from_str::<SessionFile>(r#"{"version":1,"netwrok":"open"}"#).is_err());
    }
}
