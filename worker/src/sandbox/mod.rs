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

mod init;
mod proxy;
mod spawn;
mod sys;

use serde::{Deserialize, Serialize};
use std::io::Read;
use std::os::fd::{AsRawFd, OwnedFd};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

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
    pid: libc::pid_t,
    pidfd: Option<OwnedFd>,
    reaped: AtomicBool,
    status: Option<i32>,
    stdout: Option<std::fs::File>,
    stderr: Option<std::fs::File>,
    limits: EnforcedLimits,
    // Drop order matters: init is killed in Drop::drop first, then these go.
    lifeline: Option<OwnedFd>,
    proxy: Option<proxy::Proxy>,
    _cgroup: Option<spawn::Cgroup>,
    _runtime: spawn::RuntimeDir,
}

impl Running {
    /// The program's stdout. Call once.
    pub fn stdout(&mut self) -> Option<Box<dyn Read + Send>> {
        self.stdout.take().map(|f| Box::new(f) as Box<dyn Read + Send>)
    }
    /// The program's stderr. Call once.
    pub fn stderr(&mut self) -> Option<Box<dyn Read + Send>> {
        self.stderr.take().map(|f| Box::new(f) as Box<dyn Read + Send>)
    }
    /// Ask the program to stop gracefully (SIGINT to its process group).
    pub fn interrupt(&self) {
        self.signal(libc::SIGINT);
    }
    /// Kill every process in the sandbox (kills PID 1; the kernel reaps the namespace).
    pub fn kill(&self) {
        self.signal(libc::SIGKILL);
    }
    fn signal(&self, sig: libc::c_int) {
        match &self.pidfd {
            Some(fd) => {
                let _ = sys::pidfd_signal(fd.as_raw_fd(), sig);
            }
            None if !self.reaped.load(Ordering::SeqCst) => {
                // SAFETY: pid is our unreaped child (checked above), so it is not recycled.
                unsafe { libc::kill(self.pid, sig) };
            }
            None => {}
        }
    }
    /// Some(exit code) once the sandbox has exited. Signals map to 128 + signo.
    pub fn try_wait(&mut self) -> std::io::Result<Option<i32>> {
        if let Some(s) = self.status {
            return Ok(Some(s));
        }
        let mut st = 0;
        // SAFETY: non-blocking wait for our own child.
        let r = sys::cvt(unsafe { libc::waitpid(self.pid, &mut st, libc::WNOHANG) })?;
        if r == 0 {
            return Ok(None);
        }
        self.reaped.store(true, Ordering::SeqCst);
        let code = if libc::WIFEXITED(st) { libc::WEXITSTATUS(st) } else { 128 + libc::WTERMSIG(st) };
        self.status = Some(code);
        Ok(Some(code))
    }
    /// Wait up to `timeout`; None if still running.
    pub fn wait_timeout(&mut self, timeout: Duration) -> std::io::Result<Option<i32>> {
        let deadline = Instant::now() + timeout;
        loop {
            if let Some(code) = self.try_wait()? {
                return Ok(Some(code));
            }
            let left = deadline.saturating_duration_since(Instant::now());
            if left.is_zero() {
                return Ok(None);
            }
            let slice = left.min(Duration::from_millis(200));
            match &self.pidfd {
                Some(fd) => {
                    let mut p = libc::pollfd { fd: fd.as_raw_fd(), events: libc::POLLIN, revents: 0 };
                    // SAFETY: p is a valid pollfd; a pidfd becomes readable when the process exits.
                    unsafe { libc::poll(&mut p, 1, slice.as_millis().max(1) as i32) };
                }
                None => std::thread::sleep(slice.min(Duration::from_millis(20))),
            }
        }
    }
    /// Destinations the egress proxy refused so far, as "host:port".
    pub fn denied_destinations(&self) -> Vec<String> {
        self.proxy.as_ref().map(|p| p.denied()).unwrap_or_default()
    }
    pub fn enforced_limits(&self) -> EnforcedLimits {
        self.limits.clone()
    }
    /// Host PID of the sandbox's PID 1.
    pub fn host_pid(&self) -> i32 {
        self.pid
    }
}

impl Drop for Running {
    fn drop(&mut self) {
        if self.status.is_none() {
            self.kill();
            let mut st = 0;
            // SAFETY: blocking wait for our own child, which was just sent SIGKILL.
            unsafe { libc::waitpid(self.pid, &mut st, 0) };
            self.reaped.store(true, Ordering::SeqCst);
        }
        self.lifeline.take();
        if let Some(mut p) = self.proxy.take() {
            p.stop();
        }
    }
}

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

/// Check that this host can build the sandbox (user, mount, pid and net namespaces).
pub fn probe() -> Result<(), SandboxError> {
    probe_with(&std::env::current_exe()?)
}

