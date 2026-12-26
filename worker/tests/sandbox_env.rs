//! The host environment never reaches the sandboxed program. Kept in its own
//! test binary because it calls `set_var`, which is unsound while other
//! threads read the environment.

use relay_worker::sandbox::{self, Egress, Limits, SandboxSpec};
use std::io::Read;
use std::path::PathBuf;
use std::time::Duration;

#[test]
fn only_spec_env_is_visible() {
    std::env::set_var("RELAY_SANDBOX_TEST_MARKER", "host-secret-value");
    let tmp = tempfile::tempdir().unwrap();
    let (work, job) = (tmp.path().join("work"), tmp.path().join("job"));
    std::fs::create_dir(&work).unwrap();
    std::fs::create_dir(&job).unwrap();
    // SAFETY: geteuid has no preconditions.
    let ids = if unsafe { libc::geteuid() } == 0 {
        for p in [tmp.path(), work.as_path(), job.as_path()] {
            std::os::unix::fs::chown(p, Some(65534), Some(65534)).unwrap();
        }
        Some(65534)
    } else {
        None
    };
    let env = vec![("PATH".to_string(), "/usr/bin:/bin".to_string()), ("ONLY_THIS".to_string(), "yes".to_string())];
    let spec = SandboxSpec {
        work_dir: work,
        job_dir: job,
        home_dir: None,
        ro_binds: ["/usr", "/lib", "/lib64", "/bin", "/etc/alternatives"].iter().map(|p| (PathBuf::from(p), PathBuf::from(p))).collect(),
        argv: env_argv(),
        env: env.clone(),
        cwd: None,
        egress: Egress::None,
        limits: Limits::default(),
        host_uid: ids,
        host_gid: ids,
        init_exe: Some(PathBuf::from(env!("CARGO_BIN_EXE_relay-worker"))),
        session: None,
        broker: None,
    };
    let mut run = sandbox::spawn(&spec).unwrap();
    let mut out = String::new();
    run.stdout().unwrap().read_to_string(&mut out).unwrap();
    assert_eq!(run.wait_timeout(Duration::from_secs(30)).unwrap(), Some(0));
    let seen = parse_env(&out);
    assert_eq!(seen, env.into_iter().collect());
    assert!(!out.contains("host-secret-value"));

    // With egress allowed, the proxy variables are added (and nothing else).
    let mut spec = spec;
    spec.egress = Egress::Allow(vec![]);
    let mut run = sandbox::spawn(&spec).unwrap();
    let mut out = String::new();
    run.stdout().unwrap().read_to_string(&mut out).unwrap();
    assert_eq!(run.wait_timeout(Duration::from_secs(30)).unwrap(), Some(0));
    let seen = parse_env(&out);
    for k in ["HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"] {
        if cfg!(target_os = "macos") {
            // The macOS proxy listens on a random loopback port on the host.
            assert!(seen[k].starts_with("http://127.0.0.1:"), "{k}={}", seen[k]);
        } else {
            assert_eq!(seen[k], "http://127.0.0.1:3128");
        }
    }
    assert_eq!(seen["NO_PROXY"], "");
    assert_eq!(seen["no_proxy"], "");
    assert!(!out.contains("host-secret-value"));
}

/// A program that prints its whole environment. On macOS /usr/bin/python3 is an Xcode shim that
/// adds SDK variables of its own, so /usr/bin/env is used there.
fn env_argv() -> Vec<String> {
    if cfg!(target_os = "macos") {
        vec!["/usr/bin/env".into()]
    } else {
        vec!["python3".into(), "-c".into(), "import json, os; print(json.dumps(dict(os.environ)))".into()]
    }
}

fn parse_env(out: &str) -> std::collections::BTreeMap<String, String> {
    let mut seen: std::collections::BTreeMap<String, String> = if cfg!(target_os = "macos") {
        out.lines().filter_map(|l| l.split_once('=')).map(|(k, v)| (k.to_string(), v.to_string())).collect()
    } else {
        serde_json::from_str(out.trim()).unwrap()
    };
    // Python may add LC_CTYPE when coercing the C locale; macOS sets the per-user text
    // encoding for every process. Neither comes from the worker's environment.
    seen.remove("LC_CTYPE");
    seen.remove("__CF_USER_TEXT_ENCODING");
    seen
}
