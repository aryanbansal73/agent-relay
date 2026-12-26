//! Roadmap phase 3 sandbox exit tests. They run real namespaces and need
//! unprivileged user namespaces (or root) and python3 on the host.
#![cfg(target_os = "linux")]

use relay_worker::sandbox::{self, Destination, Egress, Limits, Running, SandboxSpec};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

const INIT: &str = env!("CARGO_BIN_EXE_relay-worker");
const RO: &[&str] = &["/usr", "/lib", "/lib64", "/bin", "/etc/alternatives"];

struct Dirs {
    _tmp: tempfile::TempDir,
    work: PathBuf,
    job: PathBuf,
}

/// The sandbox refuses host uid 0, so a root test run maps the agent to 65534 and
/// hands it the directories it needs.
fn own_for_sandbox(paths: &[&std::path::Path]) {
    // SAFETY: geteuid has no preconditions.
    if unsafe { libc::geteuid() } == 0 {
        for p in paths {
            std::os::unix::fs::chown(p, Some(65534), Some(65534)).unwrap();
        }
    }
}

/// uid/gid to put in a spec: 65534 for a root supervisor, None otherwise.
fn sandbox_ids() -> (Option<u32>, Option<u32>) {
    // SAFETY: geteuid has no preconditions.
    if unsafe { libc::geteuid() } == 0 { (Some(65534), Some(65534)) } else { (None, None) }
}

fn dirs() -> Dirs {
    let tmp = tempfile::tempdir().unwrap();
    let (work, job) = (tmp.path().join("work"), tmp.path().join("job"));
    std::fs::create_dir(&work).unwrap();
    std::fs::create_dir(&job).unwrap();
    std::fs::write(job.join("job.json"), "{}").unwrap();
    own_for_sandbox(&[tmp.path(), &work, &job]);
    Dirs { _tmp: tmp, work, job }
}

fn spec(d: &Dirs, code: &str, egress: Egress) -> SandboxSpec {
    SandboxSpec {
        work_dir: d.work.clone(),
        job_dir: d.job.clone(),
        home_dir: None,
        ro_binds: RO.iter().map(|p| (PathBuf::from(p), PathBuf::from(p))).collect(),
        argv: vec!["python3".into(), "-c".into(), code.into()],
        env: vec![("PATH".into(), "/usr/local/bin:/usr/bin:/bin".into()), ("HOME".into(), "/home/agent".into()), ("LANG".into(), "C.UTF-8".into())],
        cwd: None,
        egress,
        limits: Limits::default(),
        host_uid: sandbox_ids().0,
        host_gid: sandbox_ids().1,
        init_exe: Some(PathBuf::from(INIT)),
        session: None,
        broker: None,
    }
}

struct Out {
    code: i32,
    stdout: String,
    stderr: String,
    denied: Vec<String>,
}

fn collect(mut r: Option<Box<dyn Read + Send>>) -> std::thread::JoinHandle<String> {
    std::thread::spawn(move || {
        let mut s = String::new();
        if let Some(r) = r.as_mut() {
            let _ = r.read_to_string(&mut s);
        }
        s
    })
}

fn finish(mut job: Running, stdout: std::thread::JoinHandle<String>) -> Out {
    let err = collect(job.stderr());
    let code = match job.wait_timeout(Duration::from_secs(60)).unwrap() {
        Some(c) => c,
        None => {
            job.kill();
            panic!("sandboxed program did not finish within 60s");
        }
    };
    let out = Out { code, stdout: stdout.join().unwrap(), stderr: err.join().unwrap(), denied: job.denied_destinations() };
    assert!(!out.stderr.contains("relay-sandbox:"), "sandbox error: {}", out.stderr);
    out
}

fn run(s: &SandboxSpec) -> Out {
    let mut job = sandbox::spawn(s).expect("spawn sandbox");
    let out = collect(job.stdout());
    finish(job, out)
}

fn json(out: &Out) -> serde_json::Value {
    assert_eq!(out.code, 0, "stdout: {}\nstderr: {}", out.stdout, out.stderr);
    serde_json::from_str(out.stdout.trim()).unwrap_or_else(|e| panic!("bad output {:?}: {e}", out.stdout))
}

