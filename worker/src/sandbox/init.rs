//! PID 1 inside the sandbox (`relay-worker __sandbox-init`).
//!
//! Started by `spawn` with fixed descriptors: 0 = /dev/null, 1/2 = the job's
//! stdout/stderr pipes, 3 = the JSON `InitConfig` (read to EOF), 4 = setup
//! report ("ok\n" or an error line), 5 = lifeline (EOF means the supervisor
//! is gone). Init runs as uid 0 of the job's user namespace, builds the
//! filesystem, then runs the program in a nested user namespace as uid 1000
//! with no capabilities.

use super::proxy::splice;
use super::sys::{self, cvt, mount};
use super::{Egress, SandboxSpec};
use serde::{Deserialize, Serialize};
use std::ffi::CString;
use std::fs::{self, File};
use std::io::{self, Read, Write};
use std::net::TcpListener;
use std::os::fd::FromRawFd;
use std::os::unix::fs::DirBuilderExt;
use std::os::unix::net::UnixStream;
use std::os::unix::process::CommandExt;
use std::path::{Component, Path, PathBuf};

pub(super) const AGENT_ID: u32 = 1000;
pub(super) const PROXY_PORT: u16 = 3128;
const PROXY_SOCK: &str = "/.relay/proxy.sock";

#[derive(Serialize, Deserialize)]
pub(super) struct InitConfig {
    /// The spec, with host paths canonicalized and the final environment.
    pub spec: SandboxSpec,
    /// Empty host directory to mount the new root on.
    pub root: PathBuf,
    /// Host path of the egress proxy socket (Egress::Allow only).
    pub proxy_socket: Option<PathBuf>,
    /// (RLIMIT_* resource, value) applied to the program.
    pub rlimits: Vec<(u32, u64)>,
}

type R<T> = Result<T, String>;

fn ctx<T>(r: io::Result<T>, what: impl FnOnce() -> String) -> R<T> {
    r.map_err(|e| format!("{}: {e}", what()))
}

pub(super) fn main(_args: &[String]) -> u8 {
    // SAFETY: getpid has no preconditions.
    if unsafe { libc::getpid() } != 1 {
        eprintln!("__sandbox-init is started by the sandbox, not by people");
        return 2;
    }
    // Close anything the supervisor leaked past our fixed descriptors.
    // SAFETY: close_range only closes descriptors; fall back to a loop on old kernels.
    if unsafe { libc::syscall(libc::SYS_close_range, 6u32, u32::MAX, 0u32) } != 0 {
        for fd in 6..4096 {
            // SAFETY: closing a descriptor number we do not use is harmless.
            unsafe { libc::close(fd) };
        }
    }
    // SAFETY: fds 3 and 4 were set up by spawn and are owned by init alone.
    let (mut cfg_in, mut report) = unsafe { (File::from_raw_fd(3), File::from_raw_fd(4)) };
    let mut text = String::new();
    let cfg: InitConfig = match cfg_in.read_to_string(&mut text).map_err(|e| e.to_string()).and_then(|_| serde_json::from_str(&text).map_err(|e| e.to_string())) {
        Ok(c) => c,
        Err(e) => {
            let _ = writeln!(report, "bad init config: {e}");
            return 1;
        }
    };
    drop(cfg_in);
    sys::set_cloexec(5);
    let listener = match setup(&cfg) {
        Ok(l) => l,
        Err(e) => {
            let _ = writeln!(report, "{e}");
            return 1;
        }
    };
    let _ = report.write_all(b"ok\n");
    drop(report);
    supervise(&cfg, listener)
}

