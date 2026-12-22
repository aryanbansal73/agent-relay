use std::{
    env, fs, io,
    os::unix::{
        fs::MetadataExt,
        process::{CommandExt, ExitStatusExt},
    },
    path::Path,
    process::{Child, Command},
    sync::atomic::{AtomicBool, Ordering},
    thread,
    time::{Duration, Instant},
};

const PROFILE: &str = include_str!("offline.sb");
const MAX_RSS: u64 = 4 << 30;
const USAGE: &str = "expected WORKSPACE TIMEOUT_SECONDS /absolute/executable [args...]";
static CANCELLED: AtomicBool = AtomicBool::new(false);

extern "C" fn cancel(_: libc::c_int) {
    CANCELLED.store(true, Ordering::Relaxed);
}

fn validate_workspace(root: &Path) -> io::Result<()> {
    let meta = root.metadata()?;
    let uid = unsafe { libc::geteuid() };
    if !meta.is_dir()
        || uid == 0
        || meta.uid() != uid
        || meta.mode() & 0o077 != 0
        || root.parent().is_none()
        || env::var_os("HOME").is_some_and(|home| root == Path::new(&home))
    {
        return Err(io::Error::other(
            "expected private job directory owned by unprivileged worker",
        ));
    }
    // Reject pre-existing links to host files, devices, sockets and FIFOs.
    let mut dirs = vec![root.to_owned()];
    while let Some(dir) = dirs.pop() {
        for entry in fs::read_dir(dir)? {
            let entry = entry?;
            let meta = entry.metadata()?;
            if meta.is_dir() {
                dirs.push(entry.path());
            } else if !meta.is_file() || meta.nlink() != 1 {
                return Err(io::Error::other(
                    "workspace requires independent regular files",
                ));
            }
        }
    }
    Ok(())
}

// Run once in this single-threaded process before Command creates its own fds.
fn seal_descriptors() -> io::Result<()> {
    for entry in fs::read_dir("/dev/fd")? {
        let fd = entry?
            .file_name()
            .to_string_lossy()
            .parse::<i32>()
            .map_err(io::Error::other)?;
        if fd > 2 {
            if unsafe { libc::fcntl(fd, libc::F_SETFD, libc::FD_CLOEXEC) } == -1 {
                return Err(io::Error::last_os_error());
            }
        } else {
            let mut stat = unsafe { std::mem::zeroed::<libc::stat>() };
            if unsafe { libc::fstat(fd, &mut stat) } == -1
                || stat.st_mode & libc::S_IFMT == libc::S_IFSOCK
            {
                return Err(io::Error::other("unsafe standard stream"));
            }
        }
    }
    Ok(())
}

// Called after fork. Only use async-signal-safe operations.
fn limits(seconds: u64) -> io::Result<()> {
    for (resource, cap) in [
        (libc::RLIMIT_CORE, 0),
        (libc::RLIMIT_CPU, seconds),
        (libc::RLIMIT_NOFILE, 128),
        (libc::RLIMIT_FSIZE, 64 << 20),
    ] {
        let limit = libc::rlimit {
            rlim_cur: cap,
            rlim_max: cap,
        };
        if unsafe { libc::setrlimit(resource, &limit) } != 0 {
            return Err(io::Error::last_os_error());
        }
    }
    Ok(())
}

fn resident_bytes(pid: u32) -> io::Result<u64> {
    let mut info = std::mem::MaybeUninit::<libc::proc_taskinfo>::uninit();
    let size = std::mem::size_of::<libc::proc_taskinfo>() as i32;
    let count = unsafe {
        libc::proc_pidinfo(
            pid as i32,
            libc::PROC_PIDTASKINFO,
            0,
            info.as_mut_ptr().cast(),
            size,
        )
    };
    if count != size {
        return Err(io::Error::other("cannot measure job memory"));
    }
    Ok(unsafe { info.assume_init() }.pti_resident_size)
}

fn monitor(child: &mut Child, deadline: Instant) -> io::Result<i32> {
    let mut missed_samples = 0;
    loop {
        if let Some(status) = child.try_wait()? {
            return Ok(status
                .code()
                .unwrap_or_else(|| 128 + status.signal().unwrap_or(0)));
        }
        if CANCELLED.load(Ordering::Relaxed) {
            return Ok(130);
        }
        if Instant::now() >= deadline {
            return Ok(124);
        }
        match resident_bytes(child.id()) {
            Ok(bytes) if bytes > MAX_RSS => return Ok(137),
            Ok(_) => missed_samples = 0,
            // Darwin may drop task info before waitpid reports the exit.
            // Keep polling the child briefly, then fail closed if still live.
            Err(_) if missed_samples < 5 => missed_samples += 1,
            Err(error) => return Err(error),
        }
        thread::sleep(Duration::from_millis(20));
    }
}

pub fn run() -> io::Result<i32> {
    let mut args = env::args_os().skip(1);
    let usage = || io::Error::other(USAGE);
    let root = fs::canonicalize(args.next().ok_or_else(usage)?)?;
    let seconds = args
        .next()
        .and_then(|s| s.to_str()?.parse::<u64>().ok())
        .filter(|s| (1..=3600).contains(s))
        .ok_or_else(usage)?;
    let exe = args
        .next()
        .filter(|p| Path::new(p).is_absolute())
        .ok_or_else(usage)?;
    let exe = fs::canonicalize(exe)?;
    validate_workspace(&root)?;
    if !exe.is_file() || exe.starts_with(&root) {
        return Err(io::Error::other("expected external executable"));
    }
    let runtime =
        if exe.starts_with("/opt/homebrew/Cellar/python@3.12") && exe.ends_with("bin/python3.12") {
            exe.parent()
                .unwrap()
                .parent()
                .unwrap()
                .join("Resources/Python.app/Contents/MacOS/Python")
                .canonicalize()?
        } else {
            exe.clone()
        };
    seal_descriptors()?;
    for sig in [libc::SIGINT, libc::SIGTERM, libc::SIGHUP] {
        if unsafe { libc::signal(sig, cancel as *const () as libc::sighandler_t) } == libc::SIG_ERR
        {
            return Err(io::Error::last_os_error());
        }
    }
    // sandbox-exec applies the profile before exec. Never run the target directly.
    let mut command = Command::new("/usr/bin/sandbox-exec");
    command
        .current_dir(&root)
        .env_clear()
        .env("HOME", &root)
        .env("TMPDIR", &root)
        .env("PATH", "/usr/bin:/bin")
        .env("LC_ALL", "C")
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .process_group(0);
    for (key, value) in [("WORKSPACE", &root), ("EXE", &exe), ("RUNTIME", &runtime)] {
        command
            .arg("-D")
            .arg(format!("{key}={}", value.to_str().ok_or_else(usage)?));
    }
    command.arg("-p").arg(PROFILE).arg(exe).args(args);
    unsafe {
        command.pre_exec(move || limits(seconds));
    }
    let deadline = Instant::now() + Duration::from_secs(seconds);
    let mut child = command.spawn()?;
    let outcome = monitor(&mut child, deadline);
    // Fork and spawn are denied, so the only process we must reap is our child.
    if child.try_wait()?.is_none() {
        child.kill()?;
        child.wait()?;
    }
    outcome
}