/// Host processes whose command line contains `marker`.
fn host_procs_with(marker: &str) -> Vec<String> {
    let mut found = Vec::new();
    for e in std::fs::read_dir("/proc").unwrap().flatten() {
        let name = e.file_name().to_string_lossy().to_string();
        if !name.bytes().all(|b| b.is_ascii_digit()) || name == std::process::id().to_string() {
            continue;
        }
        if let Ok(c) = std::fs::read(e.path().join("cmdline")) {
            if String::from_utf8_lossy(&c).contains(marker) {
                found.push(name);
            }
        }
    }
    found
}

fn wait_gone(marker: &str) {
    let deadline = Instant::now() + Duration::from_secs(10);
    while !host_procs_with(marker).is_empty() {
        assert!(Instant::now() < deadline, "processes with {marker} still alive: {:?}", host_procs_with(marker));
        std::thread::sleep(Duration::from_millis(50));
    }
}

fn unique(tag: &str) -> String {
    let nanos = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_nanos();
    format!("relay-test-{tag}-{}-{nanos}", std::process::id())
}

#[test]
fn filesystem_is_isolated() {
    let d = dirs();
    let secret = tempfile::tempdir().unwrap();
    std::fs::write(secret.path().join("secret.txt"), "s").unwrap();
    let home = std::env::var("HOME").unwrap_or_else(|_| "/root".into());
    let code = format!(
        r#"
import json, os, errno
def tries(p):
    try:
        open(p, "w").write("x"); return "ok"
    except OSError as e:
        return errno.errorcode[e.errno]
ro = lambda p: bool(os.statvfs(p).f_flag & os.ST_RDONLY)
print(json.dumps({{
  "root": sorted(os.listdir("/")),
  "secret": os.path.exists({secret:?}), "home": os.path.exists({home:?}),
  "job_ro": ro("/job"), "job_write": tries("/job/new"), "job_read": open("/job/job.json").read(),
  "usr_ro": ro("/usr"), "usr_write": tries("/usr/relay-test"), "root_write": tries("/new"),
  "work_write": tries("/work/from-sandbox.txt"), "home_write": tries("/home/agent/h"), "tmp_write": tries("/tmp/t"),
  "dev": sorted(os.listdir("/dev")), "passwd": open("/etc/passwd").read(), "cwd": os.getcwd(),
}}))
"#,
        secret = secret.path().to_str().unwrap(),
    );
    let v = json(&run(&spec(&d, &code, Egress::None)));
    let mut expected: Vec<String> = [".relay", "dev", "etc", "home", "job", "proc", "tmp", "work"].iter().map(|s| s.to_string()).collect();
    for p in RO {
        let top = p.trim_start_matches('/').split('/').next().unwrap().to_string();
        if Path::new(p).exists() && !expected.contains(&top) {
            expected.push(top);
        }
    }
    expected.sort();
    assert_eq!(v["root"], serde_json::json!(expected));
    assert_eq!(v["secret"], false, "unbound host temp dir is visible");
    assert_eq!(v["home"], false, "host home {home} is visible");
    assert_eq!(v["job_ro"], true);
    assert_eq!(v["job_write"], "EROFS");
    assert_eq!(v["job_read"], "{}");
    assert_eq!(v["usr_ro"], true);
    assert_ne!(v["usr_write"], "ok");
    assert_ne!(v["root_write"], "ok");
    assert_eq!(v["work_write"], "ok");
    assert_eq!(v["home_write"], "ok");
    assert_eq!(v["tmp_write"], "ok");
    assert_eq!(v["cwd"], "/work");
    assert!(v["passwd"].as_str().unwrap().contains("agent:x:1000:1000"));
    assert_eq!(v["dev"], serde_json::json!(["fd", "full", "null", "random", "stderr", "stdin", "stdout", "urandom", "zero"]));
    assert_eq!(std::fs::read_to_string(d.work.join("from-sandbox.txt")).unwrap(), "x");
}

