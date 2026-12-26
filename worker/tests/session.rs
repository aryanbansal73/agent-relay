//! `relay-worker session` with real namespaces and Seatbelt profiles: one interactive program,
//! its own stdin and stdout, real paths, and a question for every unlisted address.
#![cfg(any(target_os = "linux", target_os = "macos"))]

use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::os::unix::net::UnixListener;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

const WORKER: &str = env!("CARGO_BIN_EXE_relay-worker");
/// The caller's own PATH may start with a folder the sandbox cannot read, such as a Homebrew one.
const SYSTEM_PATH: &str = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin";

struct Place {
    _tmp: tempfile::TempDir,
    root: PathBuf,
}

/// A home with a key in it, a project with its git data, and the folders a session gets.
fn place() -> Place {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path().canonicalize().unwrap();
    for d in ["owner/.ssh", "owner/other", "project/.git/hooks", "home", "scratch", "tmp"] {
        std::fs::create_dir_all(root.join(d)).unwrap();
    }
    std::fs::write(root.join("owner/.ssh/id"), "key").unwrap();
    std::fs::write(root.join("owner/other/file"), "other").unwrap();
    std::fs::write(root.join("project/.git/config"), "[core]\n").unwrap();
    std::fs::write(root.join("project/a.txt"), "a").unwrap();
    // SAFETY: geteuid has no preconditions.
    if unsafe { libc::geteuid() } == 0 {
        let ok = Command::new("chown").args(["-R", "65534:65534"]).arg(&root).status().unwrap();
        assert!(ok.success());
    }
    Place { _tmp: tmp, root }
}

fn spec(p: &Place, extra: Value) -> PathBuf {
    // SAFETY: geteuid has no preconditions.
    let id = (unsafe { libc::geteuid() } == 0).then_some(65534);
    let r = &p.root;
    let mut v = json!({
        "version": 1, "cwd": r.join("project"), "scratch": r.join("scratch"), "home": r.join("home"), "tmp": r.join("tmp"),
        "read": ["/usr", "/lib", "/lib64", "/bin"], "write": [r.join("project")],
        "protect": [r.join("project/.git/config"), r.join("project/.git/hooks")],
        "env": { "OWNER": r.join("owner") }, "pass_env": ["PATH", "PASSED_*"], "allow": [], "host_uid": id, "host_gid": id,
    });
    v.as_object_mut().unwrap().extend(extra.as_object().unwrap().clone());
    let file = r.join("session.json");
    std::fs::write(&file, v.to_string()).unwrap();
    file
}

fn start(file: &Path, code: &str) -> Child {
    Command::new(WORKER).arg("session").arg("--spec").arg(file).args(["--", "python3", "-u", "-c", code])
        .env("PATH", SYSTEM_PATH).env("PASSED_ON", "yes").env("GITHUB_TOKEN", "secret")
        .stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped()).spawn().unwrap()
}

fn finish(mut c: Child) -> (i32, String, String) {
    drop(c.stdin.take());
    let out = c.wait_with_output().unwrap();
    (out.status.code().unwrap_or(-1), String::from_utf8_lossy(&out.stdout).into(), String::from_utf8_lossy(&out.stderr).into())
}

/// Defines `t(name, f)`: prints the name and what happened.
const T: &str = r#"
import os, sys, urllib.request, urllib.error
O = os.environ["OWNER"]
def t(name, f):
    try: r = f()
    except urllib.error.HTTPError as e: r = "http %d" % e.code
    except OSError as e: r = "refused"
    print(name, r)
"#;

