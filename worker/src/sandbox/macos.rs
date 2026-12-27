//! macOS backend: Seatbelt (`/usr/bin/sandbox-exec`) plus a host-side egress proxy.
//!
//! Same contract as the Linux backend (see mod.rs). macOS has no mount namespace, so the
//! in-sandbox paths the supervisor uses (/work, /job, /home/agent, /tmp and the inside path
//! of each read-only bind) are rewritten to their host paths in argv, env and cwd, and the
//! Seatbelt profile allows exactly those host paths.
//!
//! What the profile enforces:
//! - default deny; file reads only from system locations (/usr, /bin, /sbin, /System,
//!   /Library, /private/etc, dyld and timezone data, a few /dev nodes, Homebrew and
//!   /usr/local for runtimes like Node) plus the job's own directories and read-only binds;
//! - file writes only to the job's work, home and temporary directories (and /dev/null);
//! - no outbound network at all, or, with an allowlist, outbound TCP only to the job's proxy on
//!   127.0.0.1:<port>, which forwards to the allowlisted destinations and refuses the rest;
//!   binding and accepting on loopback is allowed so test runners work.
//!
//! Weaker than Linux, and reported as such in `enforced_limits`:
//! - the agent runs as the worker's own uid (no user namespace);
//! - no PID namespace: kill/interrupt reach the job's process group, and a process that
//!   calls setsid() leaves the group (the sandbox profile still applies to it);
//! - file *metadata* (names, sizes) is readable everywhere so runtimes can stat parent
//!   directories; contents outside the allowed paths are not;
//! - RLIMIT_NPROC is per user on macOS, so it is not applied;
//! - sandbox-exec is deprecated by Apple, though still shipped and used by major tools.
//!
//! The profile is our own. Its shape (deny default, system read paths, the mach services a
//! Node or Rust CLI needs) follows the public Seatbelt policies of OpenAI Codex CLI
//! (Apache-2.0) and Anthropic's sandbox-runtime (Apache-2.0); no code is copied from either.

use super::*;
use super::proxy;
use std::io::Read;
use std::net::{Shutdown, TcpListener, TcpStream};
use std::os::unix::net::UnixStream;
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

const SANDBOX_EXEC: &str = "/usr/bin/sandbox-exec";
const TRACK_INTERVAL: Duration = Duration::from_millis(100);

/// (pid, start time) of every process, with its parent, from libproc.
fn process_table() -> Vec<(libc::pid_t, libc::pid_t, u64)> {
    let mut pids = vec![0 as libc::pid_t; 16384];
    let bytes = (pids.len() * std::mem::size_of::<libc::pid_t>()) as libc::c_int;
    // SAFETY: the buffer is valid for `bytes` bytes.
    let n = unsafe { libc::proc_listallpids(pids.as_mut_ptr().cast(), bytes) };
    pids.truncate(n.max(0) as usize);
    pids.into_iter()
        .filter(|&p| p > 1)
        .filter_map(|pid| bsd_info(pid).map(|i| (pid, i.pbi_ppid as libc::pid_t, i.pbi_start_tvsec)))
        .collect()
}

fn bsd_info(pid: libc::pid_t) -> Option<libc::proc_bsdinfo> {
    // SAFETY: proc_bsdinfo is plain data; proc_pidinfo writes at most `size` bytes into it.
    let mut info: libc::proc_bsdinfo = unsafe { std::mem::zeroed() };
    let size = std::mem::size_of::<libc::proc_bsdinfo>() as libc::c_int;
    let r = unsafe { libc::proc_pidinfo(pid, libc::PROC_PIDTBSDINFO, 0, (&mut info as *mut libc::proc_bsdinfo).cast(), size) };
    (r == size).then_some(info)
}

/// Records every descendant of the job's leader while it runs, so `kill` reaches processes that
/// left the process group with setsid() even after their parent exited and they were reparented.
/// Best effort: a process that forks, detaches and loses its parent within one 100 ms sample is
/// missed.
struct Tracker {
    seen: Arc<std::sync::Mutex<std::collections::HashMap<libc::pid_t, u64>>>,
    stop: Arc<AtomicBool>,
    thread: Option<std::thread::JoinHandle<()>>,
}