#[test]
fn host_unix_sockets_are_unreachable() {
    use std::os::linux::net::SocketAddrExt;
    use std::os::unix::net::{SocketAddr, UnixListener, UnixStream};
    let d = dirs();
    let host_dir = tempfile::tempdir().unwrap();
    let path_sock = host_dir.path().join("host.sock");
    let _fs_listener = UnixListener::bind(&path_sock).unwrap();
    let name = unique("abstract");
    let _abs_listener = UnixListener::bind_addr(&SocketAddr::from_abstract_name(name.as_bytes()).unwrap()).unwrap();
    // Sanity: both are reachable from the host.
    UnixStream::connect(&path_sock).unwrap();
    UnixStream::connect_addr(&SocketAddr::from_abstract_name(name.as_bytes()).unwrap()).unwrap();
    let code = format!(
        r#"
import json, socket
def conn(addr):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(addr); return "connected"
    except OSError as e:
        return type(e).__name__
print(json.dumps({{"path": conn({path:?}), "abstract": conn("\0" + {name:?})}}))
"#,
        path = path_sock.to_str().unwrap(),
    );
    let v = json(&run(&spec(&d, &code, Egress::None)));
    assert_eq!(v["path"], "FileNotFoundError");
    assert_eq!(v["abstract"], "ConnectionRefusedError");
}

/// A tiny HTTP server on 127.0.0.1 that records request lines.
fn http_server(body: &'static str) -> (u16, Arc<Mutex<Vec<String>>>) {
    let l = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = l.local_addr().unwrap().port();
    let seen = Arc::new(Mutex::new(Vec::new()));
    let s = seen.clone();
    std::thread::spawn(move || {
        for c in l.incoming().flatten() {
            let mut r = BufReader::new(c);
            let mut line = String::new();
            let _ = r.read_line(&mut line);
            s.lock().unwrap().push(line.trim().to_string());
            loop {
                let mut h = String::new();
                if r.read_line(&mut h).unwrap_or(0) == 0 || h == "\r\n" {
                    break;
                }
            }
            let _ = write!(r.get_mut(), "HTTP/1.0 200 OK\r\nContent-Length: {}\r\n\r\n{body}", body.len());
        }
    });
    (port, seen)
}

#[test]
fn network_is_loopback_only_and_proxy_allowlists() {
    let d = dirs();
    let (allowed, seen) = http_server("hello-allowed");
    let (other, other_seen) = http_server("hello-other");
    let code = format!(
        r#"
import json, os, socket, http.client, urllib.request, urllib.error
def direct(port):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=3).close(); return "connected"
    except OSError as e:
        return type(e).__name__
def get(port, path):
    if "HTTP_PROXY" not in os.environ: return "no-proxy"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({{"http": os.environ["HTTP_PROXY"]}}))
    try:
        return opener.open("http://127.0.0.1:%d%s" % (port, path), timeout=10).read().decode()
    except urllib.error.HTTPError as e:
        return "HTTP %d" % e.code
    except OSError as e:
        return type(e).__name__
def tunnel(port):
    if "HTTP_PROXY" not in os.environ: return "no-proxy"
    c = http.client.HTTPConnection("127.0.0.1", 3128, timeout=10)
    c.set_tunnel("127.0.0.1", port)
    try:
        c.request("GET", "/tunnel"); return c.getresponse().read().decode()
    except OSError as e:
        return type(e).__name__ + ":" + str(e)
print(json.dumps({{"direct": direct({allowed}), "get": get({allowed}, "/hello?q=1"), "other": get({other}, "/x"),
  "tunnel": tunnel({allowed}), "tunnel_other": tunnel({other})}}))
"#
    );
    // No egress: nothing on the host's loopback is reachable.
    let none = run(&spec(&d, &code, Egress::None));
    let v = json(&none);
    assert_eq!(v["direct"], "ConnectionRefusedError");
    assert_eq!(v["get"], "no-proxy");
    assert!(none.denied.is_empty());

    // Allowlist one listener: only it is reachable, and only through the proxy.
    let allow = Egress::Allow(vec![Destination::parse(&format!("127.0.0.1:{allowed}")).unwrap()]);
    let out = run(&spec(&d, &code, allow));
    let v = json(&out);
    assert_eq!(v["direct"], "ConnectionRefusedError", "direct connections must not bypass the proxy");
    assert_eq!(v["get"], "hello-allowed");
    assert_eq!(v["tunnel"], "hello-allowed");
    assert_eq!(v["other"], "HTTP 403");
    assert!(v["tunnel_other"].as_str().unwrap().contains("403"), "{}", v["tunnel_other"]);
    assert_eq!(out.denied, vec![format!("127.0.0.1:{other}")]);
    let seen = seen.lock().unwrap().clone();
    assert!(seen.contains(&"GET /hello?q=1 HTTP/1.1".to_string()), "absolute-form not rewritten: {seen:?}");
    assert!(seen.contains(&"GET /tunnel HTTP/1.1".to_string()), "{seen:?}");
    assert!(other_seen.lock().unwrap().is_empty(), "denied listener was contacted");
}

