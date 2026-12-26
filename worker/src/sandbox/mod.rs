//! Linux sandbox for one agent run. See docs/worker-protocol.md, "Sandbox".
//!
//! CONTRACT (other modules depend on these exact signatures):
//! - `probe()`                       -> Ok if namespaces + mounts work on this host.
//! - `spawn(&SandboxSpec)`           -> a `Running` job.
//! - `Running::{stdout, stderr, interrupt, kill, try_wait, wait, denied_destinations, enforced_limits, host_pid}`.
//! - `init_main` / `exec_main`       -> entry points wired in main.rs.
//! - `probe_with(&Path)`             -> `probe()` with an explicit init binary (tests).
//!
//! Layout: `spawn` (supervisor side: runtime dir, cgroup, raw clone, id maps),
//! `init` (PID 1: mounts, pivot_root, loopback, forwarder, privilege drop,
//! signal forwarding), `proxy` (allowlisting egress proxy on a Unix socket),
//! `sys` (syscall wrappers).
//!
//! Identity: the user namespace maps its uid/gid 0 to the host uid/gid
//! (`host_uid`/`host_gid`, default the supervisor's). Init runs as that uid 0
//! with capabilities over its own namespaces only. The program runs in a
//! nested user namespace where the same host uid appears as 1000, with no
//! capabilities, an empty bounding set and no_new_privs. Host files are thus
//! accessed as the host uid; the supervisor must make work_dir/home_dir
//! writable and job_dir and all bind sources readable by it.
//!
//! Per-job runtime directory: `$TMPDIR/relay-sandbox-<pid>-<n>-<x>/` (or /tmp)
//! with `root/` (mount point of the new root) and `proxy.sock`. Removed on
//! drop; dirs of dead supervisors are swept on the next spawn.

#[cfg(target_os = "linux")]
mod init;
#[cfg(target_os = "linux")]
mod linux;
#[cfg(target_os = "macos")]
mod macos;
mod proxy;
#[cfg(target_os = "linux")]
mod spawn;
#[cfg(target_os = "linux")]
mod sys;

#[cfg(target_os = "linux")]
pub use linux::{init_main, probe, probe_with, spawn, Running};
#[cfg(target_os = "macos")]
pub use macos::{init_main, probe, probe_with, spawn, Running};

use serde::{Deserialize, Serialize};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::time::Duration;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct Destination {
    pub host: String,
    pub port: u16,
}

impl Destination {
    /// Parse "host:port". IPv6 literals use "[::1]:443".
    pub fn parse(text: &str) -> Result<Self, String> {
        let (host, port) = text.rsplit_once(':').ok_or_else(|| format!("expected host:port, got {text:?}"))?;
        let host = host.trim_start_matches('[').trim_end_matches(']').to_ascii_lowercase();
        let port: u16 = port.parse().map_err(|_| format!("bad port in {text:?}"))?;
        if host.is_empty() || port == 0 {
            return Err(format!("bad destination {text:?}"));
        }
        Ok(Self { host, port })
    }
}

impl std::fmt::Display for Destination {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        if self.host.contains(':') { write!(f, "[{}]:{}", self.host, self.port) } else { write!(f, "{}:{}", self.host, self.port) }
    }
}

/// A plain-HTTP name inside the sandbox that the egress proxy serves itself: it checks the
/// agent's placeholder sign-in, swaps in the real one and forwards over TLS to one fixed host.
#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq, Default)]
#[serde(rename_all = "kebab-case")]
pub enum BrokerHeader {
    #[default]
    Authorization,
    XApiKey,
}

#[derive(Clone)]
pub struct Broker {
    /// Virtual host the agent's base URL names, e.g. "anthropic.broker.relay".
    pub host: String,
    /// The provider host the request goes to, always over TLS.
    pub upstream: Destination,
    /// `Authorization` value the agent holds; anything else is refused.
    pub placeholder: String,
    /// `Authorization` value sent upstream.
    pub secret: String,
    /// The one header that carries both.
    pub header: BrokerHeader,
    /// Trust anchors for the upstream. None = the public web roots (webpki-roots); tests set a test CA.
    pub trust: Option<std::sync::Arc<rustls::RootCertStore>>,
}

