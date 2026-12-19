//! How the supervisor starts a job. At runtime this is always
//! [`SandboxLauncher`]; there is no fallback to host execution. The host
//! launcher exists only in unit tests (`#[cfg(test)]`), so the supervisor can
//! be tested before the sandbox exists, and it cannot be selected by config.

use crate::sandbox::{self, EnforcedLimits, Running, SandboxError, SandboxSpec};
use std::io::Read;
use std::time::Duration;

/// The operations the supervisor needs from a running job (mirrors `sandbox::Running`).
pub trait Job: Send {
    fn stdout(&mut self) -> Option<Box<dyn Read + Send>>;
    fn stderr(&mut self) -> Option<Box<dyn Read + Send>>;
    fn interrupt(&self);
    fn kill(&self);
    fn try_wait(&mut self) -> std::io::Result<Option<i32>>;
    fn wait_timeout(&mut self, timeout: Duration) -> std::io::Result<Option<i32>>;
    fn denied_destinations(&self) -> Vec<String>;
    fn enforced_limits(&self) -> EnforcedLimits;
    fn host_pid(&self) -> i32;
}

pub trait Launcher: Send + Sync {
    fn launch(&self, spec: &SandboxSpec) -> Result<Box<dyn Job>, SandboxError>;
}

impl Job for Running {
    fn stdout(&mut self) -> Option<Box<dyn Read + Send>> {
        Running::stdout(self)
    }
    fn stderr(&mut self) -> Option<Box<dyn Read + Send>> {
        Running::stderr(self)
    }
    fn interrupt(&self) {
        Running::interrupt(self)
    }
    fn kill(&self) {
        Running::kill(self)
    }
    fn try_wait(&mut self) -> std::io::Result<Option<i32>> {
        Running::try_wait(self)
    }
    fn wait_timeout(&mut self, timeout: Duration) -> std::io::Result<Option<i32>> {
        Running::wait_timeout(self, timeout)
    }
    fn denied_destinations(&self) -> Vec<String> {
        Running::denied_destinations(self)
    }
    fn enforced_limits(&self) -> EnforcedLimits {
        Running::enforced_limits(self)
    }
    fn host_pid(&self) -> i32 {
        Running::host_pid(self)
    }
}

/// Runs every job through `sandbox::spawn`.
pub struct SandboxLauncher;

impl Launcher for SandboxLauncher {
    fn launch(&self, spec: &SandboxSpec) -> Result<Box<dyn Job>, SandboxError> {
        Ok(Box::new(sandbox::spawn(spec)?))
    }
}

#[cfg(test)]
pub use host::HostLauncher;

#[cfg(test)]
mod host {
    //! TEST ONLY: runs the argv on the host with no isolation. Paths the
    //! sandbox would mount (/work, /job, /home/agent, read-only binds and
    //! /.relay/init) are rewritten to their host paths in argv and env.
    use super::*;
    use std::os::unix::process::{CommandExt, ExitStatusExt};
    use std::path::{Path, PathBuf};
    use std::process::{Child, Command, Stdio};
    use std::sync::{Arc, Mutex};

    #[derive(Default, Clone)]
    pub struct HostLauncher {
        /// Pretend the egress proxy refused these destinations.
        pub denied: Vec<String>,
        /// Every spec launched, for assertions.
        pub specs: Arc<Mutex<Vec<SandboxSpec>>>,
    }

    struct HostJob {
        child: Child,
        pgid: i32,
        denied: Vec<String>,
        status: Option<i32>,
    }

    fn map_path(value: &str, maps: &[(String, String)]) -> String {
        for (inside, host) in maps {
            if value == inside {
                return host.clone();
            }
            if let Some(rest) = value.strip_prefix(&format!("{inside}/")) {
                return format!("{host}/{rest}");
            }
        }
        value.to_string()
    }

    fn code(status: std::process::ExitStatus) -> i32 {
        status.code().unwrap_or_else(|| 128 + status.signal().unwrap_or(0))
    }

    impl Launcher for HostLauncher {
        fn launch(&self, spec: &SandboxSpec) -> Result<Box<dyn Job>, SandboxError> {
            self.specs.lock().unwrap().push(spec.clone());
            let s = |p: &Path| p.to_string_lossy().into_owned();
            let mut maps: Vec<(String, String)> = vec![
                ("/work".into(), s(&spec.work_dir)),
                ("/job".into(), s(&spec.job_dir)),
                ("/.relay/init".into(), s(&std::env::current_exe().unwrap_or_else(|_| PathBuf::from("/bin/false")))),
            ];
            if let Some(home) = &spec.home_dir {
                maps.push(("/home/agent".into(), s(home)));
            }
            for (host, inside) in &spec.ro_binds {
                if host != inside {
                    maps.push((s(inside), s(host)));
                }
            }
            let argv: Vec<String> = spec.argv.iter().map(|a| map_path(a, &maps)).collect();
            let mut cmd = Command::new(&argv[0]);
            cmd.args(&argv[1..]).env_clear().stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped());
            for (k, v) in &spec.env {
                cmd.env(k, map_path(v, &maps));
            }
            let cwd = spec.cwd.as_ref().map(|c| PathBuf::from(map_path(&s(c), &maps))).unwrap_or(spec.work_dir.clone());
            cmd.current_dir(cwd).process_group(0);
            let child = cmd.spawn()?;
            let pgid = child.id() as i32;
            Ok(Box::new(HostJob { child, pgid, denied: self.denied.clone(), status: None }))
        }
    }

    impl Job for HostJob {
        fn stdout(&mut self) -> Option<Box<dyn Read + Send>> {
            self.child.stdout.take().map(|s| Box::new(s) as Box<dyn Read + Send>)
        }
        fn stderr(&mut self) -> Option<Box<dyn Read + Send>> {
            self.child.stderr.take().map(|s| Box::new(s) as Box<dyn Read + Send>)
        }
        fn interrupt(&self) {
            unsafe { libc::kill(-self.pgid, libc::SIGINT) };
        }
        fn kill(&self) {
            unsafe { libc::kill(-self.pgid, libc::SIGKILL) };
        }
        fn try_wait(&mut self) -> std::io::Result<Option<i32>> {
            if self.status.is_none() {
                self.status = self.child.try_wait()?.map(code);
            }
            Ok(self.status)
        }
        fn wait_timeout(&mut self, timeout: Duration) -> std::io::Result<Option<i32>> {
            let end = std::time::Instant::now() + timeout;
            loop {
                if let Some(c) = self.try_wait()? {
                    return Ok(Some(c));
                }
                if std::time::Instant::now() >= end {
                    return Ok(None);
                }
                std::thread::sleep(Duration::from_millis(20));
            }
        }
        fn denied_destinations(&self) -> Vec<String> {
            self.denied.clone()
        }
        fn enforced_limits(&self) -> EnforcedLimits {
            EnforcedLimits { mechanisms: vec!["none (test host launcher)".into()] }
        }
        fn host_pid(&self) -> i32 {
            self.pgid
        }
    }

    impl Drop for HostJob {
        fn drop(&mut self) {
            // Like the sandbox: dropping the job kills everything it started.
            unsafe { libc::kill(-self.pgid, libc::SIGKILL) };
            if self.status.is_none() {
                let _ = self.child.wait();
            }
        }
    }
}