#[test]
fn pid_namespace_contains_and_outlives_nothing() {
    let d = dirs();
    let marker = unique("orphan");
    let code = format!(
        r#"
import json, os, subprocess
subprocess.Popen(["python3", "-c", "import time; time.sleep(300)", {marker:?}])
pids = sorted(int(p) for p in os.listdir("/proc") if p.isdigit())
print(json.dumps({{"pid": os.getpid(), "ppid": os.getppid(), "pids": pids}}))
"#
    );
    let v = json(&run(&spec(&d, &code, Egress::None)));
    assert_eq!(v["pid"], 2);
    assert_eq!(v["ppid"], 1);
    let pids = v["pids"].as_array().unwrap();
    assert!(pids.len() <= 3 && pids.iter().all(|p| p.as_i64().unwrap() <= 10), "{pids:?}");
    wait_gone(&marker);

    // kill() of a running job leaves nothing behind either.
    let marker = unique("killed");
    let code = format!(
        r#"
import subprocess, time
subprocess.Popen(["python3", "-c", "import time; time.sleep(300)", {marker:?}])
print("ready", flush=True)
time.sleep(300)
"#
    );
    let mut job = sandbox::spawn(&spec(&d, &code, Egress::None)).unwrap();
    let mut out = BufReader::new(job.stdout().unwrap());
    let mut line = String::new();
    out.read_line(&mut line).unwrap();
    assert_eq!(line.trim(), "ready");
    let deadline = Instant::now() + Duration::from_secs(10);
    while host_procs_with(&marker).is_empty() {
        assert!(Instant::now() < deadline, "background process never appeared");
        std::thread::sleep(Duration::from_millis(20));
    }
    assert!(job.host_pid() > 1);
    job.kill();
    assert_eq!(job.wait_timeout(Duration::from_secs(10)).unwrap(), Some(137));
    wait_gone(&marker);
}

#[test]
fn interrupt_delivers_sigint() {
    let d = dirs();
    let code = r#"
import sys, time
try:
    print("ready", flush=True)
    time.sleep(60)
    print("not interrupted")
except KeyboardInterrupt:
    print("got-sigint")
    sys.exit(0)
"#;
    let mut job = sandbox::spawn(&spec(&d, code, Egress::None)).unwrap();
    let mut out = BufReader::new(job.stdout().unwrap());
    let mut line = String::new();
    out.read_line(&mut line).unwrap();
    assert_eq!(line.trim(), "ready");
    job.interrupt();
    assert_eq!(job.wait_timeout(Duration::from_secs(10)).unwrap(), Some(0));
    let mut rest = String::new();
    out.read_to_string(&mut rest).unwrap();
    assert_eq!(rest.trim(), "got-sigint");
}

