//! Supervisor side of `spawn`: per-job runtime directory, optional cgroup,
//! and the raw `clone` into new namespaces.

use super::init::InitConfig;
use super::sys::{self, cvt};
use super::SandboxError;
use std::ffi::CString;
use std::fs;
use std::io::{self, Read, Write};
use std::os::fd::{AsRawFd, OwnedFd, RawFd};
use std::os::unix::fs::DirBuilderExt;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

static SEQ: AtomicU64 = AtomicU64::new(0);

fn unique(prefix: &str) -> String {
    let nanos = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.subsec_nanos()).unwrap_or(0);
    format!("{prefix}-{}-{}-{nanos:x}", std::process::id(), SEQ.fetch_add(1, Ordering::SeqCst))
}

/// `<tmp>/relay-sandbox-*/` holding `root/` (the new root's mount point) and
/// `proxy.sock`. Removed on drop.
pub(super) struct RuntimeDir {
    pub path: PathBuf,
}

impl RuntimeDir {
    pub fn create(owner: Option<(u32, u32)>) -> io::Result<RuntimeDir> {
        let mut base = std::env::temp_dir();
        if base.as_os_str().len() > 48 || !base.is_dir() {
            base = PathBuf::from("/tmp"); // keep the socket path well under sun_path's 108 bytes
        }
        let base = base.canonicalize()?;
        // SAFETY: geteuid has no preconditions.
        let mut owners = vec![unsafe { libc::geteuid() }];
        owners.extend(owner.map(|(u, _)| u)); // dirs of a previous root supervisor were chowned to the agent uid
        sweep_stale(&base, &owners);
        let path = base.join(unique("relay-sandbox"));
        fs::DirBuilder::new().mode(0o700).create(&path)?;
        let dir = RuntimeDir { path };
        fs::DirBuilder::new().mode(0o700).create(dir.root())?;
        if let Some((uid, gid)) = owner {
            std::os::unix::fs::chown(&dir.path, Some(uid), Some(gid))?;
            std::os::unix::fs::chown(dir.root(), Some(uid), Some(gid))?;
        }
        Ok(dir)
    }
    pub fn root(&self) -> PathBuf {
        self.path.join("root")
    }
    pub fn socket(&self) -> PathBuf {
        self.path.join("proxy.sock")
    }
}

/// Remove runtime dirs left by supervisors that died without dropping their jobs
/// (their sandboxes are already gone: init exits when its lifeline closes).
/// Only the socket and an empty `root/` are removed, so nothing else can be lost.
/// `/tmp` is shared and attacker-writable, so nothing here follows a path: each entry
/// is `fstatat`'d without following symlinks, must be a real directory owned by one of
/// `owners`, is opened with O_NOFOLLOW and re-checked by fstat, and its contents are
/// removed with `unlinkat` relative to that descriptor.
fn sweep_stale(base: &Path, owners: &[u32]) {
    let Ok(entries) = fs::read_dir(base) else { return };
    let Ok(base_fd) = open_dir_at(libc::AT_FDCWD, &sys::cpath(base).unwrap_or_default()) else { return };
    for e in entries.flatten() {
        let name = e.file_name().to_string_lossy().into_owned();
        let Some(pid) = name.strip_prefix("relay-sandbox-").and_then(|r| r.split('-').next()).and_then(|p| p.parse::<libc::pid_t>().ok()) else { continue };
        // SAFETY: kill with signal 0 only checks whether the pid exists.
        if pid == std::process::id() as libc::pid_t || unsafe { libc::kill(pid, 0) } == 0 || sys::errno() != libc::ESRCH {
            continue;
        }
        let Ok(cname) = CString::new(name) else { continue };
        let _ = sweep_one(base_fd.as_raw_fd(), &cname, owners);
    }
}

fn open_dir_at(dirfd: RawFd, name: &std::ffi::CStr) -> io::Result<OwnedFd> {
    // SAFETY: name is NUL-terminated; the returned fd (if any) is owned by us.
    let fd = cvt(unsafe { libc::openat(dirfd, name.as_ptr(), libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC) })?;
    // SAFETY: fd was just opened and is not shared.
    Ok(unsafe { std::os::fd::FromRawFd::from_raw_fd(fd) })
}

