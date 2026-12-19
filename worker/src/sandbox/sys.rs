//! Thin wrappers around the Linux syscalls the sandbox needs.
//!
//! Credential changes use raw `syscall(2)` on purpose: glibc's `setresuid` and
//! friends broadcast the change to every thread it believes exists, which is
//! unsafe in a child created by a raw `clone` from a multi-threaded parent.

use std::ffi::CString;
use std::io;
use std::os::fd::{FromRawFd, OwnedFd, RawFd};
use std::os::unix::ffi::OsStrExt;
use std::path::Path;

pub(crate) fn cvt(r: libc::c_int) -> io::Result<libc::c_int> {
    if r == -1 { Err(io::Error::last_os_error()) } else { Ok(r) }
}

pub(crate) fn cvt_long(r: libc::c_long) -> io::Result<libc::c_long> {
    if r == -1 { Err(io::Error::last_os_error()) } else { Ok(r) }
}

pub(crate) fn errno() -> libc::c_int {
    // SAFETY: __errno_location always returns a valid pointer to this thread's errno.
    unsafe { *libc::__errno_location() }
}

pub(crate) fn cpath(p: &Path) -> io::Result<CString> {
    CString::new(p.as_os_str().as_bytes()).map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "path contains NUL"))
}

/// `pipe2(O_CLOEXEC)` as (read end, write end).
pub(crate) fn pipe() -> io::Result<(OwnedFd, OwnedFd)> {
    let mut fds = [0 as RawFd; 2];
    // SAFETY: fds is a valid two-element array for pipe2 to fill.
    cvt(unsafe { libc::pipe2(fds.as_mut_ptr(), libc::O_CLOEXEC) })?;
    // SAFETY: pipe2 succeeded, so both descriptors are fresh and owned by us.
    Ok(unsafe { (OwnedFd::from_raw_fd(fds[0]), OwnedFd::from_raw_fd(fds[1])) })
}

/// Duplicate `fd` to a close-on-exec descriptor numbered at least `min`.
pub(crate) fn dup_above(fd: &OwnedFd, min: RawFd) -> io::Result<OwnedFd> {
    use std::os::fd::AsRawFd;
    // SAFETY: F_DUPFD_CLOEXEC on a valid descriptor returns a new descriptor we own.
    let n = cvt(unsafe { libc::fcntl(fd.as_raw_fd(), libc::F_DUPFD_CLOEXEC, min) })?;
    // SAFETY: n is a fresh descriptor returned by fcntl.
    Ok(unsafe { OwnedFd::from_raw_fd(n) })
}

pub(crate) fn set_cloexec(fd: RawFd) {
    // SAFETY: fcntl on an arbitrary descriptor number is harmless; errors are ignored.
    unsafe { libc::fcntl(fd, libc::F_SETFD, libc::FD_CLOEXEC) };
}

pub(crate) fn mount(src: Option<&Path>, target: &Path, fstype: Option<&str>, flags: libc::c_ulong, data: Option<&str>) -> io::Result<()> {
    let src = src.map(cpath).transpose()?;
    let target = cpath(target)?;
    let fstype = fstype.map(|s| CString::new(s).expect("static fs type"));
    let data = data.map(|s| CString::new(s).expect("static mount data"));
    let ptr = |c: &Option<CString>| c.as_ref().map_or(std::ptr::null(), |c| c.as_ptr());
    // SAFETY: every pointer is either null or a NUL-terminated string that outlives the call.
    cvt(unsafe { libc::mount(ptr(&src), target.as_ptr(), ptr(&fstype), flags, ptr(&data) as *const libc::c_void) }).map(drop)
}

/// Mount flags of the mount containing `p`, as `statvfs` reports them (ST_*).
pub(crate) fn statvfs_flags(p: &Path) -> io::Result<libc::c_ulong> {
    let c = cpath(p)?;
    // SAFETY: zeroed statvfs is a valid out-buffer; c is NUL-terminated.
    let mut st: libc::statvfs = unsafe { std::mem::zeroed() };
    cvt(unsafe { libc::statvfs(c.as_ptr(), &mut st) })?;
    Ok(st.f_flag as libc::c_ulong)
}

pub(crate) fn pidfd_open(pid: libc::pid_t) -> Option<OwnedFd> {
    // SAFETY: pidfd_open takes a pid and flags and returns a new descriptor or -1.
    let fd = unsafe { libc::syscall(libc::SYS_pidfd_open, pid, 0) };
    // SAFETY: a non-negative return is a fresh descriptor we own.
    (fd >= 0).then(|| unsafe { OwnedFd::from_raw_fd(fd as RawFd) })
}