impl Tracker {
    fn start(leader: libc::pid_t) -> Self {
        let seen = Arc::new(std::sync::Mutex::new(std::collections::HashMap::new()));
        let stop = Arc::new(AtomicBool::new(false));
        let (s, st) = (seen.clone(), stop.clone());
        let thread = std::thread::Builder::new().name("relay-sandbox-tracker".into()).spawn(move || {
            while !st.load(Ordering::SeqCst) {
                Self::sample(leader, &s);
                std::thread::sleep(TRACK_INTERVAL);
            }
        }).ok();
        Self { seen, stop, thread }
    }

    fn sample(leader: libc::pid_t, seen: &std::sync::Mutex<std::collections::HashMap<libc::pid_t, u64>>) {
        let table = process_table();
        let mut known = seen.lock().unwrap();
        if let Some((_, _, start)) = table.iter().find(|(p, _, _)| *p == leader) {
            known.entry(leader).or_insert(*start);
        }
        loop {
            let before = known.len();
            for (pid, ppid, start) in &table {
                if !known.contains_key(pid) && known.contains_key(ppid) {
                    known.insert(*pid, *start);
                }
            }
            if known.len() == before {
                break;
            }
        }
    }

    /// SIGKILL every recorded process that is still the same process (same start time).
    fn kill_all(&self, leader: libc::pid_t) {
        Self::sample(leader, &self.seen);
        for (pid, start) in self.seen.lock().unwrap().iter() {
            if bsd_info(*pid).is_some_and(|i| i.pbi_start_tvsec == *start) {
                // SAFETY: pid is a recorded descendant with an unchanged start time (not recycled).
                unsafe { libc::kill(*pid, libc::SIGKILL) };
            }
        }
    }
}

impl Drop for Tracker {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        if let Some(t) = self.thread.take() {
            let _ = t.join();
        }
    }
}

/// System locations a CLI may read. Homebrew and /usr/local hold Node and similar runtimes.
const SYSTEM_READ: &[&str] = &[
    "/usr", "/bin", "/sbin", "/System", "/Library", "/private/etc", "/private/var/db/dyld",
    "/private/var/db/timezone", "/private/var/select", "/opt/homebrew", "/usr/local",
    "/Applications/Xcode.app/Contents/Developer",
];
const DEV_READ: &[&str] = &["/dev/null", "/dev/zero", "/dev/random", "/dev/urandom", "/dev/fd"];
/// Mach services needed for name lookup, TLS certificate checks, logging and notifications.
const MACH: &[&str] = &[
    "com.apple.system.opendirectoryd.libinfo", "com.apple.system.notification_center", "com.apple.logd",
    "com.apple.system.logger", "com.apple.trustd", "com.apple.trustd.agent", "com.apple.SecurityServer",
    "com.apple.system.DirectoryService.libinfo_v1", "com.apple.coreservices.launchservicesd",
    "com.apple.cfprefsd.daemon", "com.apple.cfprefsd.agent", "com.apple.diagnosticd",
    "com.apple.analyticsd", "com.apple.dnssd.service", "com.apple.mDNSResponder",
];