fn stat_at(dirfd: RawFd, name: &std::ffi::CStr, flags: libc::c_int) -> io::Result<libc::stat> {
    // SAFETY: st is fully written by a successful fstatat; name is NUL-terminated.
    unsafe {
        let mut st: libc::stat = std::mem::zeroed();
        cvt(libc::fstatat(dirfd, name.as_ptr(), &mut st, flags))?;
        Ok(st)
    }
}

fn sweep_one(base_fd: RawFd, name: &std::ffi::CStr, owners: &[u32]) -> io::Result<()> {
    let st = stat_at(base_fd, name, libc::AT_SYMLINK_NOFOLLOW)?;
    if st.st_mode & libc::S_IFMT != libc::S_IFDIR || !owners.contains(&st.st_uid) {
        return Ok(()); // a symlink, a file, or somebody else's directory: not ours to touch
    }
    let dir = open_dir_at(base_fd, name)?;
    let mut st2: libc::stat = unsafe { std::mem::zeroed() };
    // SAFETY: valid fd and out pointer.
    cvt(unsafe { libc::fstat(dir.as_raw_fd(), &mut st2) })?;
    if st2.st_dev != st.st_dev || st2.st_ino != st.st_ino || !owners.contains(&st2.st_uid) {
        return Ok(()); // swapped between the check and the open
    }
    let fd = dir.as_raw_fd();
    // SAFETY: unlinkat on names relative to a directory fd we hold; no path is followed.
    unsafe {
        libc::unlinkat(fd, c"proxy.sock".as_ptr(), 0);
        libc::unlinkat(fd, c"root".as_ptr(), libc::AT_REMOVEDIR);
        cvt(libc::unlinkat(base_fd, name.as_ptr(), libc::AT_REMOVEDIR))?;
    }
    Ok(())
}

impl Drop for RuntimeDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir(self.root());
        let _ = fs::remove_file(self.socket());
        let _ = fs::remove_dir(&self.path);
    }
}

/// A child cgroup with pids.max, created only when our own cgroup delegates `pids`.
pub(super) struct Cgroup {
    dir: PathBuf,
}

impl Cgroup {
    pub fn try_create(max_procs: u64) -> Option<Cgroup> {
        let text = fs::read_to_string("/proc/self/cgroup").ok()?;
        let rel = text.lines().find_map(|l| l.strip_prefix("0::"))?;
        let base = Path::new("/sys/fs/cgroup").join(rel.trim_start_matches('/'));
        let controllers = fs::read_to_string(base.join("cgroup.subtree_control")).ok()?;
        if !controllers.split_whitespace().any(|c| c == "pids") {
            return None;
        }
        let dir = base.join(unique("relay-sandbox"));
        fs::create_dir(&dir).ok()?;
        let cg = Cgroup { dir };
        fs::write(cg.dir.join("pids.max"), max_procs.to_string()).ok()?;
        Some(cg)
    }
    pub fn add(&self, pid: libc::pid_t) -> io::Result<()> {
        fs::write(self.dir.join("cgroup.procs"), pid.to_string())
    }
}

