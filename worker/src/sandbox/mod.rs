//! Linux sandbox for one agent run. See docs/worker-protocol.md, "Sandbox".
//!
//! CONTRACT (other modules depend on these exact signatures):
//! - `probe()`                       -> Ok if namespaces + mounts work on this host.
//! - `spawn(&SandboxSpec)`           -> a `Running` job.
//! - `Running::{stdout, stderr, interrupt, kill, try_wait, wait, denied_destinations, enforced_limits, host_pid}`.
//! - `init_main` / `exec_main`       -> entry points wired in main.rs.

use serde::{Deserialize, Serialize};
use std::io::Read;
use std::path::PathBuf;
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
    pub limits: Limits,
    /// Host uid/gid the in-sandbox "agent" user (uid 1000) maps to.
    /// None = the supervisor's own euid/egid. The supervisor must make
    /// work_dir/home_dir writable by this uid.
    pub host_uid: Option<u32>,
    pub host_gid: Option<u32>,
    /// Binary that runs as PID 1 inside (`relay-worker __sandbox-init`). None = current_exe.
    pub init_exe: Option<PathBuf>,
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

/// A running sandboxed job. Dropping it kills the whole sandbox.
pub struct Running {
    _private: (),
}

impl Running {
    /// The program's stdout. Call once.
    pub fn stdout(&mut self) -> Option<Box<dyn Read + Send>> {
        unimplemented!("sandbox: stdout")
    }
    /// The program's stderr. Call once.
    pub fn stderr(&mut self) -> Option<Box<dyn Read + Send>> {
        unimplemented!("sandbox: stderr")
    }
    /// Ask the program to stop gracefully (SIGINT to its process group).
    pub fn interrupt(&self) {
        unimplemented!("sandbox: interrupt")
    }
    /// Kill every process in the sandbox (kills PID 1; the kernel reaps the namespace).
    pub fn kill(&self) {
        unimplemented!("sandbox: kill")
    }
    /// Some(exit code) once the sandbox has exited. Signals map to 128 + signo.
    pub fn try_wait(&mut self) -> std::io::Result<Option<i32>> {
        unimplemented!("sandbox: try_wait")
    }
    /// Wait up to `timeout`; None if still running.
    pub fn wait_timeout(&mut self, timeout: Duration) -> std::io::Result<Option<i32>> {
        let _ = timeout;
        unimplemented!("sandbox: wait_timeout")
    }
    /// Destinations the egress proxy refused so far, as "host:port".
    pub fn denied_destinations(&self) -> Vec<String> {
        unimplemented!("sandbox: denied_destinations")
    }
    pub fn enforced_limits(&self) -> EnforcedLimits {
        unimplemented!("sandbox: enforced_limits")
    }
    /// Host PID of the sandbox's PID 1.
    pub fn host_pid(&self) -> i32 {
        unimplemented!("sandbox: host_pid")
    }
}

/// Check that this host can build the sandbox (user, mount, pid and net namespaces).
pub fn probe() -> Result<(), SandboxError> {
    Err(SandboxError::Unsupported("not implemented yet".into()))
}

pub fn spawn(spec: &SandboxSpec) -> Result<Running, SandboxError> {
    let _ = spec;
    Err(SandboxError::Unsupported("not implemented yet".into()))
}

/// Entry point for `relay-worker __sandbox-init`.
pub fn init_main(args: &[String]) -> u8 {
    let _ = args;
    eprintln!("sandbox init not implemented");
    1
}

/// Entry point for `relay-worker sandbox-exec --spec FILE`: run the spec, copy the
/// program's stdout/stderr through, print denied destinations to stderr as
/// `relay-sandbox: denied host:port`, exit with the program's code.
pub fn exec_main(args: &[String]) -> u8 {
    let _ = args;
    eprintln!("sandbox-exec not implemented");
    1
}