/// Build the root filesystem, pivot into it, bring up loopback and bind the forwarder.
fn setup(cfg: &InitConfig) -> R<Option<TcpListener>> {
    let spec = &cfg.spec;
    let root = &cfg.root;
    mount(None, Path::new("/"), None, libc::MS_REC | libc::MS_PRIVATE, None)
        .map_err(|e| format!("unsupported: cannot make mounts private in the new mount namespace: {e}"))?;
    mount(Some(Path::new("tmpfs")), root, Some("tmpfs"), libc::MS_NOSUID | libc::MS_NODEV, Some("mode=0755,size=8m,nr_inodes=1024"))
        .map_err(|e| format!("unsupported: cannot mount tmpfs in the new mount namespace: {e}"))?;
    for d in ["proc", "dev", "tmp", "work", "job", "home/agent", "etc", ".relay"] {
        mkdirs(&root.join(d))?;
    }
    let etc = [
        ("passwd", "root:x:0:0:root:/root:/usr/sbin/nologin\nagent:x:1000:1000:agent:/home/agent:/bin/sh\nnobody:x:65534:65534:nobody:/nonexistent:/usr/sbin/nologin\n"),
        ("group", "root:x:0:\nagent:x:1000:\nnogroup:x:65534:\n"),
        ("hosts", "127.0.0.1 localhost\n::1 localhost ip6-localhost\n"),
        ("hostname", "relay-sandbox\n"),
    ];
    for (name, body) in etc {
        ctx(fs::write(root.join("etc").join(name), body), || format!("write /etc/{name}"))?;
    }
    // /dev: tmpfs with a few host device nodes bound in.
    let dev = root.join("dev");
    ctx(mount(Some(Path::new("tmpfs")), &dev, Some("tmpfs"), libc::MS_NOSUID | libc::MS_NOEXEC, Some("mode=0755,size=64k,nr_inodes=64")), || "mount /dev tmpfs".into())?;
    for node in ["null", "zero", "full", "random", "urandom"] {
        let target = dev.join(node);
        ctx(File::create(&target), || format!("create /dev/{node}"))?;
        let src = Path::new("/dev").join(node);
        ctx(mount(Some(&src), &target, None, libc::MS_BIND, None), || format!("bind /dev/{node}"))?;
        let keep = sys::statvfs_flags(&target).unwrap_or(0);
        let mut f = libc::MS_BIND | libc::MS_REMOUNT | libc::MS_NOSUID | libc::MS_NOEXEC;
        if keep & libc::ST_NODEV != 0 { f |= libc::MS_NODEV; }
        if keep & libc::ST_RDONLY != 0 { f |= libc::MS_RDONLY; }
        let _ = mount(None, &target, None, f, None);
    }
    for (name, to) in [("fd", "/proc/self/fd"), ("stdin", "/proc/self/fd/0"), ("stdout", "/proc/self/fd/1"), ("stderr", "/proc/self/fd/2")] {
        ctx(std::os::unix::fs::symlink(to, dev.join(name)), || format!("symlink /dev/{name}"))?;
    }
    // The /dev tmpfs itself is frozen: nothing can add device nodes or links to it.
    ctx(mount(None, &dev, None, libc::MS_REMOUNT | libc::MS_RDONLY | libc::MS_NOSUID | libc::MS_NOEXEC, None), || "remount /dev read-only".into())?;
    mount(Some(Path::new("proc")), &root.join("proc"), Some("proc"), libc::MS_NOSUID | libc::MS_NODEV | libc::MS_NOEXEC, None)
        .map_err(|e| format!("unsupported: cannot mount /proc for the new PID namespace: {e}"))?;
    mask_proc(&root.join("proc"))?;
    ctx(mount(Some(Path::new("tmpfs")), &root.join("tmp"), Some("tmpfs"), libc::MS_NOSUID | libc::MS_NODEV, Some("mode=1777,size=512m,nr_inodes=65536")), || "mount /tmp".into())?;
    match &spec.home_dir {
        Some(h) => bind(h, &root.join("home/agent"), false)?,
        None => ctx(mount(Some(Path::new("tmpfs")), &root.join("home/agent"), Some("tmpfs"), libc::MS_NOSUID | libc::MS_NODEV, Some("mode=0755,size=512m,nr_inodes=65536")), || "mount /home/agent".into())?,
    }
    bind(&spec.work_dir, &root.join("work"), false)?;
    bind(&spec.job_dir, &root.join("job"), true)?;
    let writable = spec.session.iter().flat_map(|s| s.rw_binds.iter()).map(|b| (b, false));
    let mut binds: Vec<(&(PathBuf, PathBuf), bool)> = writable.chain(spec.ro_binds.iter().map(|b| (b, true))).collect();
    // Outer paths first, so that a read-only file inside a writable folder is mounted over it.
    binds.sort_by_key(|((_, inside), ro)| (inside.components().count(), *ro));
    for ((host, inside), ro) in binds {
        let Ok(meta) = fs::metadata(host) else { continue }; // missing host paths are skipped
        let target = inside_path(root, inside)?;
        if meta.is_dir() {
            mkdirs(&target)?;
        } else {
            if let Some(p) = target.parent() { mkdirs(p)?; }
            if !target.exists() {
                ctx(File::create(&target), || format!("create mount point {}", inside.display()))?;
            }
        }
        bind(host, &target, ro)?;
    }
    let init_target = root.join(".relay/init");
    ctx(File::create(&init_target), || "create /.relay/init".into())?;
    bind(Path::new("/proc/self/exe"), &init_target, true)?;
    if let Some(sock) = &cfg.proxy_socket {
        let target = root.join(PROXY_SOCK.trim_start_matches('/'));
        ctx(File::create(&target), || "create proxy socket mount point".into())?;
        ctx(mount(Some(sock), &target, None, libc::MS_BIND, None), || "bind proxy socket".into())?;
        // Connecting to a socket is unaffected by MS_RDONLY; the flags just keep the mount inert.
        let f = libc::MS_BIND | libc::MS_REMOUNT | libc::MS_RDONLY | libc::MS_NOSUID | libc::MS_NODEV | libc::MS_NOEXEC;
        ctx(mount(None, &target, None, f, None), || "remount proxy socket".into())?;
    }
    // Freeze the root itself; only /work, /home/agent and /tmp stay writable.
    ctx(mount(None, root, None, libc::MS_BIND | libc::MS_REMOUNT | libc::MS_RDONLY | libc::MS_NOSUID | libc::MS_NODEV, None), || "remount / read-only".into())?;
    pivot(root)?;
    let host = b"relay-sandbox";
    // SAFETY: host is a valid buffer of the given length.
    let _ = unsafe { libc::sethostname(host.as_ptr() as *const libc::c_char, host.len()) };
    loopback_up()?;
    match spec.egress {
        Egress::None => Ok(None),
        Egress::Allow(_) => ctx(TcpListener::bind(("127.0.0.1", PROXY_PORT)), || "listen on 127.0.0.1:3128".into()).map(Some),
    }
}