#[test]
fn runs_as_unprivileged_agent_with_limits() {
    let d = dirs();
    let code = r#"
import json, os, pwd, resource, socket
open("/home/agent/from-sandbox", "w").write("h")
status = dict(l.split(":", 1) for l in open("/proc/self/status").read().splitlines() if ":" in l)
print(json.dumps({
  "uid": os.getuid(), "gid": os.getgid(), "euid": os.geteuid(), "user": pwd.getpwuid(os.getuid()).pw_name,
  "status": {k: v.split() for k, v in status.items() if k.startswith(("Cap", "NoNewPrivs", "Uid", "Gid"))},
  "nofile": resource.getrlimit(resource.RLIMIT_NOFILE)[0], "nproc": resource.getrlimit(resource.RLIMIT_NPROC)[0],
  "hostname": socket.gethostname(),
}))
"#;
    let mut s = spec(&d, code, Egress::None);
    let home = d.job.parent().unwrap().join("home");
    std::fs::create_dir(&home).unwrap();
    s.home_dir = Some(home.clone());
    s.limits = Limits { max_procs: Some(256), open_files: Some(128), ..Limits::default() };
    // SAFETY: geteuid has no preconditions.
    if unsafe { libc::geteuid() } == 0 {
        // A root supervisor maps the agent to a dedicated host uid; it must own the job dirs.
        for p in [d.job.parent().unwrap(), &d.work, &d.job, &home] {
            std::os::unix::fs::chown(p, Some(65534), Some(65534)).unwrap();
        }
        s.host_uid = Some(65534);
        s.host_gid = Some(65534);
    }
    let mut job = sandbox::spawn(&s).unwrap();
    let mechanisms = job.enforced_limits().mechanisms;
    assert!(mechanisms.contains(&"rlimit:nofile=128".to_string()), "{mechanisms:?}");
    assert!(mechanisms.iter().any(|m| m == "rlimit:nproc=256" || m == "cgroup:pids.max=256"), "{mechanisms:?}");
    let stdout = collect(job.stdout());
    let v = json(&finish(job, stdout));
    assert_eq!((v["uid"].as_i64(), v["gid"].as_i64(), v["euid"].as_i64()), (Some(1000), Some(1000), Some(1000)));
    assert_eq!(v["user"], "agent");
    let st = &v["status"];
    assert_eq!(st["Uid"], serde_json::json!(["1000", "1000", "1000", "1000"]));
    assert_eq!(st["Gid"], serde_json::json!(["1000", "1000", "1000", "1000"]));
    for cap in ["CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb"] {
        assert_eq!(st[cap], serde_json::json!(["0000000000000000"]), "{cap}");
    }
    assert_eq!(st["NoNewPrivs"], serde_json::json!(["1"]));
    assert_eq!(v["nofile"], 128);
    assert_eq!(v["hostname"], "relay-sandbox");
    assert_eq!(std::fs::read_to_string(home.join("from-sandbox")).unwrap(), "h");
}

#[test]
fn probe_succeeds() {
    sandbox::probe_with(Path::new(INIT)).expect("sandbox probe");
}

#[test]
fn spawn_reports_bad_specs() {
    let d = dirs();
    let mut s = spec(&d, "", Egress::None);
    s.work_dir = d.work.join("missing");
    assert!(matches!(sandbox::spawn(&s), Err(sandbox::SandboxError::Setup(_))));
    let mut s = spec(&d, "", Egress::None);
    s.argv = vec!["no-such-program-xyz".into()];
    let mut job = sandbox::spawn(&s).unwrap();
    let err = collect(job.stderr());
    assert_eq!(job.wait_timeout(Duration::from_secs(10)).unwrap(), Some(127));
    assert!(err.join().unwrap().contains("command not found"));
}

#[test]
fn sandbox_exec_streams_output_and_reports_denials() {
    let d = dirs();
    let (port, _) = http_server("unused");
    let code = format!(
        r#"
import os, sys, urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({{"http": os.environ["HTTP_PROXY"]}}))
try:
    opener.open("http://127.0.0.1:{port}/", timeout=10)
except Exception as e:
    print("refused:", getattr(e, "code", e))
print("to-stderr", file=sys.stderr)
sys.exit(3)
"#
    );
    let s = spec(&d, &code, Egress::Allow(vec![Destination::parse("example.invalid:443").unwrap()]));
    let file = d.job.parent().unwrap().join("spec.json");
    std::fs::write(&file, serde_json::to_string(&s).unwrap()).unwrap();
    let out = std::process::Command::new(INIT).args(["sandbox-exec", "--spec", file.to_str().unwrap()]).output().unwrap();
    let (stdout, stderr) = (String::from_utf8_lossy(&out.stdout), String::from_utf8_lossy(&out.stderr));
    assert_eq!(out.status.code(), Some(3), "stdout: {stdout}\nstderr: {stderr}");
    assert_eq!(stdout.trim(), "refused: 403");
    assert!(stderr.contains("to-stderr"));
    assert!(stderr.contains(&format!("relay-sandbox: denied 127.0.0.1:{port}")), "{stderr}");
}

