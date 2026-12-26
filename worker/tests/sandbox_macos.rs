//! macOS Seatbelt backend: what a sandboxed agent can and cannot reach.
//! Uses temporary fixtures for "secrets", never the real home folder.
#![cfg(target_os = "macos")]

use relay_worker::sandbox::{self, Destination, Egress, Limits, SandboxSpec};
use std::io::{Read, Write};
use std::net::TcpListener;
use std::path::PathBuf;
use std::time::Duration;

struct Fixture {
    _tmp: tempfile::TempDir,
    root: PathBuf,
    work: PathBuf,
    job: PathBuf,
    home: PathBuf,
}

fn fixture() -> Fixture {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path().canonicalize().unwrap();
    let (work, job, home) = (root.join("work"), root.join("job"), root.join("home"));
    for d in [&work, &job, &home, &root.join("outside/.ssh")] {
        std::fs::create_dir_all(d).unwrap();
    }
    std::fs::write(root.join("outside/.ssh/id_ed25519"), "PRIVATE KEY FIXTURE").unwrap();
    std::fs::write(work.join("input.txt"), "work file").unwrap();
    Fixture { _tmp: tmp, root, work, job, home }
}

fn spec(f: &Fixture, argv: &[&str], egress: Egress) -> SandboxSpec {
    SandboxSpec {
        work_dir: f.work.clone(),
        job_dir: f.job.clone(),
        home_dir: Some(f.home.clone()),
        ro_binds: vec![],
        argv: argv.iter().map(|s| s.to_string()).collect(),
        env: vec![("PATH".into(), "/usr/bin:/bin".into()), ("HOME".into(), "/home/agent".into())],
        cwd: None,
        egress,
        limits: Limits::default(),
        host_uid: None,
        host_gid: None,
        init_exe: Some(PathBuf::from(env!("CARGO_BIN_EXE_relay-worker"))),
        session: None,
        broker: None,
    }
}

/// (exit code, stdout, stderr)
fn run(s: &SandboxSpec) -> (i32, String, String, Vec<String>) {
    let mut job = sandbox::spawn(s).unwrap();
    let (mut out, mut err) = (job.stdout().unwrap(), job.stderr().unwrap());
    let t = std::thread::spawn(move || {
        let mut e = String::new();
        let _ = err.read_to_string(&mut e);
        e
    });
    let mut o = String::new();
    out.read_to_string(&mut o).unwrap();
    let code = job.wait_timeout(Duration::from_secs(30)).unwrap().expect("finished");
    (code, o, t.join().unwrap(), job.denied_destinations())
}

fn sh(f: &Fixture, script: &str) -> (i32, String, String) {
    let (c, o, e, _) = run(&spec(f, &["/bin/sh", "-c", script], Egress::None));
    (c, o, e)
}

#[test]
fn probe_works() {
    sandbox::probe_with(std::path::Path::new(env!("CARGO_BIN_EXE_relay-worker"))).unwrap();
}

#[test]
fn reads_only_the_job_and_system_files() {
    let f = fixture();
    let secret = f.root.join("outside/.ssh/id_ed25519");
    let (code, out, _) = sh(&f, "cat /work/input.txt");
    assert_eq!((code, out.as_str()), (0, "work file"));
    let (code, out, err) = sh(&f, &format!("cat {}", secret.display()));
    assert_ne!(code, 0, "read a file outside the job: {out}");
    assert!(err.contains("Operation not permitted"), "{err}");
    assert!(!out.contains("PRIVATE KEY"));
    // Listing a directory outside the job is refused too (names via stat are not hidden).
    let (code, _, _) = sh(&f, &format!("ls {}", f.root.join("outside/.ssh").display()));
    assert_ne!(code, 0);
    // System files stay readable.
    assert_eq!(sh(&f, "cat /private/etc/hosts > /dev/null").0, 0);
}

#[test]
fn writes_only_to_work_home_and_tmp() {
    let f = fixture();
    let (code, _, err) = sh(&f, "echo a > /work/new.txt && echo b > /home/agent/h.txt && echo c > \"$TMPDIR/t.txt\" 2>/dev/null || echo c > /tmp/t.txt");
    assert_eq!(code, 0, "{err}");
    assert!(f.work.join("new.txt").exists() && f.home.join("h.txt").exists());
    let outside = f.root.join("outside/planted.txt");
    let (code, _, _) = sh(&f, &format!("echo x > {}", outside.display()));
    assert_ne!(code, 0);
    assert!(!outside.exists());
    // job/ is read-only to the agent.
    assert_ne!(sh(&f, "echo x > /job/new.txt").0, 0);
    assert!(!f.job.join("new.txt").exists());
}