/// Make the kernel-tuning corners of /proc unwritable: `/proc/sys`, `/proc/sysrq-trigger`,
/// `/proc/irq` and `/proc/bus` become read-only bind mounts, and the kernel memory and
/// event files are covered with /dev/null. Paths the kernel does not provide are skipped.
fn mask_proc(proc: &Path) -> R<()> {
    for name in ["sys", "sysrq-trigger", "irq", "bus"] {
        let p = proc.join(name);
        if !p.exists() {
            continue;
        }
        ctx(mount(Some(&p), &p, None, libc::MS_BIND | libc::MS_REC, None), || format!("bind /proc/{name}"))?;
        for m in mounts_under(&p)? {
            let f = libc::MS_BIND | libc::MS_REMOUNT | libc::MS_RDONLY | libc::MS_NOSUID | libc::MS_NODEV | libc::MS_NOEXEC;
            ctx(mount(None, &m, None, f, None), || format!("remount /proc/{name} read-only"))?;
        }
    }
    for name in ["kcore", "keys", "timer_list", "sched_debug", "scsi"] {
        let p = proc.join(name);
        if !p.exists() {
            continue;
        }
        if p.is_dir() {
            ctx(mount(Some(Path::new("tmpfs")), &p, Some("tmpfs"), libc::MS_RDONLY | libc::MS_NOSUID | libc::MS_NODEV | libc::MS_NOEXEC, Some("size=4k")), || format!("mask /proc/{name}"))?;
        } else {
            ctx(mount(Some(Path::new("/dev/null")), &p, None, libc::MS_BIND, None), || format!("mask /proc/{name}"))?;
        }
    }
    Ok(())
}

fn mkdirs(p: &Path) -> R<()> {
    ctx(fs::DirBuilder::new().recursive(true).mode(0o755).create(p), || format!("mkdir {}", p.display()))
}

/// Map an absolute, normalized in-sandbox path under `root`.
fn inside_path(root: &Path, inside: &Path) -> R<PathBuf> {
    let mut out = root.to_path_buf();
    let mut comps = inside.components();
    if comps.next() != Some(Component::RootDir) {
        return Err(format!("ro_bind target {} must be absolute", inside.display()));
    }
    let mut n = 0;
    for c in comps {
        match c {
            Component::Normal(s) => { out.push(s); n += 1; }
            _ => return Err(format!("ro_bind target {} must be normalized", inside.display())),
        }
    }
    if n == 0 || inside.starts_with("/proc") || inside.starts_with("/.relay") {
        return Err(format!("ro_bind target {} is reserved", inside.display()));
    }
    Ok(out)
}