impl Drop for Cgroup {
    fn drop(&mut self) {
        for _ in 0..100 {
            if fs::remove_dir(&self.dir).is_ok() {
                return;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
    }
}

pub(super) struct Launched {
    pub pid: libc::pid_t,
    pub pidfd: Option<OwnedFd>,
    pub lifeline: OwnedFd,
    /// None when the program has the caller's own streams.
    pub stdout: Option<OwnedFd>,
    pub stderr: Option<OwnedFd>,
    pub cgroup_used: bool,
}

/// Child-side descriptors, all >= 64 and close-on-exec, dup2'ed to 0..=5 in the child.
struct ChildFds {
    order: [(RawFd, RawFd); 6],
    sync: RawFd,
    report: RawFd,
}

fn kill_and_reap(pid: libc::pid_t) {
    // SAFETY: pid is our own unreaped child, so it cannot have been recycled.
    unsafe {
        libc::kill(pid, libc::SIGKILL);
        let mut st = 0;
        libc::waitpid(pid, &mut st, 0);
    }
}

fn write_report(fd: RawFd, msg: &[u8], err: libc::c_int) {
    let mut buf = [0u8; 10];
    let digits = sys::fmt_u32(err as u32, &mut buf);
    // SAFETY: writes from valid buffers to a pipe; async-signal-safe.
    unsafe {
        libc::write(fd, msg.as_ptr() as *const libc::c_void, msg.len());
        libc::write(fd, b" (errno ".as_ptr() as *const libc::c_void, 8);
        libc::write(fd, digits.as_ptr() as *const libc::c_void, digits.len());
        libc::write(fd, b")\n".as_ptr() as *const libc::c_void, 2);
    }
}

/// Runs in the cloned child: async-signal-safe syscalls only, on memory prepared
/// before the clone. Never returns.
unsafe fn child(c: &ChildFds, exe: &CString, argv: &[*const libc::c_char; 3]) -> ! {
    let mut b = 0u8;
    loop {
        let n = libc::read(c.sync, &mut b as *mut u8 as *mut libc::c_void, 1);
        if n == 1 {
            break;
        }
        if n < 0 && sys::errno() == libc::EINTR {
            continue;
        }
        libc::_exit(121); // parent gave up before writing the maps
    }
    // Leave the supervisor's session: the sandbox must never share its controlling terminal.
    if libc::setsid() < 0 {
        write_report(c.report, b"setsid failed", sys::errno());
        libc::_exit(124);
    }
    // Drop host supplementary groups (works only when the supervisor is root),
    // then become uid/gid 0 of the new user namespace.
    libc::syscall(libc::SYS_setgroups, 0usize, std::ptr::null::<libc::gid_t>());
    if !sys::set_ids(0, 0) {
        write_report(c.report, b"setresuid(0) in the new user namespace failed", sys::errno());
        libc::_exit(122);
    }
    for (src, dst) in c.order {
        if libc::dup2(src, dst) < 0 {
            write_report(c.report, b"dup2 failed", sys::errno());
            libc::_exit(123);
        }
    }
    let envp: [*const libc::c_char; 1] = [std::ptr::null()];
    libc::execve(exe.as_ptr(), argv.as_ptr(), envp.as_ptr());
    write_report(4, b"exec of the sandbox init binary failed", sys::errno());
    libc::_exit(127)
}

/// Clone init into new namespaces, map ids, place it in `cgroup`, then send it the
/// config built by `make_config(cgroup_used)` and wait for its setup report.
pub(super) fn launch(init_exe: &Path, uid: u32, gid: u32, cgroup: Option<&Cgroup>, inherit: bool, make_config: impl FnOnce(bool) -> InitConfig) -> Result<Launched, SandboxError> {
    let exe = sys::cpath(init_exe)?;
    let arg1 = CString::new("__sandbox-init").unwrap();
    let argv: [*const libc::c_char; 3] = [exe.as_ptr(), arg1.as_ptr(), std::ptr::null()];

    let (sync_r, sync_w) = sys::pipe()?;
    let (spec_r, spec_w) = sys::pipe()?;
    let (report_r, report_w) = sys::pipe()?;
    let (life_r, life_w) = sys::pipe()?;
    let (out_r, out_w) = sys::pipe()?;
    let (err_r, err_w) = sys::pipe()?;
    let devnull: OwnedFd = fs::File::open("/dev/null")?.into();
    let hi = |fd: OwnedFd| sys::dup_above(&fd, 64);
    let own = |fd: RawFd| -> io::Result<OwnedFd> {
        // SAFETY: borrowed only for this call; our standard streams stay open.
        sys::dup_above(&unsafe { std::os::fd::BorrowedFd::borrow_raw(fd) }, 64)
    };
    let [input, output, errors] = if inherit { [own(0)?, own(1)?, own(2)?] } else { [hi(devnull)?, hi(out_w)?, hi(err_w)?] };
    let child_side = [input, output, errors, hi(spec_r)?, hi(report_w)?, hi(life_r)?, hi(sync_r)?];
    let raw = |i: usize| child_side[i].as_raw_fd();
    let fds = ChildFds {
        order: [(raw(0), 0), (raw(1), 1), (raw(2), 2), (raw(3), 3), (raw(4), 4), (raw(5), 5)],
        sync: raw(6),
        report: raw(4),
    };

    let flags = libc::CLONE_NEWUSER | libc::CLONE_NEWNS | libc::CLONE_NEWPID | libc::CLONE_NEWNET | libc::CLONE_NEWIPC | libc::CLONE_NEWUTS | libc::SIGCHLD;
    // SAFETY: a raw clone without CLONE_VM behaves like fork(2): the child gets a copy of
    // our address space and only runs `child`, which uses async-signal-safe syscalls on
    // buffers built above. Argument order differs between architectures, but all
    // pointer arguments are zero, which is valid everywhere.
    let pid = unsafe { libc::syscall(libc::SYS_clone, flags as libc::c_ulong, 0usize, 0usize, 0usize, 0usize) };
    if pid == 0 {
        // SAFETY: we are the freshly cloned child; see above.
        unsafe { child(&fds, &exe, &argv) }
    }
    if pid < 0 {
        let e = io::Error::last_os_error();
        return Err(match e.raw_os_error() {
            Some(libc::EPERM | libc::EINVAL | libc::ENOSPC | libc::EUSERS | libc::ENOSYS) => SandboxError::Unsupported(format!(
                "cannot create user/mount/pid/net namespaces: {e} (check kernel.unprivileged_userns_clone, \
                 kernel.apparmor_restrict_unprivileged_userns and user.max_user_namespaces)"
            )),
            _ => SandboxError::Io(e),
        });
    }
    let pid = pid as libc::pid_t;
    drop(child_side);
    let pidfd = sys::pidfd_open(pid);
    let result = (|| -> Result<bool, SandboxError> {
        // SAFETY: geteuid has no preconditions.
        let privileged = unsafe { libc::geteuid() } == 0;
        let maps = (|| -> io::Result<()> {
            if !privileged {
                fs::write(format!("/proc/{pid}/setgroups"), "deny")?;
            }
            fs::write(format!("/proc/{pid}/uid_map"), format!("0 {uid} 1"))?;
            fs::write(format!("/proc/{pid}/gid_map"), format!("0 {gid} 1"))
        })();
        maps.map_err(|e| SandboxError::Unsupported(format!("cannot write uid/gid maps for the sandbox user namespace: {e}")))?;
        let cgroup_used = cgroup.is_some_and(|c| c.add(pid).is_ok());
        fs::File::from(sync_w).write_all(b"g")?;
        let json = serde_json::to_vec(&make_config(cgroup_used)).map_err(|e| SandboxError::Setup(format!("encode init config: {e}")))?;
        handshake(spec_w, report_r, &json)?;
        Ok(cgroup_used)
    })();
    match result {
        Ok(cgroup_used) => Ok(Launched { pid, pidfd, lifeline: life_w, stdout: (!inherit).then_some(out_r), stderr: (!inherit).then_some(err_r), cgroup_used }),
        Err(e) => {
            kill_and_reap(pid);
            Err(e)
        }
    }
}

/// Send the config to init and wait (bounded) for its "ok".
fn handshake(spec_w: OwnedFd, report_r: OwnedFd, json: &[u8]) -> Result<(), SandboxError> {
    let mut w = fs::File::from(spec_w);
    let wrote = w.write_all(json);
    drop(w);
    let mut r = fs::File::from(report_r);
    let deadline = Instant::now() + Duration::from_secs(30);
    let mut msg = Vec::new();
    let mut buf = [0u8; 512];
    loop {
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return Err(SandboxError::Setup("timed out waiting for the sandbox init to finish setup".into()));
        }
        let mut p = libc::pollfd { fd: r.as_raw_fd(), events: libc::POLLIN, revents: 0 };
        // SAFETY: p is a valid pollfd.
        let n = unsafe { libc::poll(&mut p, 1, left.as_millis().min(i32::MAX as u128) as i32) };
        if n < 0 && sys::errno() == libc::EINTR {
            continue;
        }
        cvt(n)?;
        if n == 0 {
            continue;
        }
        match r.read(&mut buf) {
            Ok(0) => break,
            Ok(k) => msg.extend_from_slice(&buf[..k]),
            Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
            Err(e) => return Err(e.into()),
        }
        if msg.starts_with(b"ok\n") {
            return Ok(());
        }
    }
    let text = String::from_utf8_lossy(&msg).trim().to_string();
    if let Some(rest) = text.strip_prefix("unsupported: ") {
        return Err(SandboxError::Unsupported(rest.to_string()));
    }
    if text.is_empty() {
        return Err(SandboxError::Setup(match wrote {
            Err(e) => format!("sandbox init exited before reading its config: {e}"),
            Ok(()) => "sandbox init exited during setup without a report".into(),
        }));
    }
    Err(SandboxError::Setup(text))
}


#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    /// A pid that certainly does not exist: a child we have already reaped.
    fn dead_pid() -> u32 {
        let mut c = std::process::Command::new("true").spawn().unwrap();
        let pid = c.id();
        c.wait().unwrap();
        pid
    }
    fn tmp(tag: &str) -> PathBuf {
        let p = std::env::temp_dir().join(format!("sweep-{tag}-{}-{:x}", std::process::id(), std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().subsec_nanos()));
        fs::create_dir_all(&p).unwrap();
        p
    }
    fn euid() -> u32 {
        // SAFETY: geteuid has no preconditions.
        unsafe { libc::geteuid() }
    }