fn serve_once(body: &'static str) -> (u16, std::thread::JoinHandle<()>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let t = std::thread::spawn(move || {
        listener.set_nonblocking(false).unwrap();
        if let Ok((mut c, _)) = listener.accept() {
            let mut buf = [0u8; 2048];
            let _ = c.read(&mut buf);
            let _ = write!(c, "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len());
        }
    });
    (port, t)
}

#[test]
fn no_network_without_an_allowlist() {
    let f = fixture();
    let (port, _t) = serve_once("hello");
    let url = format!("http://127.0.0.1:{port}/");
    let (code, out, _, _) = run(&spec(&f, &["/usr/bin/curl", "-sS", "--max-time", "5", &url], Egress::None));
    assert_ne!(code, 0, "reached the network with egress none: {out}");
    let _ = std::net::TcpStream::connect(("127.0.0.1", port)); // release the server thread
}

#[test]
fn allowlisted_destinations_only_through_the_proxy() {
    let f = fixture();
    let (allowed, _t1) = serve_once("allowed");
    let (other, _t2) = serve_once("other");
    let egress = Egress::Allow(vec![Destination { host: "127.0.0.1".into(), port: allowed }]);
    // Through the proxy (curl honours HTTP_PROXY): the allowlisted server answers.
    let url = format!("http://127.0.0.1:{allowed}/");
    let (code, out, err, _) = run(&spec(&f, &["/usr/bin/curl", "-sS", "--max-time", "5", &url], egress.clone()));
    assert_eq!((code, out.as_str()), (0, "allowed"), "{err}");
    // An unlisted destination is refused by the proxy and reported.
    let url = format!("http://127.0.0.1:{other}/");
    let (_, out, _, denied) = run(&spec(&f, &["/usr/bin/curl", "-sS", "--max-time", "5", "-o", "/dev/null", "-w", "%{http_code}", &url], egress.clone()));
    assert_ne!(out, "200");
    assert_eq!(denied, vec![format!("127.0.0.1:{other}")]);
    // Bypassing the proxy is blocked by Seatbelt.
    let url = format!("http://127.0.0.1:{allowed}/");
    let (code, out, _, _) = run(&spec(&f, &["/usr/bin/curl", "-sS", "--noproxy", "*", "--max-time", "5", &url], egress));
    assert_ne!(code, 0, "bypassed the proxy: {out}");
    let _ = std::net::TcpStream::connect(("127.0.0.1", other));
    let _ = std::net::TcpStream::connect(("127.0.0.1", allowed));
}

fn live_in_group(pgid: i32) -> usize {
    let out = std::process::Command::new("/bin/ps").args(["-A", "-o", "pgid=,stat="]).output().unwrap();
    String::from_utf8_lossy(&out.stdout)
        .lines()
        .filter(|l| {
            let f: Vec<&str> = l.split_whitespace().collect();
            f.len() == 2 && f[0].parse::<i32>().ok() == Some(pgid) && !f[1].starts_with('Z')
        })
        .count()
}

#[test]
fn kill_ends_the_whole_process_group() {
    let f = fixture();
    let mut job = sandbox::spawn(&spec(&f, &["/bin/sh", "-c", "sleep 60 & sleep 60 & echo started; wait"], Egress::None)).unwrap();
    let mut out = job.stdout().unwrap();
    let mut first = [0u8; 7];
    out.read_exact(&mut first).unwrap();
    let pgid = job.host_pid();
    assert!(live_in_group(pgid) >= 3);
    job.kill();
    assert!(job.wait_timeout(Duration::from_secs(5)).unwrap().is_some());
    std::thread::sleep(Duration::from_millis(200));
    assert_eq!(live_in_group(pgid), 0, "processes survived kill");
    let limits = job.enforced_limits().mechanisms;
    assert!(limits.contains(&"seatbelt:sandbox-exec".to_string()) && limits.contains(&"egress:none".to_string()), "{limits:?}");
}