/// Quote a string for the Seatbelt profile language (a Scheme string literal).
fn sb_str(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            c if c.is_control() => {}
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

/// The profile for one job. `read` and `write` are canonical host paths; `proxy_port`
/// is the only network destination when Some. `protect` stays unwritable, also inside `write`:
/// Seatbelt applies the last rule that matches.
pub(crate) fn profile(read: &[PathBuf], write: &[PathBuf], proxy_port: Option<u16>, protect: &[PathBuf]) -> String {
    let mut p = String::from("(version 1)\n(deny default)\n");
    p.push_str("(allow process-exec)\n(allow process-fork)\n(allow signal (target same-sandbox))\n");
    p.push_str("(allow sysctl-read)\n(allow file-read-metadata)\n(allow ipc-posix-shm-read-data)\n");
    p.push_str("(allow ipc-posix-sem)\n(allow user-preference-read)\n(allow iokit-get-properties)\n");
    p.push_str("(allow mach-lookup\n");
    for m in MACH {
        p.push_str(&format!("  (global-name {})\n", sb_str(m)));
    }
    // dyld reads the root directory itself while starting any program.
    p.push_str(")\n(allow file-read*\n  (literal \"/\")\n");
    for s in SYSTEM_READ {
        p.push_str(&format!("  (subpath {})\n", sb_str(s)));
    }
    for d in DEV_READ {
        p.push_str(&format!("  (subpath {})\n", sb_str(d)));
    }
    for r in read.iter().chain(write) {
        p.push_str(&format!("  (subpath {})\n", sb_str(&r.to_string_lossy())));
    }
    // The directory that holds each read-only path may be listed (names only, not opened):
    // Python's importer lists a sys.path entry before importing a package from it.
    for r in read {
        if let Some(parent) = r.parent().filter(|p| *p != Path::new("/")) {
            p.push_str(&format!("  (literal {})\n", sb_str(&parent.to_string_lossy())));
        }
    }
    p.push_str(")\n(allow file-write*\n  (literal \"/dev/null\")\n");
    for w in write {
        p.push_str(&format!("  (subpath {})\n", sb_str(&w.to_string_lossy())));
    }
    p.push_str(")\n");
    if !protect.is_empty() {
        p.push_str("(deny file-write*\n");
        for x in protect {
            p.push_str(&format!("  (subpath {})\n", sb_str(&x.to_string_lossy())));
            // A parent may not be renamed or removed either, or a copy could take its place.
            for parent in x.ancestors().skip(1).filter(|a| write.iter().any(|w| a.starts_with(w))) {
                p.push_str(&format!("  (literal {})\n", sb_str(&parent.to_string_lossy())));
            }
        }
        p.push_str(")\n");
    }
    p.push_str("(allow file-ioctl (literal \"/dev/null\"))\n");
    // Test runners (and pytest plugins) bind loopback ports. Binding and accepting on loopback is
    // allowed; connecting out is not, so other services on this Mac stay unreachable.
    p.push_str("(allow network-bind (local ip \"localhost:*\"))\n(allow network-inbound (local ip \"localhost:*\"))\n");
    if let Some(port) = proxy_port {
        p.push_str(&format!("(allow network-outbound (remote ip {}))\n", sb_str(&format!("localhost:{port}"))));
    }
    p
}

/// Replace every in-sandbox path (/work, /job, /home/agent, /tmp, read-only bind targets)
/// with its host path wherever it appears as a whole path component sequence: whole values,
/// PATH lists, and paths inside longer text such as the prompt or a `python -c` script.
pub(crate) fn rewrite(text: &str, maps: &[(String, String)]) -> String {
    let mut maps: Vec<&(String, String)> = maps.iter().collect();
    maps.sort_by_key(|(inside, _)| std::cmp::Reverse(inside.len()));
    let path_char = |c: char| c.is_ascii_alphanumeric() || "._-".contains(c);
    let mut out = String::with_capacity(text.len());
    let mut i = 0;
    'scan: while i < text.len() {
        let rest = &text[i..];
        let before = text[..i].chars().next_back();
        if rest.starts_with('/') && !before.is_some_and(|c| path_char(c) || c == '/') {
            for (inside, host) in &maps {
                if let Some(after) = rest.strip_prefix(inside.as_str()) {
                    if !after.chars().next().is_some_and(path_char) {
                        out.push_str(host);
                        i += inside.len();
                        continue 'scan;
                    }
                }
            }
        }
        let c = rest.chars().next().unwrap();
        out.push(c);
        i += c.len_utf8();
    }
    out
}

/// The supervisor writes job.json and prompt.md with in-sandbox paths; give the agent host paths.
fn rewrite_job_files(job: &Path, maps: &[(String, String)]) -> std::io::Result<()> {
    for entry in std::fs::read_dir(job)?.flatten() {
        let path = entry.path();
        let is_text = matches!(path.extension().and_then(|e| e.to_str()), Some("json" | "md" | "txt"));
        if !is_text || !entry.file_type()?.is_file() {
            continue;
        }
        let Ok(text) = std::fs::read_to_string(&path) else { continue };
        let mapped = rewrite(&text, maps);
        if mapped != text {
            std::fs::write(&path, mapped)?;
        }
    }
    Ok(())
}

/// A per-job directory under $TMPDIR holding `tmp/` (the job's TMPDIR) and `proxy.sock`.
struct RuntimeDir {
    path: PathBuf,
}

impl RuntimeDir {
    fn create() -> std::io::Result<Self> {
        static N: AtomicU64 = AtomicU64::new(0);
        let base = std::env::temp_dir().canonicalize()?;
        let nanos = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.subsec_nanos()).unwrap_or(0);
        let path = base.join(format!("relay-sbx-{}-{}-{:x}", std::process::id(), N.fetch_add(1, Ordering::SeqCst), nanos));
        std::fs::DirBuilder::new().mode(0o700).create(&path)?;
        std::fs::DirBuilder::new().mode(0o700).create(path.join("tmp"))?;
        Ok(Self { path })
    }
}

