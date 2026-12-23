//! Test support: a tiny fake hub over std TcpListener and a small JSON
//! Schema checker for the repository's schemas.

use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::path::Path;
use std::sync::{Arc, Mutex};

#[derive(Debug, Clone)]
pub struct Request {
    pub path: String,
    pub auth: String,
    pub raw_body: String,
    pub body: Value,
}

#[derive(Default)]
pub struct Behavior {
    /// Returned (once) by the next claim.
    pub claim: Option<Value>,
    /// Answer renew events with 409 "Lease no longer active".
    pub refuse_renew: bool,
    /// Unreachable: read each request, then close the connection unanswered.
    pub down: bool,
    /// Attached, on every renew and progress answer, as `"steering"` (the hub repeats a message until it is acknowledged).
    pub steering: Option<Value>,
}

pub struct FakeHub {
    pub url: String,
    pub requests: Arc<Mutex<Vec<Request>>>,
    pub behavior: Arc<Mutex<Behavior>>,
}

impl FakeHub {
    pub fn start() -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let requests: Arc<Mutex<Vec<Request>>> = Arc::default();
        let behavior: Arc<Mutex<Behavior>> = Arc::default();
        let (reqs, beh) = (requests.clone(), behavior.clone());
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(stream) = stream else { continue };
                let (reqs, beh) = (reqs.clone(), beh.clone());
                std::thread::spawn(move || {
                    let mut reader = BufReader::new(stream.try_clone().unwrap());
                    let mut line = String::new();
                    if reader.read_line(&mut line).is_err() {
                        return;
                    }
                    let path = line.split_whitespace().nth(1).unwrap_or("").to_string();
                    let (mut len, mut auth) = (0usize, String::new());
                    loop {
                        let mut h = String::new();
                        if reader.read_line(&mut h).is_err() || h.trim().is_empty() {
                            break;
                        }
                        let (k, v) = h.split_once(':').unwrap_or(("", ""));
                        match k.trim().to_ascii_lowercase().as_str() {
                            "content-length" => len = v.trim().parse().unwrap_or(0),
                            "authorization" => auth = v.trim().to_string(),
                            _ => {}
                        }
                    }
                    let mut body = vec![0; len];
                    let _ = reader.read_exact(&mut body);
                    let raw_body = String::from_utf8_lossy(&body).into_owned();
                    let parsed: Value = serde_json::from_str(&raw_body).unwrap_or(Value::Null);
                    if beh.lock().unwrap().down {
                        return;
                    }
                    reqs.lock().unwrap().push(Request { path: path.clone(), auth, raw_body, body: parsed.clone() });
                    let (status, answer) = route(&path, &parsed, &beh);
                    let text = answer.to_string();
                    let mut w = stream;
                    let _ = write!(
                        w,
                        "HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{text}",
                        text.len()
                    );
                });
            }
        });
        Self { url, requests, behavior }
    }

    pub fn events(&self) -> Vec<Value> {
        self.requests.lock().unwrap().iter().filter(|r| r.path.ends_with("/events")).map(|r| r.body.clone()).collect()
    }

    pub fn artifacts(&self) -> Vec<Value> {
        self.requests.lock().unwrap().iter().filter(|r| r.path.ends_with("/artifacts")).map(|r| r.body.clone()).collect()
    }
}

fn route(path: &str, body: &Value, beh: &Arc<Mutex<Behavior>>) -> (u16, Value) {
    if path == "/v1/workers/heartbeat" {
        return (200, json!({"accepted": true, "limits": []}));
    }
    if path == "/v1/leases/claim" {
        return (200, beh.lock().unwrap().claim.take().unwrap_or(Value::Null));
    }
    if path.ends_with("/events") {
        if body["type"] == "renew" && beh.lock().unwrap().refuse_renew {
            return (409, json!({"detail": "Lease no longer active"}));
        }
        let steering = beh.lock().unwrap().steering.clone();
        return match steering {
            Some(list) if matches!(body["type"].as_str(), Some("renew" | "progress")) => (200, json!({"accepted": true, "steering": list})),
            _ => (200, json!({"accepted": true})),
        };
    }
    if path.ends_with("/artifacts") {
        let content = body["content"].as_str().unwrap_or("");
        return (200, json!({"digest": crate::util::sha256_digest(content.as_bytes()), "bytes": content.len()}));
    }
    (404, json!({"detail": "Resource not found"}))
}

