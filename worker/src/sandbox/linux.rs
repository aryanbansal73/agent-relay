//! Linux backend: user, mount, PID and network namespaces (see mod.rs for the contract).

use super::*;
use super::{init, proxy, spawn as spawner, sys};
use std::io::Read;
use std::os::fd::{AsRawFd, OwnedFd};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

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
    _cgroup: Option<spawner::Cgroup>,
    _runtime: spawner::RuntimeDir,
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
    /// Ask the program to stop (SIGTERM to its process group).
    pub fn terminate(&self) {
        self.signal(libc::SIGTERM);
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
    let dir = spawner::RuntimeDir::create(ids)?;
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
        broker: None,
        session: None,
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
    let inherit = spec.session.as_ref().is_some_and(|x| x.inherit_stdio);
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
    let runtime = spawner::RuntimeDir::create(owner)?;
    let proxy = match &spec.egress {
        Egress::None => None,
        Egress::Allow(list) => Some(proxy::Proxy::start(&runtime.socket(), list.clone(), owner, spec.broker.clone(), spec.session.as_ref().and_then(|x| x.ask.clone()))?),
    };
    let cgroup = spec.limits.max_procs.and_then(spawner::Cgroup::try_create);
    let mut names = Vec::new();
    let root = runtime.root();
    let proxy_socket = proxy.as_ref().map(|_| runtime.socket());
    let launched = spawner::launch(&init_exe, uid, gid, cgroup.as_ref(), inherit, |cgroup_used| {
        let (rlimits, n) = plan_limits(&spec.limits, cgroup_used, uid);
        names = n;
        init::InitConfig { spec: inner, root, proxy_socket, rlimits }
    })?;
    Ok(Running {
        pid: launched.pid,
        pidfd: launched.pidfd,
        reaped: AtomicBool::new(false),
        status: None,
        stdout: launched.stdout.map(Into::into),
        stderr: launched.stderr.map(Into::into),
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