use std::os::unix::fs::DirBuilderExt;

impl Drop for RuntimeDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.path);
    }
}

/// TCP front for the Unix-socket egress proxy: the sandbox may reach only this port.
struct TcpFront {
    port: u16,
    stop: Arc<AtomicBool>,
    thread: Option<std::thread::JoinHandle<()>>,
}

impl TcpFront {
    fn start(socket: PathBuf) -> std::io::Result<Self> {
        let listener = TcpListener::bind(("127.0.0.1", 0))?;
        let port = listener.local_addr()?.port();
        let stop = Arc::new(AtomicBool::new(false));
        let s = stop.clone();
        let thread = std::thread::Builder::new().name("relay-egress-front".into()).spawn(move || {
            for conn in listener.incoming() {
                if s.load(Ordering::SeqCst) {
                    break;
                }
                let Ok(conn) = conn else { continue };
                let socket = socket.clone();
                std::thread::spawn(move || {
                    if let Ok(up) = UnixStream::connect(&socket) {
                        proxy::splice(conn, up, &[]);
                    } else {
                        let _ = conn.shutdown(Shutdown::Both);
                    }
                });
            }
        })?;
        Ok(Self { port, stop, thread: Some(thread) })
    }
}

impl Drop for TcpFront {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        let _ = TcpStream::connect(("127.0.0.1", self.port)); // wake the accept loop
        if let Some(t) = self.thread.take() {
            let _ = t.join();
        }
    }
}

/// A running sandboxed job. Dropping it kills the job's whole process group.
pub struct Running {
    child: Child,
    pgid: libc::pid_t,
    tracker: Tracker,
    reaper: Option<Child>,
    status: Option<i32>,
    limits: EnforcedLimits,
    front: Option<TcpFront>,
    proxy: Option<proxy::Proxy>,
    _runtime: RuntimeDir,
}

fn code(status: std::process::ExitStatus) -> i32 {
    status.code().unwrap_or_else(|| 128 + status.signal().unwrap_or(0))
}

impl Running {
    pub fn stdout(&mut self) -> Option<Box<dyn Read + Send>> {
        self.child.stdout.take().map(|s| Box::new(s) as Box<dyn Read + Send>)
    }
    pub fn stderr(&mut self) -> Option<Box<dyn Read + Send>> {
        self.child.stderr.take().map(|s| Box::new(s) as Box<dyn Read + Send>)
    }
    pub fn interrupt(&self) {
        self.signal(libc::SIGINT);
    }
    /// Ask the program to stop (SIGTERM to its process group).
    pub fn terminate(&self) {
        self.signal(libc::SIGTERM);
    }
    pub fn kill(&self) {
        self.signal(libc::SIGKILL);
        self.tracker.kill_all(self.pgid);
    }
    fn signal(&self, sig: libc::c_int) {
        // The group outlives its leader, so signal it even after the leader was reaped.
        // SAFETY: killpg on the group we created; a stale group id has no members.
        unsafe { libc::killpg(self.pgid, sig) };
    }
    pub fn try_wait(&mut self) -> std::io::Result<Option<i32>> {
        if self.status.is_none() {
            self.status = self.child.try_wait()?.map(code);
        }
        Ok(self.status)
    }
    pub fn wait_timeout(&mut self, timeout: Duration) -> std::io::Result<Option<i32>> {
        let deadline = Instant::now() + timeout;
        loop {
            if let Some(c) = self.try_wait()? {
                return Ok(Some(c));
            }
            let left = deadline.saturating_duration_since(Instant::now());
            if left.is_zero() {
                return Ok(None);
            }
            std::thread::sleep(left.min(Duration::from_millis(20)));
        }
    }
    pub fn denied_destinations(&self) -> Vec<String> {
        self.proxy.as_ref().map(|p| p.denied()).unwrap_or_default()
    }
    pub fn enforced_limits(&self) -> EnforcedLimits {
        self.limits.clone()
    }
    pub fn host_pid(&self) -> i32 {
        self.pgid
    }
}

impl Drop for Running {
    fn drop(&mut self) {
        self.kill();
        if self.status.is_none() {
            let _ = self.child.wait();
        }
        if let Some(mut r) = self.reaper.take() {
            drop(r.stdin.take()); // EOF: the reaper sweeps anything left and exits
            let _ = r.wait();
        }
        self.front.take();
        if let Some(mut p) = self.proxy.take() {
            p.stop();
        }
    }
}