#[test]
fn a_session_talks_over_its_own_streams_and_sees_only_its_project() {
    let p = place();
    let file = spec(&p, json!({}));
    let mut c = start(&file, &format!("{T}{}", r#"
for line in sys.stdin:
    print("echo", line.strip())
    if line.startswith("go"): break
print(os.getcwd(), os.environ["HOME"], os.environ.get("PASSED_ON"), os.environ.get("GITHUB_TOKEN"))
t("project", lambda: open("a.txt").read())
t("write", lambda: open("new.txt", "w").write("x"))
t("key", lambda: open(O + "/.ssh/id").read())
t("other", lambda: open(O + "/other/file").read())
t("config", lambda: open(".git/config", "a").write("x"))
t("hook", lambda: open(".git/hooks/pre-commit", "w").write("x"))
t("swap", lambda: os.rename(".git/config", ".git/old"))
t("swap-parent", lambda: os.rename(".git", "git2"))
t("home", lambda: open(os.environ["HOME"] + "/kept", "w").write("x"))
"#));
    let mut stdin = c.stdin.take().unwrap();
    let mut out = BufReader::new(c.stdout.take().unwrap());
    let mut line = String::new();
    stdin.write_all(b"one\n").unwrap();
    out.read_line(&mut line).unwrap();
    assert_eq!(line, "echo one\n", "it answers while its input stays open");
    stdin.write_all(b"go\n").unwrap();
    let mut rest = String::new();
    out.read_to_string(&mut rest).unwrap();
    let r = p.root.display();
    let want = format!("echo go\n{r}/project {r}/home yes None\nproject a\nwrite 1\nkey refused\nother refused\nconfig refused\nhook refused\nswap refused\nswap-parent refused\nhome 1\n");
    assert_eq!(rest, want);
    assert_eq!(c.wait().unwrap().code(), Some(0));
    assert!(p.root.join("home/kept").exists() && p.root.join("project/new.txt").exists());
}

#[test]
fn an_unlisted_address_is_asked_about_each_time_and_a_silent_owner_means_no() {
    let server = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = server.local_addr().unwrap().port();
    std::thread::spawn(move || for c in server.incoming().flatten() {
        let mut c = c;
        let mut buf = [0u8; 2048];
        let _ = c.read(&mut buf);
        let _ = c.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nhi");
    });
    let p = place();
    let ask = p.root.join("ask.sock");
    let owner = UnixListener::bind(&ask).unwrap();
    let questions = std::thread::spawn(move || {
        let mut seen = vec![];
        for reply in ["{\"allow\":false}\n", "{\"allow\":true}\n", ""] {
            let (c, _) = owner.accept().unwrap();
            let mut line = String::new();
            BufReader::new(c.try_clone().unwrap()).read_line(&mut line).unwrap();
            (&c).write_all(reply.as_bytes()).unwrap();
            seen.push(serde_json::from_str::<Value>(&line).unwrap());
        }
        seen
    });
    let file = spec(&p, json!({ "ask": ask }));
    let code = format!("{T}\nfor i in range(3): t(str(i), lambda: urllib.request.urlopen('http://127.0.0.1:{port}/').read().decode())");
    let (exit, out, err) = finish(start(&file, &code));
    assert_eq!((exit, out.as_str()), (0, "0 http 403\n1 hi\n2 http 403\n"), "{err}");
    assert_eq!(questions.join().unwrap(), vec![json!({ "host": "127.0.0.1", "port": port }); 3]);
}

fn alive(pid: i32) -> bool {
    // SAFETY: signal 0 only checks for the process.
    unsafe { libc::kill(pid, 0) == 0 }
}

fn gone_within(pid: i32, secs: u64) -> bool {
    let end = Instant::now() + Duration::from_secs(secs);
    while Instant::now() < end {
        if !alive(pid) {
            return true;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    false
}

/// Host pids of the program and what it started, found by a marker in the arguments.
fn marked(marker: &str) -> Vec<i32> {
    let out = Command::new("ps").args(["-axo", "pid=,command="]).output().unwrap();
    String::from_utf8_lossy(&out.stdout).lines()
        .filter(|l| l.contains(marker) && !l.contains("relay-worker"))
        .filter_map(|l| l.split_whitespace().next()?.parse().ok()).collect()
}

#[test]
fn nothing_outlives_the_session_even_when_it_is_killed_or_ignores_the_request() {
    for (how, sig) in [("term", libc::SIGTERM), ("kill", libc::SIGKILL)] {
        let p = place();
        let file = spec(&p, json!({}));
        let marker = format!("mark-{how}-{}", std::process::id());
        let code = format!("import os, signal, subprocess, sys, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n\
            subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60) #{marker}'], start_new_session=True)\nprint('up')\ntime.sleep(60) #{marker}");
        let mut c = start(&file, &code);
        let mut line = String::new();
        BufReader::new(c.stdout.take().unwrap()).read_line(&mut line).unwrap();
        assert_eq!(line, "up\n");
        std::thread::sleep(Duration::from_millis(300));
        let pids = marked(&marker);
        assert!(pids.len() >= 2, "{pids:?}");
        // SAFETY: signals our own child.
        unsafe { libc::kill(c.id() as i32, sig) };
        c.wait().unwrap();
        for pid in pids {
            assert!(gone_within(pid, 8), "{how}: {pid} is still there");
        }
    }
}

#[test]
fn a_session_ends_when_the_program_that_started_it_dies() {
    let p = place();
    let file = spec(&p, json!({}));
    let marker = format!("mark-parent-{}", std::process::id());
    // A shell in between stands for the caller; its own exit leaves the session without a parent.
    let mut caller = Command::new("sh").arg("-c")
        .arg(format!("{WORKER} session --spec {} -- python3 -c 'import time; time.sleep(60) #{marker}' </dev/null & sleep 1; echo started; sleep 60", file.display()))
        .env("PATH", SYSTEM_PATH).stdout(Stdio::piped()).spawn().unwrap();
    let mut line = String::new();
    BufReader::new(caller.stdout.take().unwrap()).read_line(&mut line).unwrap();
    let pids = marked(&marker);
    assert!(!pids.is_empty());
    caller.kill().unwrap();
    caller.wait().unwrap();
    for pid in pids {
        assert!(gone_within(pid, 8), "{pid} is still there");
    }
}

#[test]
fn a_session_that_cannot_be_set_up_never_runs_the_program() {
    let p = place();
    let file = spec(&p, json!({ "protect": [p.root.join("project/none")] }));
    let (exit, out, err) = finish(start(&file, "print('ran')"));
    assert_eq!((exit, out.as_str()), (125, ""));
    assert!(err.contains("does not exist"), "{err}");
}