/// Bind `src` on `dst` (recursively), then remount it and every submount with
/// nosuid,nodev and, when `ro`, read-only. Locked flags (noexec) are kept.
fn bind(src: &Path, dst: &Path, ro: bool) -> R<()> {
    ctx(mount(Some(src), dst, None, libc::MS_BIND | libc::MS_REC, None), || format!("bind {} on {}", src.display(), dst.display()))?;
    for m in mounts_under(dst)? {
        let have = sys::statvfs_flags(&m).unwrap_or(0);
        let mut f = libc::MS_BIND | libc::MS_REMOUNT | libc::MS_NOSUID | libc::MS_NODEV;
        if ro || have & libc::ST_RDONLY != 0 { f |= libc::MS_RDONLY; }
        if have & libc::ST_NOEXEC != 0 { f |= libc::MS_NOEXEC; }
        ctx(mount(None, &m, None, f, None), || format!("remount {}{}", m.display(), if ro { " read-only" } else { "" }))?;
    }
    Ok(())
}

/// Mount points at or below `dst`, parents first, from /proc/self/mountinfo.
fn mounts_under(dst: &Path) -> R<Vec<PathBuf>> {
    let info = ctx(fs::read_to_string("/proc/self/mountinfo"), || "read mountinfo".into())?;
    let mut out = Vec::new();
    for line in info.lines() {
        let Some(field) = line.split(' ').nth(4) else { continue };
        let p = PathBuf::from(unescape(field));
        if p.starts_with(dst) && !out.contains(&p) {
            out.push(p);
        }
    }
    if out.is_empty() {
        out.push(dst.to_path_buf());
    }
    Ok(out)
}