// ------------------------------------------------------------- schemas ----

pub fn load_schema(name: &str) -> Value {
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("../schemas").join(format!("{name}.schema.json"));
    serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap()
}

/// The patterns used in the schemas, checked without a regex engine.
fn pattern_matches(pattern: &str, s: &str) -> bool {
    let hex = |t: &str, n: usize| t.len() == n && t.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b));
    match pattern {
        "^sha256:[0-9a-f]{64}$" => s.strip_prefix("sha256:").is_some_and(|h| hex(h, 64)),
        "^[0-9a-f]{32}$" => hex(s, 32),
        "^[0-9a-f]{40}$" => hex(s, 40),
        "^[a-z0-9][a-z0-9._-]{0,63}$" => crate::util::is_slug(s),
        other => panic!("pattern {other} not supported by the test checker"),
    }
}

/// Check `value` against the subset of JSON Schema the repository uses.
/// Returns a list of errors (empty = valid).
pub fn validate(schema: &Value, value: &Value) -> Vec<String> {
    let mut errors = vec![];
    check(schema, schema, value, "$", &mut errors);
    errors
}

fn resolve<'a>(root: &'a Value, schema: &'a Value) -> &'a Value {
    if let Some(r) = schema.get("$ref").and_then(Value::as_str) {
        let path = r.trim_start_matches("#/");
        return root.pointer(&format!("/{path}")).unwrap_or(schema);
    }
    schema
}

fn check(root: &Value, schema: &Value, v: &Value, at: &str, errors: &mut Vec<String>) {
    let schema = resolve(root, schema);
    if let Some(c) = schema.get("const") {
        if c != v {
            errors.push(format!("{at}: expected const {c}"));
        }
    }
    if let Some(e) = schema.get("enum").and_then(Value::as_array) {
        if !e.contains(v) {
            errors.push(format!("{at}: {v} not in enum"));
        }
    }
    if let Some(t) = schema.get("type").and_then(Value::as_str) {
        let ok = match t {
            "object" => v.is_object(),
            "array" => v.is_array(),
            "string" => v.is_string(),
            "integer" => v.is_i64() || v.is_u64(),
            "number" => v.is_number(),
            "boolean" => v.is_boolean(),
            _ => true,
        };
        if !ok {
            errors.push(format!("{at}: expected {t}"));
            return;
        }
    }
    if let Some(s) = v.as_str() {
        if let Some(n) = schema.get("maxLength").and_then(Value::as_u64) {
            if s.chars().count() as u64 > n {
                errors.push(format!("{at}: longer than {n}"));
            }
        }
        if let Some(n) = schema.get("minLength").and_then(Value::as_u64) {
            if (s.chars().count() as u64) < n {
                errors.push(format!("{at}: shorter than {n}"));
            }
        }
        if let Some(p) = schema.get("pattern").and_then(Value::as_str) {
            if !pattern_matches(p, s) {
                errors.push(format!("{at}: does not match {p}"));
            }
        }
        if schema.get("format").and_then(Value::as_str) == Some("date-time") && crate::util::parse_time(s).is_none() {
            errors.push(format!("{at}: not a date-time"));
        }
    }
    if let Some(n) = v.as_f64() {
        if let Some(min) = schema.get("minimum").and_then(Value::as_f64) {
            if n < min {
                errors.push(format!("{at}: below {min}"));
            }
        }
    }
    if let Some(obj) = v.as_object() {
        if let Some(req) = schema.get("required").and_then(Value::as_array) {
            for k in req.iter().filter_map(Value::as_str) {
                if !obj.contains_key(k) {
                    errors.push(format!("{at}: missing {k}"));
                }
            }
        }
        let props = schema.get("properties").and_then(Value::as_object);
        for (k, child) in obj {
            match props.and_then(|p| p.get(k)) {
                Some(s) => check(root, s, child, &format!("{at}.{k}"), errors),
                None if schema.get("additionalProperties") == Some(&Value::Bool(false)) => {
                    errors.push(format!("{at}: unexpected property {k}"))
                }
                None => {}
            }
        }
    }
    if let Some(arr) = v.as_array() {
        if let Some(items) = schema.get("items") {
            for (i, child) in arr.iter().enumerate() {
                check(root, items, child, &format!("{at}[{i}]"), errors);
            }
        }
        if schema.get("uniqueItems") == Some(&Value::Bool(true)) {
            for (i, a) in arr.iter().enumerate() {
                if arr[..i].contains(a) {
                    errors.push(format!("{at}: duplicate item {a}"));
                }
            }
        }
    }
    if let Some(all) = schema.get("allOf").and_then(Value::as_array) {
        for s in all {
            if let (Some(cond), Some(then)) = (s.get("if"), s.get("then")) {
                if validate_inner(root, cond, v) {
                    check(root, then, v, at, errors);
                }
            } else {
                check(root, s, v, at, errors);
            }
        }
    }
}