/// C1, M1, L4: no controlling terminal, no /dev/tty, and the terminal-injection,
/// keyring and nested-namespace calls fail inside the agent.
#[test]
fn agent_has_no_terminal_keyring_or_nested_namespaces() {
    let d = dirs();
    let code = r#"
import ctypes, errno, fcntl, json, os, platform
libc = ctypes.CDLL(None, use_errno=True)
def err(fn):
    ctypes.set_errno(0)
    r = fn()
    return [r, errno.errorcode.get(ctypes.get_errno(), ctypes.get_errno())]
nr = {"x86_64": 250, "aarch64": 219}[platform.machine()]  # keyctl
stat = open("/proc/self/stat").read().rsplit(")", 1)[1].split()
print(json.dumps({
  "tty_nr": int(stat[4]),
  "session_leader": os.getsid(0) == os.getpid(),
  "dev_tty": os.path.exists("/dev/tty"),
  "tiocsti": err(lambda: libc.ioctl(0, 0x5412, ctypes.c_char_p(b"x"))),
  "tioclinux": err(lambda: libc.ioctl(0, 0x541C, ctypes.c_char_p(b"x"))),
  "keyctl": err(lambda: libc.syscall(nr, 0, -3, 0, 0, 0)),
  "unshare_user": err(lambda: libc.unshare(0x10000000)),
  "unshare_net": err(lambda: libc.unshare(0x40000000)),
  "plain_ioctl": err(lambda: libc.ioctl(0, 0x5401, ctypes.c_char_p(b"\0" * 64))),  # TCGETS: ENOTTY, not blocked
}))
"#;
    let v = json(&run(&spec(&d, code, Egress::None)));
    assert_eq!(v["tty_nr"], 0, "{v}");
    assert_eq!(v["session_leader"], true, "{v}");
    assert_eq!(v["dev_tty"], false, "{v}");
    for k in ["tiocsti", "tioclinux", "keyctl", "unshare_user", "unshare_net"] {
        assert_eq!(v[k], serde_json::json!([-1, "EPERM"]), "{k}: {v}");
    }
    assert_eq!(v["plain_ioctl"][1], "ENOTTY", "{v}");
}

/// H2, M6: /proc/sys and friends are read-only, /dev is frozen, tmpfs mounts are sized.
#[test]
fn proc_sys_is_read_only_and_tmpfs_is_bounded() {
    let d = dirs();
    let code = r#"
import json, os
mounts = {}
for line in open("/proc/self/mountinfo"):
    f = line.split()
    mounts[f[4]] = f[5].split(",")
def st(p):
    s = os.statvfs(p); return s.f_blocks * s.f_frsize
def writable(p):
    try:
        open(p + "/x", "w").close(); os.remove(p + "/x"); return True
    except OSError:
        return False
print(json.dumps({
  "proc_sys_ro": "ro" in mounts.get("/proc/sys", []),
  "sysrq_ro": not os.path.exists("/proc/sysrq-trigger") or "ro" in mounts.get("/proc/sysrq-trigger", []),
  "dev_ro": "ro" in mounts.get("/dev", []),
  "dev_writable": writable("/dev"),
  "tmp_bytes": st("/tmp"),
  "home_bytes": st("/home/agent"),
}))
"#;
    let v = json(&run(&spec(&d, code, Egress::None)));
    assert_eq!(v["proc_sys_ro"], true, "{v}");
    assert_eq!(v["sysrq_ro"], true, "{v}");
    assert_eq!(v["dev_ro"], true, "{v}");
    assert_eq!(v["dev_writable"], false, "{v}");
    for k in ["tmp_bytes", "home_bytes"] {
        let n = v[k].as_u64().unwrap();
        assert!(n > 0 && n <= 512 << 20, "{k} = {n}");
    }
}

/// H2: a sandbox is never mapped to host uid or gid 0.
#[test]
fn spawn_refuses_host_uid_zero() {
    let d = dirs();
    for (u, g) in [(Some(0), Some(0)), (Some(65534), Some(0)), (Some(0), Some(65534))] {
        let mut s = spec(&d, "pass", Egress::None);
        s.host_uid = u;
        s.host_gid = g;
        match sandbox::spawn(&s) {
            Err(sandbox::SandboxError::Setup(m)) => assert!(m.contains("host uid") || m.contains("host_uid"), "{m}"),
            other => panic!("expected a refusal, got {:?}", other.map(|_| ())),
        }
    }
    // A root supervisor that names no ids is refused too (unprivileged supervisors keep their own uid).
    // SAFETY: geteuid has no preconditions.
    if unsafe { libc::geteuid() } == 0 {
        let mut s = spec(&d, "pass", Egress::None);
        s.host_uid = None;
        s.host_gid = None;
        assert!(matches!(sandbox::spawn(&s), Err(sandbox::SandboxError::Setup(_))));
    }
}