impl PartialEq for Broker {
    fn eq(&self, o: &Self) -> bool {
        (&self.host, &self.upstream, &self.placeholder, &self.secret) == (&o.host, &o.upstream, &o.placeholder, &o.secret)
    }
}
impl Eq for Broker {}

impl std::fmt::Debug for Broker {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Broker").field("host", &self.host).field("upstream", &self.upstream).finish_non_exhaustive()
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(tag = "mode", content = "allow", rename_all = "snake_case")]
pub enum Egress {
    /// Empty network namespace with loopback only. No proxy.
    None,
    /// Loopback only, plus an HTTP proxy at 127.0.0.1:3128 inside the sandbox
    /// that forwards to exactly these destinations and refuses everything else.
    Allow(Vec<Destination>),
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq, Default)]
pub struct Limits {
    /// Address-space cap per process (RLIMIT_AS). None = not set (Node/V8 needs large VA).
    pub memory_bytes: Option<u64>,
    /// Process cap (cgroup pids.max when delegated, else RLIMIT_NPROC).
    pub max_procs: Option<u64>,
    /// Largest file a process may write (RLIMIT_FSIZE).
    pub file_size_bytes: Option<u64>,
    /// CPU seconds per process (RLIMIT_CPU).
    pub cpu_seconds: Option<u64>,
    /// Open files per process (RLIMIT_NOFILE).
    pub open_files: Option<u64>,
}

/// What a long interactive session needs beyond a one-shot job (see session.rs).
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq, Default)]
pub struct SessionMounts {
    /// Read-write binds, (host path, path inside). `ro_binds` below one of these stay read-only,
    /// which is how a file inside a writable folder is protected. On macOS both paths are the same.
    pub rw_binds: Vec<(PathBuf, PathBuf)>,
    /// The program gets the caller's stdin, stdout and stderr themselves instead of pipes.
    pub inherit_stdio: bool,
    /// Unix socket asked about every destination that is not on the list (see proxy.rs).
    pub ask: Option<PathBuf>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct SandboxSpec {
    /// Host directory mounted read-write at /work.
    pub work_dir: PathBuf,
    /// Host directory mounted read-only at /job.
    pub job_dir: PathBuf,
    /// Host directory mounted read-write at /home/agent ($HOME). None = tmpfs.
    pub home_dir: Option<PathBuf>,
    /// Extra read-only binds, (host path, path inside). Missing host paths are skipped.
    pub ro_binds: Vec<(PathBuf, PathBuf)>,
    /// Program and arguments, resolved inside the sandbox.
    pub argv: Vec<String>,
    /// The ONLY environment the program sees (the host environment is cleared).
    pub env: Vec<(String, String)>,
    /// Working directory inside the sandbox. Default /work.
    pub cwd: Option<PathBuf>,
    pub egress: Egress,
    /// Sign-in broker for this job's egress proxy. Never serialized: the secret stays host-side.
    #[serde(skip)]
    pub broker: Option<Broker>,
    pub limits: Limits,
    /// Host uid/gid the in-sandbox "agent" user (uid 1000) maps to.
    /// None = the supervisor's own euid/egid. The supervisor must make
    /// work_dir/home_dir writable by this uid.
    pub host_uid: Option<u32>,
    pub host_gid: Option<u32>,
    /// Binary that runs as PID 1 inside (`relay-worker __sandbox-init`). None = current_exe.
    pub init_exe: Option<PathBuf>,
    /// Set for an interactive session; None for a job.
    #[serde(default)]
    pub session: Option<SessionMounts>,
}

#[derive(Debug)]
pub enum SandboxError {
    Unsupported(String),
    Setup(String),
    Io(std::io::Error),
}

impl std::fmt::Display for SandboxError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            SandboxError::Unsupported(m) => write!(f, "sandbox unsupported: {m}"),
            SandboxError::Setup(m) => write!(f, "sandbox setup failed: {m}"),
            SandboxError::Io(e) => write!(f, "sandbox io error: {e}"),
        }
    }
}

impl std::error::Error for SandboxError {}

impl From<std::io::Error> for SandboxError {
    fn from(e: std::io::Error) -> Self {
        SandboxError::Io(e)
    }
}