fn validate_inner(root: &Value, schema: &Value, v: &Value) -> bool {
    let mut e = vec![];
    check(root, schema, v, "$", &mut e);
    e.is_empty()
}

#[test]
fn checker_accepts_examples_and_rejects_bad_events() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../examples");
    let event_schema = load_schema("lease-event");
    let example: Value = serde_json::from_str(&std::fs::read_to_string(root.join("lease-event.json")).unwrap()).unwrap();
    assert!(validate(&event_schema, &example).is_empty(), "{:?}", validate(&event_schema, &example));
    let caps: Value = serde_json::from_str(&std::fs::read_to_string(root.join("worker-capabilities.json")).unwrap()).unwrap();
    assert!(validate(&load_schema("worker-capabilities"), &caps).is_empty());

    let mut bad = example.clone();
    bad.as_object_mut().unwrap().remove("usage");
    assert!(!validate(&event_schema, &bad).is_empty(), "result needs usage");
    let mut bad = example.clone();
    bad["extra"] = json!(1);
    assert!(!validate(&event_schema, &bad).is_empty());
    let mut bad = example;
    bad["result"]["outcome"] = json!("merged");
    assert!(!validate(&event_schema, &bad).is_empty());
}

/// macOS stand-ins for the /proc readers the tests use on Linux.
#[cfg(target_os = "macos")]
pub mod macproc {
    use std::process::Command;

    /// Live (not zombie) processes in a process group, from `ps`.
    pub fn live_in_group(pgid: i32) -> Vec<i32> {
        let out = Command::new("/bin/ps").args(["-A", "-o", "pid=,pgid=,stat="]).output().unwrap();
        String::from_utf8_lossy(&out.stdout)
            .lines()
            .filter_map(|l| {
                let f: Vec<&str> = l.split_whitespace().collect();
                (f.len() == 3 && f[1].parse::<i32>().ok() == Some(pgid) && !f[2].starts_with('Z')).then(|| f[0].parse().ok())?
            })
            .collect()
    }

    /// TCP LISTEN sockets of a process, from `lsof`.
    pub fn listeners_of(pid: u32) -> Vec<(std::net::IpAddr, u16)> {
        let out = Command::new("/usr/sbin/lsof")
            .args(["-nP", "-a", "-p", &pid.to_string(), "-iTCP", "-sTCP:LISTEN", "-Fn"])
            .output()
            .unwrap();
        String::from_utf8_lossy(&out.stdout)
            .lines()
            .filter_map(|l| l.strip_prefix('n'))
            .filter_map(|addr| {
                let (host, port) = addr.rsplit_once(':')?;
                let host = host.trim_start_matches('[').trim_end_matches(']');
                let ip = if host == "*" { std::net::Ipv4Addr::UNSPECIFIED.into() } else { host.parse().ok()? };
                Some((ip, port.parse().ok()?))
            })
            .collect()
    }
}