pub(crate) fn pidfd_signal(pidfd: RawFd, sig: libc::c_int) -> io::Result<()> {
    // SAFETY: pidfd_send_signal with a null siginfo and no flags.
    cvt_long(unsafe { libc::syscall(libc::SYS_pidfd_send_signal, pidfd, sig, std::ptr::null::<libc::siginfo_t>(), 0) }).map(drop)
}

#[repr(C)]
struct CapHeader {
    version: u32,
    pid: libc::c_int,
}

#[repr(C)]
#[derive(Clone, Copy)]
struct CapData {
    effective: u32,
    permitted: u32,
    inheritable: u32,
}

/// Drop every capability: bounding set, ambient set, then effective/permitted/inheritable.
/// Async-signal-safe (raw syscalls only); returns false on failure.
pub(crate) fn drop_all_capabilities() -> bool {
    // SAFETY: prctl/capset with valid arguments; the cap structs live on the stack for the call.
    unsafe {
        libc::prctl(libc::PR_CAP_AMBIENT, libc::PR_CAP_AMBIENT_CLEAR_ALL, 0, 0, 0);
        for cap in 0..64 {
            if libc::prctl(libc::PR_CAPBSET_DROP, cap, 0, 0, 0) != 0 && errno() == libc::EINVAL {
                break; // past the last capability this kernel knows
            }
        }
        let header = CapHeader { version: 0x2008_0522, pid: 0 }; // _LINUX_CAPABILITY_VERSION_3
        let data = [CapData { effective: 0, permitted: 0, inheritable: 0 }; 2];
        libc::syscall(libc::SYS_capset, &header as *const CapHeader, data.as_ptr()) == 0
    }
}

/// Raw setresgid + setresuid to one id each (see the module comment for why raw).
pub(crate) fn set_ids(uid: libc::uid_t, gid: libc::gid_t) -> bool {
    // SAFETY: plain credential syscalls with integer arguments.
    unsafe {
        libc::syscall(libc::SYS_setresgid, gid, gid, gid) == 0 && libc::syscall(libc::SYS_setresuid, uid, uid, uid) == 0
    }
}

/// open + write + close, async-signal-safe. `path` and `data` must be NUL-free / NUL-terminated as noted.
pub(crate) fn write_file_raw(path: &std::ffi::CStr, data: &[u8]) -> bool {
    // SAFETY: path is NUL-terminated, data is a valid slice; the fd is closed before returning.
    unsafe {
        let fd = libc::open(path.as_ptr(), libc::O_WRONLY | libc::O_CLOEXEC);
        if fd < 0 {
            return false;
        }
        let n = libc::write(fd, data.as_ptr() as *const libc::c_void, data.len());
        libc::close(fd);
        n == data.len() as isize
    }
}

/// Format a small non-negative integer into `buf` without allocating; returns the digits.
pub(crate) fn fmt_u32(mut n: u32, buf: &mut [u8; 10]) -> &[u8] {
    let mut i = buf.len();
    loop {
        i -= 1;
        buf[i] = b'0' + (n % 10) as u8;
        n /= 10;
        if n == 0 {
            break;
        }
    }
    &buf[i..]
}

// ------------------------------------------------------------------ seccomp --

const BPF_LD_W_ABS: u16 = 0x20; // BPF_LD | BPF_W | BPF_ABS
const BPF_JEQ_K: u16 = 0x15; // BPF_JMP | BPF_JEQ | BPF_K
const BPF_JSET_K: u16 = 0x45; // BPF_JMP | BPF_JSET | BPF_K
const BPF_RET_K: u16 = 0x06;
const RET_ALLOW: u32 = 0x7fff_0000;
const RET_KILL_PROCESS: u32 = 0x8000_0000;
const RET_ERRNO: u32 = 0x0005_0000;
const OFF_NR: u32 = 0;
const OFF_ARCH: u32 = 4;
const fn off_arg(i: u32) -> u32 {
    16 + 8 * i // low 32 bits of argument i (little-endian)
}

#[cfg(target_arch = "x86_64")]
const AUDIT_ARCH: Option<u32> = Some(0xC000_003E);
#[cfg(target_arch = "aarch64")]
const AUDIT_ARCH: Option<u32> = Some(0xC000_00B7);
#[cfg(not(any(target_arch = "x86_64", target_arch = "aarch64")))]
const AUDIT_ARCH: Option<u32> = None;