/// Which limits were actually applied, so the heartbeat and logs never overstate isolation.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq, Default)]
pub struct EnforcedLimits {
    pub mechanisms: Vec<String>,
}

#[cfg(target_os = "linux")]
const PROXY_URL: &str = "http://127.0.0.1:3128";

/// Turn `Limits` into rlimits for the program (clamped to our own hard limits)
/// plus the human-readable list of what is enforced. RLIMIT_NPROC is skipped
/// when the sandbox maps to host uid 0, because the kernel exempts root from it.
fn plan_limits(l: &Limits, cgroup_pids: bool, host_uid: u32) -> (Vec<(u32, u64)>, Vec<String>) {
    let mut rl = Vec::new();
    let mut names = Vec::new();
    if let (true, Some(n)) = (cgroup_pids, l.max_procs) {
        names.push(format!("cgroup:pids.max={n}"));
    }
    let wanted = [
        (libc::RLIMIT_AS, "as", l.memory_bytes),
        (libc::RLIMIT_NPROC, "nproc", if cgroup_pids || host_uid == 0 { None } else { l.max_procs }),
        (libc::RLIMIT_FSIZE, "fsize", l.file_size_bytes),
        (libc::RLIMIT_CPU, "cpu", l.cpu_seconds),
        (libc::RLIMIT_NOFILE, "nofile", l.open_files),
    ];
    for (res, name, v) in wanted {
        let Some(v) = v else { continue };
        // SAFETY: getrlimit writes into a valid rlimit struct.
        let mut cur = libc::rlimit { rlim_cur: 0, rlim_max: 0 };
        #[allow(clippy::unnecessary_cast)] // rlim_t and the resource type differ between libcs
        let hard = if unsafe { libc::getrlimit(res, &mut cur) } == 0 { cur.rlim_max as u64 } else { u64::MAX };
        let v = v.min(hard);
        #[allow(clippy::unnecessary_cast)]
        rl.push((res as u32, v));
        names.push(format!("rlimit:{name}={v}"));
    }
    (rl, names)
}

fn canonical(p: &Path, what: &str) -> Result<PathBuf, SandboxError> {
    p.canonicalize().map_err(|e| SandboxError::Setup(format!("{what} {}: {e}", p.display())))
}

/// Entry point for `relay-worker sandbox-exec --spec FILE`: run the spec, copy the
/// program's stdout/stderr through, print denied destinations to stderr as
/// `relay-sandbox: denied host:port`, exit with the program's code.
/// Sandbox setup failures exit 125.
pub fn exec_main(args: &[String]) -> u8 {
    let path = match args {
        [flag, file] if flag == "--spec" => file,
        _ => {
            eprintln!("usage: relay-worker sandbox-exec --spec FILE");
            return 2;
        }
    };
    let spec: SandboxSpec = match std::fs::read_to_string(path).map_err(|e| e.to_string()).and_then(|t| serde_json::from_str(&t).map_err(|e| e.to_string())) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("relay-sandbox: cannot read spec {path}: {e}");
            return 2;
        }
    };
    let mut job = match spawn(&spec) {
        Ok(j) => j,
        Err(e) => {
            eprintln!("relay-sandbox: {e}");
            return 125;
        }
    };
    let copy = |r: Option<Box<dyn Read + Send>>, out: fn() -> Box<dyn std::io::Write + Send>| {
        r.map(|mut r| std::thread::spawn(move || { let _ = std::io::copy(&mut r, &mut out()); }))
    };
    let threads = [copy(job.stdout(), || Box::new(std::io::stdout())), copy(job.stderr(), || Box::new(std::io::stderr()))];
    let code = loop {
        match job.wait_timeout(Duration::from_secs(3600)) {
            Ok(Some(c)) => break c,
            Ok(None) => continue,
            Err(e) => {
                eprintln!("relay-sandbox: wait: {e}");
                break 125;
            }
        }
    };
    for t in threads.into_iter().flatten() {
        let _ = t.join();
    }
    for d in job.denied_destinations() {
        eprintln!("relay-sandbox: denied {d}");
    }
    code.clamp(0, 255) as u8
}