/// `probe()` with an explicit init binary (the `relay-worker` executable).
/// Spawns `true` in a minimal sandbox with egress allowed to nothing, so user,
/// mount, PID and network namespaces, the mounts, loopback and the forwarder
/// are all exercised.
pub fn probe_with(init_exe: &Path) -> Result<(), SandboxError> {
    let program = ["/bin/true", "/usr/bin/true"].into_iter().find(|p| Path::new(p).exists())
        .ok_or_else(|| SandboxError::Setup("probe needs /bin/true or /usr/bin/true on the host".into()))?;
    // SAFETY: geteuid has no preconditions.
    let ids = (unsafe { libc::geteuid() } == 0).then_some((65534u32, 65534u32));
    let dir = spawn::RuntimeDir::create(ids)?;
    let (work, job) = (dir.path.join("work"), dir.path.join("job"));
    std::fs::create_dir(&work)?;
    std::fs::create_dir(&job)?;
    if let Some((u, g)) = ids {
        for p in [&work, &job] {
            std::os::unix::fs::chown(p, Some(u), Some(g))?;
        }
    }
    let spec = SandboxSpec {
        work_dir: work.clone(),
        job_dir: job.clone(),
        home_dir: None,
        ro_binds: ["/usr", "/lib", "/lib64", "/lib32", "/bin", "/sbin"].iter().map(|p| (PathBuf::from(p), PathBuf::from(p))).collect(),
        argv: vec![program.to_string()],
        env: vec![("PATH".into(), "/usr/bin:/bin".into())],
        cwd: None,
        egress: Egress::Allow(Vec::new()),
        limits: Limits { max_procs: Some(64), ..Limits::default() },
        host_uid: ids.map(|i| i.0),
        host_gid: ids.map(|i| i.1),
        init_exe: Some(init_exe.to_path_buf()),
    };
    let result = (|| {
        let mut job = spawn(&spec)?;
        match job.wait_timeout(Duration::from_secs(20))? {
            Some(0) => Ok(()),
            Some(code) => {
                let mut err = String::new();
                if let Some(mut e) = job.stderr() {
                    let _ = e.read_to_string(&mut err);
                }
                Err(SandboxError::Setup(format!("probe program exited with {code}: {}", err.trim())))
            }
            None => Err(SandboxError::Setup("probe program did not finish within 20 seconds".into())),
        }
    })();
    let _ = std::fs::remove_dir(&work);
    let _ = std::fs::remove_dir(&job);
    result
}

pub fn spawn(spec: &SandboxSpec) -> Result<Running, SandboxError> {
    if spec.argv.is_empty() {
        return Err(SandboxError::Setup("argv is empty".into()));
    }
    // SAFETY: geteuid/getegid have no preconditions.
    let (euid, egid) = unsafe { (libc::geteuid(), libc::getegid()) };
    let uid = spec.host_uid.unwrap_or(euid);
    let gid = spec.host_gid.unwrap_or(egid);
    if euid != 0 && (uid != euid || gid != egid) {
        return Err(SandboxError::Setup(format!("host_uid/host_gid {uid}/{gid} need a root supervisor (running as {euid}/{egid})")));
    }
    if uid == 0 || gid == 0 {
        // Host uid/gid 0 would let the sandbox's own uid 0 write /proc/sys, cgroups and
        // anything else root owns. Run as an unprivileged user or name a dedicated host id.
        return Err(SandboxError::Setup(format!("refusing to map the sandbox to host uid/gid {uid}/{gid}: set host_uid and host_gid to an unprivileged id")));
    }
    let owner = (euid == 0).then_some((uid, gid));
    let init_exe = match &spec.init_exe {
        Some(p) => canonical(p, "init_exe")?,
        None => std::env::current_exe()?,
    };
    let mut inner = spec.clone();
    inner.work_dir = canonical(&spec.work_dir, "work_dir")?;
    inner.job_dir = canonical(&spec.job_dir, "job_dir")?;
    inner.home_dir = spec.home_dir.as_deref().map(|h| canonical(h, "home_dir")).transpose()?;
    if let Egress::Allow(_) = spec.egress {
        for (k, v) in [("HTTP_PROXY", PROXY_URL), ("HTTPS_PROXY", PROXY_URL), ("http_proxy", PROXY_URL), ("https_proxy", PROXY_URL), ("NO_PROXY", ""), ("no_proxy", "")] {
            if !inner.env.iter().any(|(e, _)| e == k) {
                inner.env.push((k.into(), v.into()));
            }
        }
    }
    let runtime = spawn::RuntimeDir::create(owner)?;
    let proxy = match &spec.egress {
        Egress::None => None,
        Egress::Allow(list) => Some(proxy::Proxy::start(&runtime.socket(), list.clone(), owner)?),
    };
    let cgroup = spec.limits.max_procs.and_then(spawn::Cgroup::try_create);
    let mut names = Vec::new();
    let root = runtime.root();
    let proxy_socket = proxy.as_ref().map(|_| runtime.socket());
    let launched = spawn::launch(&init_exe, uid, gid, cgroup.as_ref(), |cgroup_used| {
        let (rlimits, n) = plan_limits(&spec.limits, cgroup_used, uid);
        names = n;
        init::InitConfig { spec: inner, root, proxy_socket, rlimits }
    })?;
    Ok(Running {
        pid: launched.pid,
        pidfd: launched.pidfd,
        reaped: AtomicBool::new(false),
        status: None,
        stdout: Some(launched.stdout.into()),
        stderr: Some(launched.stderr.into()),
        limits: EnforcedLimits { mechanisms: names },
        lifeline: Some(launched.lifeline),
        proxy,
        _cgroup: if launched.cgroup_used { cgroup } else { None },
        _runtime: runtime,
    })
}

/// Entry point for `relay-worker __sandbox-init`.
pub fn init_main(args: &[String]) -> u8 {
    init::main(args)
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