pub(crate) const TIOCSTI: u32 = 0x5412;
pub(crate) const TIOCLINUX: u32 = 0x541C;
pub(crate) const TIOCSETD: u32 = 0x5423;
/// Every CLONE_NEW* flag that fits clone's 32-bit flags word.
const CLONE_NEW_ANY: u32 = 0x0000_0080 | 0x0002_0000 | 0x0200_0000 | 0x0400_0000 | 0x0800_0000 | 0x1000_0000 | 0x2000_0000 | 0x4000_0000;

fn stmt(code: u16, k: u32) -> libc::sock_filter {
    libc::sock_filter { code, jt: 0, jf: 0, k }
}

fn jump(code: u16, k: u32, jt: u8, jf: u8) -> libc::sock_filter {
    libc::sock_filter { code, jt, jf, k }
}

/// The agent's seccomp filter, built before fork (None on architectures without one).
///
/// It makes the terminal-injection, keyring and nested-namespace escape routes fail with
/// EPERM (`clone3` with ENOSYS so libc falls back to `clone`, whose flags it can inspect):
/// `ioctl(TIOCSTI | TIOCLINUX | TIOCSETD)`, `keyctl`, `add_key`, `request_key`, `setns`,
/// `unshare`, and `clone` with any CLONE_NEW* flag. Foreign-ABI calls kill the process.
pub(crate) fn agent_seccomp_filter() -> Option<Vec<libc::sock_filter>> {
    let arch = AUDIT_ARCH?;
    let eperm = RET_ERRNO | libc::EPERM as u32;
    let mut f = vec![stmt(BPF_LD_W_ABS, OFF_ARCH), jump(BPF_JEQ_K, arch, 1, 0), stmt(BPF_RET_K, RET_KILL_PROCESS)];
    #[cfg(target_arch = "x86_64")]
    f.extend([stmt(BPF_LD_W_ABS, OFF_NR), jump(BPF_JSET_K, 0x4000_0000, 0, 1), stmt(BPF_RET_K, RET_KILL_PROCESS)]); // x32 ABI
    let simple = |f: &mut Vec<libc::sock_filter>, nr: libc::c_long, ret: u32| {
        f.extend([stmt(BPF_LD_W_ABS, OFF_NR), jump(BPF_JEQ_K, nr as u32, 0, 1), stmt(BPF_RET_K, ret)]);
    };
    for nr in [libc::SYS_keyctl, libc::SYS_add_key, libc::SYS_request_key, libc::SYS_setns, libc::SYS_unshare] {
        simple(&mut f, nr, eperm);
    }
    simple(&mut f, libc::SYS_clone3, RET_ERRNO | libc::ENOSYS as u32);
    f.extend([
        stmt(BPF_LD_W_ABS, OFF_NR),
        jump(BPF_JEQ_K, libc::SYS_clone as u32, 0, 3),
        stmt(BPF_LD_W_ABS, off_arg(0)),
        jump(BPF_JSET_K, CLONE_NEW_ANY, 0, 1),
        stmt(BPF_RET_K, eperm),
    ]);
    f.extend([
        stmt(BPF_LD_W_ABS, OFF_NR),
        jump(BPF_JEQ_K, libc::SYS_ioctl as u32, 0, 5),
        stmt(BPF_LD_W_ABS, off_arg(1)),
        jump(BPF_JEQ_K, TIOCSTI, 2, 0),
        jump(BPF_JEQ_K, TIOCLINUX, 1, 0),
        jump(BPF_JEQ_K, TIOCSETD, 0, 1),
        stmt(BPF_RET_K, eperm),
    ]);
    f.push(stmt(BPF_RET_K, RET_ALLOW));
    Some(f)
}

/// Install `filter` for this thread and its future children (needs no_new_privs).
/// Async-signal-safe: one prctl.
pub(crate) fn install_seccomp(filter: &[libc::sock_filter]) -> bool {
    let prog = libc::sock_fprog { len: filter.len() as u16, filter: filter.as_ptr() as *mut libc::sock_filter };
    // SAFETY: prog points at a valid filter that outlives the call; PR_SET_SECCOMP copies it.
    unsafe { libc::prctl(libc::PR_SET_SECCOMP, libc::SECCOMP_MODE_FILTER as libc::c_ulong, &prog as *const libc::sock_fprog as libc::c_ulong, 0, 0) == 0 }
}