/// mountinfo escapes space, tab, newline and backslash as \ooo.
fn unescape(s: &str) -> String {
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'\\' && i + 3 < b.len() && b[i + 1..i + 4].iter().all(|c| (b'0'..=b'7').contains(c)) {
            out.push((b[i + 1] - b'0') * 64 + (b[i + 2] - b'0') * 8 + (b[i + 3] - b'0'));
            i += 4;
        } else {
            out.push(b[i]);
            i += 1;
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn pivot(root: &Path) -> R<()> {
    ctx(std::env::set_current_dir(root), || "chdir new root".into())?;
    let dot = CString::new(".").unwrap();
    // SAFETY: pivot_root(".", ".") stacks the old root on the new one; both args are valid C strings.
    ctx(sys::cvt_long(unsafe { libc::syscall(libc::SYS_pivot_root, dot.as_ptr(), dot.as_ptr()) }), || "pivot_root".into())?;
    // SAFETY: detach the old root, which now sits on top of "."; dot is a valid C string.
    ctx(cvt(unsafe { libc::umount2(dot.as_ptr(), libc::MNT_DETACH) }), || "detach old root".into())?;
    ctx(std::env::set_current_dir("/"), || "chdir /".into())
}

#[repr(C)]
struct IfReq {
    name: [libc::c_char; libc::IFNAMSIZ],
    flags: libc::c_short,
    _pad: [u8; 22],
}

fn loopback_up() -> R<()> {
    // SAFETY: a plain datagram socket used only for interface ioctls, closed below.
    let fd = ctx(cvt(unsafe { libc::socket(libc::AF_INET, libc::SOCK_DGRAM | libc::SOCK_CLOEXEC, 0) }), || "socket for loopback".into())?;
    // SAFETY: IfReq is plain old data; zero is a valid initial value.
    let mut req: IfReq = unsafe { std::mem::zeroed() };
    for (i, c) in b"lo".iter().enumerate() {
        req.name[i] = *c as libc::c_char;
    }
    // SAFETY: SIOCGIFFLAGS/SIOCSIFFLAGS read and write an ifreq-sized buffer, which IfReq is (40 bytes).
    let r = unsafe {
        if libc::ioctl(fd, libc::SIOCGIFFLAGS as _, &mut req) == 0 {
            req.flags |= (libc::IFF_UP | libc::IFF_RUNNING) as libc::c_short;
            libc::ioctl(fd, libc::SIOCSIFFLAGS as _, &req)
        } else {
            -1
        }
    };
    let err = io::Error::last_os_error();
    // SAFETY: fd is the socket opened above.
    unsafe { libc::close(fd) };
    if r != 0 {
        return Err(format!("bring up loopback: {err}"));
    }
    Ok(())
}

fn resolve(argv0: &str, env: &[(String, String)]) -> Option<PathBuf> {
    if argv0.contains('/') {
        return Some(PathBuf::from(argv0));
    }
    let path = env.iter().find(|(k, _)| k == "PATH").map_or("/usr/local/bin:/usr/bin:/bin", |(_, v)| v.as_str());
    use std::os::unix::fs::PermissionsExt;
    path.split(':').filter(|d| !d.is_empty()).map(|d| Path::new(d).join(argv0)).find(|p| {
        fs::metadata(p).map(|m| m.is_file() && m.permissions().mode() & 0o111 != 0).unwrap_or(false)
    })
}

/// Everything the program's pre-exec hook needs, allocated before fork.
struct Drop1000 {
    setgroups: CString,
    uid_map: CString,
    gid_map: CString,
    map: Vec<u8>,
    rlimits: Vec<(u32, u64)>,
    seccomp: Option<Vec<libc::sock_filter>>,
}

/// Runs in the forked child just before exec. Async-signal-safe only.
fn become_agent(d: &Drop1000) -> io::Result<()> {
    let fail = || Err(io::Error::last_os_error());
    // SAFETY: plain syscalls on prepared, valid buffers; the child is single-threaded.
    unsafe {
        let mut set: libc::sigset_t = std::mem::zeroed();
        libc::sigemptyset(&mut set);
        libc::sigprocmask(libc::SIG_SETMASK, &set, std::ptr::null_mut());
        // A session of its own: no controlling terminal, so TIOCSTI and friends have no
        // terminal to inject into even if a descriptor to one leaked in.
        if libc::setsid() < 0 {
            return fail();
        }
        // A fresh, empty session keyring instead of the supervisor's.
        libc::syscall(libc::SYS_keyctl, 1usize, 0usize); // KEYCTL_JOIN_SESSION_KEYRING; best effort, keyctl is denied below
        for sig in 1..32 {
            if sig != libc::SIGKILL && sig != libc::SIGSTOP {
                libc::signal(sig, libc::SIG_DFL); // drop dispositions inherited from the supervisor
            }
        }
        // Nested user namespace: init's uid 0 becomes the program's uid 1000.
        if libc::unshare(libc::CLONE_NEWUSER) != 0 {
            return fail();
        }
    }
    if !sys::write_file_raw(&d.setgroups, b"deny") || !sys::write_file_raw(&d.uid_map, &d.map) || !sys::write_file_raw(&d.gid_map, &d.map) {
        return fail();
    }
    if !sys::set_ids(AGENT_ID, AGENT_ID) || !sys::drop_all_capabilities() {
        return fail();
    }
    // SAFETY: prctl/setrlimit with valid arguments.
    unsafe {
        if libc::prctl(libc::PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0 {
            return fail();
        }
        for &(res, v) in &d.rlimits {
            let rl = libc::rlimit { rlim_cur: v as libc::rlim_t, rlim_max: v as libc::rlim_t };
            if libc::setrlimit(res as _, &rl) != 0 {
                return fail();
            }
        }
    }
    match &d.seccomp {
        Some(f) if sys::install_seccomp(f) => Ok(()),
        Some(_) => fail(),
        None => Err(io::Error::from_raw_os_error(libc::ENOSYS)), // fail closed on architectures without a filter
    }
}

extern "C" fn noop(_: libc::c_int) {}

/// Run the program, forward signals, reap, and return its status.
fn supervise(cfg: &InitConfig, listener: Option<TcpListener>) -> u8 {
    let spec = &cfg.spec;
    // SAFETY: signal-mask and signalfd setup on stack-allocated sigset_t values. The
    // no-op handlers make sure PID-1 signal protection never drops SIGINT/SIGTERM.
    let sfd = unsafe {
        let mut set: libc::sigset_t = std::mem::zeroed();
        libc::sigemptyset(&mut set);
        for s in [libc::SIGINT, libc::SIGTERM, libc::SIGCHLD, libc::SIGHUP] {
            libc::sigaddset(&mut set, s);
            libc::signal(s, noop as extern "C" fn(libc::c_int) as libc::sighandler_t);
        }
        libc::sigprocmask(libc::SIG_BLOCK, &set, std::ptr::null_mut());
        libc::signalfd(-1, &set, libc::SFD_CLOEXEC)
    };
    if sfd < 0 {
        eprintln!("relay-sandbox: signalfd: {}", io::Error::last_os_error());
        return 125;
    }
    let argv0 = spec.argv.first().map(String::as_str).unwrap_or("");
    let Some(prog) = resolve(argv0, &spec.env) else {
        eprintln!("relay-sandbox: {argv0}: command not found");
        return 127;
    };
    let d = Drop1000 {
        setgroups: CString::new("/proc/self/setgroups").unwrap(),
        uid_map: CString::new("/proc/self/uid_map").unwrap(),
        gid_map: CString::new("/proc/self/gid_map").unwrap(),
        map: format!("{AGENT_ID} 0 1").into_bytes(),
        rlimits: cfg.rlimits.clone(),
        seccomp: sys::agent_seccomp_filter(),
    };
    let mut cmd = std::process::Command::new(&prog);
    cmd.arg0(argv0).args(&spec.argv[1..]).env_clear().envs(spec.env.iter().map(|(k, v)| (k, v)));
    cmd.current_dir(spec.cwd.clone().unwrap_or_else(|| PathBuf::from("/work")));
    // SAFETY: become_agent only makes async-signal-safe syscalls on memory allocated above.
    unsafe { cmd.pre_exec(move || become_agent(&d)) };
    let child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => {
            eprintln!("relay-sandbox: cannot run {argv0}: {e}");
            return if e.kind() == io::ErrorKind::NotFound { 127 } else { 126 };
        }
    };
    let pid = child.id() as libc::pid_t;
    if let Some(l) = listener {
        let live = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
        std::thread::spawn(move || {
            for conn in l.incoming().flatten() {
                use std::sync::atomic::Ordering::SeqCst;
                // At most as many forwarded connections as the proxy will serve; the rest are closed.
                if live.fetch_add(1, SeqCst) >= super::proxy::MAX_CONNS {
                    live.fetch_sub(1, SeqCst);
                    continue;
                }
                let live = live.clone();
                std::thread::spawn(move || {
                    if let Ok(up) = UnixStream::connect(PROXY_SOCK) {
                        splice(conn, up, &[]);
                    }
                    live.fetch_sub(1, SeqCst);
                });
            }
        });
    }
    loop {
        let mut fds = [libc::pollfd { fd: sfd, events: libc::POLLIN, revents: 0 }, libc::pollfd { fd: 5, events: libc::POLLIN, revents: 0 }];
        // SAFETY: fds is a valid array of two pollfd structs.
        if unsafe { libc::poll(fds.as_mut_ptr(), 2, -1) } < 0 {
            continue; // EINTR
        }
        if fds[1].revents != 0 {
            return 137; // supervisor gone: exiting tears down the whole PID namespace
        }
        if fds[0].revents & libc::POLLIN == 0 {
            continue;
        }
        // SAFETY: signalfd_siginfo is plain data; read fills at most its size.
        let mut info: libc::signalfd_siginfo = unsafe { std::mem::zeroed() };
        let n = unsafe { libc::read(sfd, &mut info as *mut _ as *mut libc::c_void, std::mem::size_of::<libc::signalfd_siginfo>()) };
        if n <= 0 {
            continue;
        }
        let sig = info.ssi_signo as libc::c_int;
        if sig != libc::SIGCHLD {
            // SAFETY: signal the program's process group (pgid == pid); ESRCH is fine.
            unsafe { libc::kill(-pid, sig) };
            continue;
        }
        loop {
            let mut status = 0;
            // SAFETY: reap any child without blocking.
            let r = unsafe { libc::waitpid(-1, &mut status, libc::WNOHANG) };
            if r <= 0 {
                break;
            }
            if r == pid {
                return if libc::WIFEXITED(status) { libc::WEXITSTATUS(status) as u8 } else { (128 + libc::WTERMSIG(status)) as u8 };
            }
        }
    }
}