#[test]
fn rlimits_apply() {
    let f = fixture();
    let mut s = spec(&f, &["/bin/sh", "-c", "ulimit -f; ulimit -n"], Egress::None);
    s.limits = Limits { file_size_bytes: Some(1024 * 512), open_files: Some(64), ..Limits::default() };
    let (code, out, err, _) = run(&s);
    assert_eq!(code, 0, "{err}");
    let lines: Vec<&str> = out.lines().collect();
    assert_eq!(lines, ["512", "64"], "macOS sh reports ulimit -f in 1024-byte blocks");
}

#[test]
fn kill_also_ends_processes_that_left_the_group() {
    let f = fixture();
    let tag = format!("relay-escapee-{}", std::process::id());
    // (Not renaming $0: on macOS that overwrites the environment block, marker included.)
    let script = format!("perl -MPOSIX -e 'POSIX::setsid(); sleep 60' {tag} & echo started; wait");
    let mut job = sandbox::spawn(&spec(&f, &["/bin/sh", "-c", &script], Egress::None)).unwrap();
    let mut out = job.stdout().unwrap();
    let mut first = [0u8; 7];
    out.read_exact(&mut first).unwrap();
    let count = || {
        let o = std::process::Command::new("/usr/bin/pgrep").args(["-f", &tag]).output().unwrap();
        String::from_utf8_lossy(&o.stdout).lines().count()
    };
    for _ in 0..50 {
        if count() > 0 { break }
        std::thread::sleep(Duration::from_millis(50));
    }
    assert!(count() >= 1, "the escapee should be running in its own session");
    job.kill();
    std::thread::sleep(Duration::from_millis(300));
    assert_eq!(count(), 0, "a process that called setsid() survived kill");
}

#[test]
fn the_job_dies_with_its_supervisor() {
    // A separate supervisor process runs a long job; SIGKILL it and the job must go too.
    let f = fixture();
    let tag = format!("relay-orphan-{}", std::process::id());
    let spec_file = f.root.join("spec.json");
    let mut s = spec(&f, &["/bin/sh", "-c", &format!("sleep 60 {tag}; :")], Egress::None);
    s.argv = vec!["/bin/sh".into(), "-c".into(), format!("exec perl -e 'sleep 60' {tag}")];
    std::fs::write(&spec_file, serde_json::to_string(&s).unwrap()).unwrap();
    let mut sup = std::process::Command::new(env!("CARGO_BIN_EXE_relay-worker"))
        .args(["sandbox-exec", "--spec"]).arg(&spec_file).spawn().unwrap();
    let count = || {
        let o = std::process::Command::new("/usr/bin/pgrep").args(["-f", &format!("perl -e sleep 60 {tag}")]).output().unwrap();
        String::from_utf8_lossy(&o.stdout).lines().count()
    };
    for _ in 0..100 {
        if count() > 0 { break }
        std::thread::sleep(Duration::from_millis(50));
    }
    assert!(count() > 0, "the job did not start");
    sup.kill().unwrap();
    let _ = sup.wait();
    for _ in 0..40 {
        if count() == 0 { break }
        std::thread::sleep(Duration::from_millis(50));
    }
    assert_eq!(count(), 0, "the job outlived its killed supervisor");
}

#[test]
fn a_package_in_a_read_only_bind_imports_but_its_siblings_stay_closed() {
    // Python lists a sys.path entry before importing from it, so the bind's parent must be listable;
    // the parent's other files must still not be readable.
    let f = fixture();
    let checkout = f.root.join("outside/checkout");
    std::fs::create_dir_all(checkout.join("pkg")).unwrap();
    std::fs::write(checkout.join("pkg/__init__.py"), "VALUE = 'imported'\n").unwrap();
    std::fs::write(checkout.join("secret.txt"), "SIBLING SECRET").unwrap();
    let script = format!(
        "import sys; sys.path.insert(0, {:?}); import pkg; print(pkg.VALUE)\ntry:\n    open({:?}).read(); print('read')\nexcept OSError: print('denied')",
        checkout.to_str().unwrap(), checkout.join("secret.txt").to_str().unwrap());
    let mut s = spec(&f, &["/usr/bin/python3", "-I", "-c", &script], Egress::None);
    s.ro_binds = vec![(checkout.join("pkg"), PathBuf::from("/opt/relay/pkg"))];
    let (code, out, err, _) = run(&s);
    assert_eq!(code, 0, "{err}");
    assert_eq!(out.lines().collect::<Vec<_>>(), ["imported", "denied"], "{err}");
}