/// Check that Seatbelt works here: run /usr/bin/true under a deny-default profile.
pub fn probe() -> Result<(), SandboxError> {
    probe_with(&std::env::current_exe()?)
}

/// `probe()` with an explicit `relay-worker` binary (it runs the job's reaper).
pub fn probe_with(init_exe: &Path) -> Result<(), SandboxError> {
    if !Path::new(SANDBOX_EXEC).exists() {
        return Err(SandboxError::Unsupported(format!("{SANDBOX_EXEC} not found")));
    }
    let dir = RuntimeDir::create()?;
    let spec = SandboxSpec {
        work_dir: dir.path.join("tmp"),
        job_dir: dir.path.join("tmp"),
        home_dir: None,
        ro_binds: vec![],
        argv: vec!["/usr/bin/true".into()],
        env: vec![("PATH".into(), "/usr/bin:/bin".into())],
        cwd: None,
        egress: Egress::Allow(Vec::new()),
        limits: Limits::default(),
        host_uid: None,
        host_gid: None,
        init_exe: Some(init_exe.to_path_buf()),
        broker: None,
        session: None,
    };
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
}

pub fn spawn(spec: &SandboxSpec) -> Result<Running, SandboxError> {
    if spec.argv.is_empty() {
        return Err(SandboxError::Setup("argv is empty".into()));
    }
    // SAFETY: geteuid has no preconditions.
    let euid = unsafe { libc::geteuid() };
    if euid == 0 {
        return Err(SandboxError::Setup("refusing to run agents as root on macOS: run the worker as a normal user".into()));
    }
    if spec.host_uid.is_some_and(|u| u != euid) || spec.host_gid.is_some() && spec.host_gid != Some(unsafe { libc::getegid() }) {
        return Err(SandboxError::Setup("host_uid/host_gid are not supported on macOS: the agent runs as the worker's user".into()));
    }
    let work = canonical(&spec.work_dir, "work_dir")?;
    let job = canonical(&spec.job_dir, "job_dir")?;
    let home = spec.home_dir.as_deref().map(|h| canonical(h, "home_dir")).transpose()?;
    let runtime = RuntimeDir::create()?;
    let tmp = runtime.path.join("tmp");

    let s = |p: &Path| p.to_string_lossy().into_owned();
    let home_or_tmp = home.clone().unwrap_or_else(|| tmp.clone());
    let mut maps: Vec<(String, String)> = vec![
        ("/work".into(), s(&work)),
        ("/job".into(), s(&job)),
        ("/home/agent".into(), s(&home_or_tmp)),
        ("/tmp".into(), s(&tmp)),
    ];
    // The local adapter runs `relay-worker local-agent`, which Linux mounts at /.relay/init.
    let init = match &spec.init_exe { Some(p) => canonical(p, "init_exe")?, None => std::env::current_exe()?.canonicalize()? };
    maps.push(("/.relay/init".into(), s(&init)));
    let mut read = vec![job.clone(), init.clone()];
    for (host, inside) in &spec.ro_binds {
        let Ok(host) = host.canonicalize() else { continue }; // missing binds are skipped, as on Linux
        if &host != inside {
            maps.push((s(inside), s(&host)));
        }
        read.push(host);
    }
    let mut write = vec![work.clone(), tmp.clone()];
    let mut protect = vec![];
    if let Some(session) = &spec.session {
        // Paths are the same inside and outside, and the text the program gets is a person's: leave it alone.
        maps.clear();
        for (host, _) in &session.rw_binds {
            write.push(canonical(host, "writable path")?);
        }
        protect = read.iter().filter(|r| write.iter().any(|w| r.starts_with(w) && *r != w)).cloned().collect();
    }
    if let Some(h) = &home {
        write.push(h.clone());
    }

    let (proxy, front) = match &spec.egress {
        Egress::None => (None, None),
        Egress::Allow(list) => {
            let socket = runtime.path.join("proxy.sock");
            let proxy = proxy::Proxy::start(&socket, list.clone(), None, spec.broker.clone(), spec.session.as_ref().and_then(|x| x.ask.clone()))?;
            (Some(proxy), Some(TcpFront::start(socket)?))
        }
    };
    let proxy_url = front.as_ref().map(|f| format!("http://127.0.0.1:{}", f.port));

    rewrite_job_files(&job, &maps)?;
    let argv: Vec<String> = spec.argv.iter().map(|a| rewrite(a, &maps)).collect();
    let mut cmd = Command::new(SANDBOX_EXEC);
    cmd.arg("-p").arg(profile(&read, &write, front.as_ref().map(|f| f.port), &protect)).arg("--").args(&argv);
    cmd.env_clear().stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped());
    if spec.session.as_ref().is_some_and(|x| x.inherit_stdio) {
        cmd.stdin(Stdio::inherit()).stdout(Stdio::inherit()).stderr(Stdio::inherit());
    }
    if spec.session.is_some() && !spec.env.iter().any(|(k, _)| k == "TMPDIR") {
        cmd.env("TMPDIR", &tmp);
    }
    let proxy_keys = ["HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"];
    for (k, v) in &spec.env {
        let v = match (&proxy_url, proxy_keys.contains(&k.as_str())) {
            (Some(url), true) => url.clone(),
            _ => rewrite(v, &maps),
        };
        cmd.env(k, v);
    }
    if let Some(url) = &proxy_url {
        for (k, v) in proxy_keys.iter().map(|k| (*k, url.as_str())).chain([("NO_PROXY", ""), ("no_proxy", "")]) {
            if !spec.env.iter().any(|(e, _)| e == k) {
                cmd.env(k, v);
            }
        }
    }
    let cwd = spec.cwd.as_ref().map(|c| PathBuf::from(rewrite(&s(c), &maps))).unwrap_or_else(|| work.clone());
    cmd.current_dir(cwd).process_group(0);

    let (rlimits, mut names) = plan_limits(&Limits { max_procs: None, ..spec.limits.clone() }, false, euid);
    // SAFETY: only async-signal-safe setrlimit calls between fork and exec.
    unsafe {
        cmd.pre_exec(move || {
            for (res, v) in &rlimits {
                let lim = libc::rlimit { rlim_cur: *v, rlim_max: *v };
                if libc::setrlimit(*res as libc::c_int, &lim) != 0 {
                    return Err(std::io::Error::last_os_error());
                }
            }
            Ok(())
        });
    }
    let child = cmd.spawn().map_err(|e| SandboxError::Setup(format!("cannot start {SANDBOX_EXEC}: {e}")))?;
    let pgid = child.id() as libc::pid_t;
    let mut mechanisms = vec!["seatbelt:sandbox-exec".to_string(), "process-group".to_string()];
    mechanisms.push(if proxy.is_some() { "egress:proxy-only".into() } else { "egress:none".into() });
    mechanisms.append(&mut names);
    if spec.limits.max_procs.is_some() {
        mechanisms.push("nproc:not-enforced-on-macos".into());
    }
    mechanisms.push("kill:group+descendant-tracking".into());
    let tracker = Tracker::start(pgid);
    // The reaper kills the job if this supervisor dies (even by SIGKILL): it waits for EOF on a
    // pipe only we hold open. It is the same binary, run as `__sandbox-init <leader pid>`.
    let reaper = Command::new(&init)
        .arg("__sandbox-init")
        .arg(pgid.to_string())
        .env_clear()
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .process_group(0)
        .spawn();
    let reaper = match reaper {
        Ok(r) => r,
        Err(e) => {
            // SAFETY: killpg on the group we just created.
            unsafe { libc::killpg(pgid, libc::SIGKILL) };
            return Err(SandboxError::Setup(format!("cannot start the job reaper {}: {e}", init.display())));
        }
    };
    Ok(Running { child, pgid, tracker, reaper: Some(reaper), status: None, limits: EnforcedLimits { mechanisms }, front, proxy, _runtime: runtime })
}

/// `relay-worker __sandbox-init <leader pid>` on macOS: the job's reaper. It records the job's
/// descendants and, when its stdin reaches EOF (the supervisor dropped the job or died), kills
/// the job's process group and every recorded descendant, then exits.
pub fn init_main(args: &[String]) -> u8 {
    let Some(leader) = args.first().and_then(|a| a.parse::<libc::pid_t>().ok()).filter(|p| *p > 1) else {
        eprintln!("usage: relay-worker __sandbox-init <leader pid>");
        return 2;
    };
    let tracker = Tracker::start(leader);
    let mut sink = [0u8; 64];
    let mut stdin = std::io::stdin();
    while matches!(stdin.read(&mut sink), Ok(n) if n > 0) {}
    // SAFETY: killpg on the job's group; a group with no members is a no-op.
    unsafe { libc::killpg(leader, libc::SIGKILL) };
    tracker.kill_all(leader);
    0
}