    #[test]
    fn sweep_removes_own_stale_dir_but_not_foreign_content() {
        let base = tmp("own");
        let d = base.join(format!("relay-sandbox-{}-0-1", dead_pid()));
        fs::create_dir_all(d.join("root")).unwrap();
        fs::write(d.join("proxy.sock"), b"").unwrap();
        let busy = base.join(format!("relay-sandbox-{}-1-1", dead_pid()));
        fs::create_dir_all(busy.join("root")).unwrap();
        fs::write(busy.join("precious"), b"x").unwrap();
        sweep_stale(&base, &[euid()]);
        assert!(!d.exists());
        assert!(busy.join("precious").exists(), "unexpected files are never removed");
        fs::remove_dir_all(&base).unwrap();
    }

    #[test]
    fn sweep_does_not_follow_a_symlinked_entry() {
        let base = tmp("link");
        let target = tmp("target");
        fs::create_dir_all(target.join("root")).unwrap();
        fs::write(target.join("proxy.sock"), b"keep").unwrap();
        let link = base.join(format!("relay-sandbox-{}-0-1", dead_pid()));
        symlink(&target, &link).unwrap();
        sweep_stale(&base, &[euid()]);
        assert!(target.join("root").is_dir() && target.join("proxy.sock").exists(), "the symlink target was touched");
        assert!(fs::symlink_metadata(&link).is_ok(), "the symlink itself is left alone");
        fs::remove_dir_all(&base).unwrap();
        fs::remove_dir_all(&target).unwrap();
    }

    #[test]
    fn sweep_skips_a_dir_owned_by_another_uid() {
        let base = tmp("uid");
        let d = base.join(format!("relay-sandbox-{}-0-1", dead_pid()));
        fs::create_dir_all(d.join("root")).unwrap();
        // Not our euid and not in the accepted list: skipped whatever uid we run as.
        sweep_stale(&base, &[euid().wrapping_add(1)]);
        assert!(d.join("root").is_dir());
        fs::remove_dir_all(&base).unwrap();
    }
}
