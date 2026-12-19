//! Memory forwarder for remote workers (docs/pairing-protocol.md, "Memory
//! access from a remote worker's sandbox").
//!
//! The agent cannot hold the device key, so in mutual TLS mode a lease with a
//! memory token gets a forwarder on a random `127.0.0.1` port. It accepts
//! plain HTTP/1.1 `POST` requests for exactly `/v1/memory/search`,
//! `/v1/memory/artifact` and `/v1/memory/handoffs`, carrying this lease's
//! memory token, and forwards them to the hub over mutual TLS. Everything
//! else gets 403 (400, 411, 413 or 417 for malformed requests). Requests and
//! answers are size-bounded, every socket has timeouts, at most a few
//! requests run at once, and nothing is forwarded once the lease is lost or
//! the forwarder is stopped. It is the agent's only allowed destination and
//! stops when the job ends. Nothing is logged.

use crate::hub::Transport;
use crate::lease_clock::LeaseBook;
use crate::sandbox::Destination;
use std::io::{self, Read, Write};
use std::net::{Shutdown, SocketAddr, TcpListener, TcpStream};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Arc;
use std::thread::JoinHandle;
use std::time::Duration;

pub const PATHS: &[&str] = &["/v1/memory/search", "/v1/memory/artifact", "/v1/memory/handoffs"];
pub const MAX_HEAD: usize = 16 * 1024;
pub const MAX_BODY: usize = 1024 * 1024;
pub const MAX_RESPONSE: usize = 4 * 1024 * 1024;
const MAX_ACTIVE: usize = 8;
const CLIENT_TIMEOUT: Duration = Duration::from_secs(10);
const HUB_TIMEOUT: Duration = Duration::from_secs(30);

struct Shared {
    transport: Transport,
    auth: String,
    leases: Arc<LeaseBook>,
    lease_id: String,
    stop: AtomicBool,
    active: AtomicUsize,
}

pub struct Forwarder {
    addr: SocketAddr,
    shared: Arc<Shared>,
    thread: Option<JoinHandle<()>>,
}

impl Forwarder {
    /// Listen on 127.0.0.1 with a random port.
    pub fn start(transport: Transport, memory_token: &str, leases: Arc<LeaseBook>, lease_id: &str) -> io::Result<Self> {
        let listener = TcpListener::bind(("127.0.0.1", 0))?;
        listener.set_nonblocking(true)?;
        let addr = listener.local_addr()?;
        let shared = Arc::new(Shared {
            transport,
            auth: format!("Bearer {memory_token}"),
            leases,
            lease_id: lease_id.to_string(),
            stop: AtomicBool::new(false),
            active: AtomicUsize::new(0),
        });
        let s = shared.clone();
        let thread = std::thread::Builder::new().name("memory-forwarder".into()).spawn(move || accept_loop(listener, s))?;
        Ok(Self { addr, shared, thread: Some(thread) })
    }

    pub fn destination(&self) -> Destination {
        Destination { host: "127.0.0.1".into(), port: self.addr.port() }
    }

    /// The `hub_url` the agent sees in job.json.
    pub fn url(&self) -> String {
        format!("http://127.0.0.1:{}", self.addr.port())
    }

    pub fn local_addr(&self) -> SocketAddr {
        self.addr
    }
}

impl Drop for Forwarder {
    fn drop(&mut self) {
        self.shared.stop.store(true, Ordering::SeqCst);
        if let Some(t) = self.thread.take() {
            let _ = t.join();
        }
    }
}

fn accept_loop(listener: TcpListener, shared: Arc<Shared>) {
    while !shared.stop.load(Ordering::SeqCst) {
        match listener.accept() {
            Ok((stream, peer)) => {
                if !peer.ip().is_loopback() {
                    continue;
                }
                let _ = stream.set_nonblocking(false);
                if shared.active.fetch_add(1, Ordering::SeqCst) >= MAX_ACTIVE {
                    shared.active.fetch_sub(1, Ordering::SeqCst);
                    let mut stream = stream;
                    let _ = stream.set_write_timeout(Some(CLIENT_TIMEOUT));
                    respond(&mut stream, 503, br#"{"detail": "Too many memory requests at once"}"#);
                    continue;
                }
                let s = shared.clone();
                let spawned = std::thread::Builder::new().name("memory-forward".into()).spawn(move || {
                    handle(stream, &s);
                    s.active.fetch_sub(1, Ordering::SeqCst);
                });
                if spawned.is_err() {
                    shared.active.fetch_sub(1, Ordering::SeqCst);
                }
            }
            Err(e) if e.kind() == io::ErrorKind::WouldBlock => std::thread::sleep(Duration::from_millis(20)),
            Err(_) => std::thread::sleep(Duration::from_millis(20)),
        }
    }
    // The listener closes here.
}

/// A request head that passed every check.
#[derive(Debug, PartialEq, Eq)]
pub struct Accepted {
    pub path: &'static str,
    pub content_length: usize,
}

/// Check a request head (everything before the blank line) against the
/// forwarder's rules. `expected_auth` is `Bearer <memory token>`.
pub fn check_head(head: &[u8], expected_auth: &str) -> Result<Accepted, Refusal> {
    let text = std::str::from_utf8(head).map_err(|_| (400, "Malformed request"))?;
    let mut lines = text.split("\r\n");
    let request_line = lines.next().unwrap_or("");
    let mut parts = request_line.split(' ');
    let (method, target, version) = match (parts.next(), parts.next(), parts.next(), parts.next()) {
        (Some(m), Some(t), Some(v), None) => (m, t, v),
        _ => return Err((400, "Malformed request line")),
    };
    if version != "HTTP/1.1" {
        return Err((403, "Only HTTP/1.1 is forwarded"));
    }
    if method != "POST" {
        return Err((403, "Only POST is forwarded"));
    }
    let path = PATHS.iter().copied().find(|p| *p == target).ok_or((403, "Only memory routes are forwarded"))?;
    let (mut length, mut auth, mut origin) = (None::<usize>, None::<&str>, false);
    for line in lines {
        if line.is_empty() {
            continue;
        }
        if line.starts_with([' ', '\t']) {
            return Err((400, "Folded headers are not accepted"));
        }
        let (name, value) = line.split_once(':').ok_or((400, "Malformed header"))?;
        if name.is_empty() || name.contains([' ', '\t']) {
            return Err((400, "Malformed header"));
        }
        let value = value.trim_matches([' ', '\t']);
        match name.to_ascii_lowercase().as_str() {
            "content-length" => {
                if length.is_some() || value.is_empty() || !value.bytes().all(|b| b.is_ascii_digit()) || value.len() > 9 {
                    return Err((400, "Bad Content-Length"));
                }
                length = Some(value.parse().map_err(|_| (400, "Bad Content-Length"))?);
            }
            "transfer-encoding" => return Err((400, "Transfer-Encoding is not accepted")),
            "expect" => return Err((417, "Expect is not supported")),
            "origin" => origin = true,
            "authorization" => {
                if auth.is_some() {
                    return Err((403, "Memory access denied"));
                }
                auth = Some(value);
            }
            _ => {}
        }
    }
    if origin {
        return Err((403, "Memory access denied"));
    }
    if !auth.is_some_and(|a| constant_time_eq(a.as_bytes(), expected_auth.as_bytes())) {
        return Err((403, "Memory access denied"));
    }
    let content_length = length.ok_or((411, "Content-Length is required"))?;
    if content_length > MAX_BODY {
        return Err((413, "Request body too large"));
    }
    Ok(Accepted { path, content_length })
}

fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    a.iter().zip(b).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}

fn reason(status: u16) -> &'static str {
    match status {
        200 => "OK",
        201 => "Created",
        400 => "Bad Request",
        401 => "Unauthorized",
        403 => "Forbidden",
        404 => "Not Found",
        409 => "Conflict",
        411 => "Length Required",
        413 => "Content Too Large",
        417 => "Expectation Failed",
        422 => "Unprocessable Content",
        431 => "Request Header Fields Too Large",
        502 => "Bad Gateway",
        503 => "Service Unavailable",
        _ => "Status",
    }
}

fn respond(stream: &mut TcpStream, status: u16, body: &[u8]) {
    let head = format!(
        "HTTP/1.1 {status} {}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        reason(status),
        body.len()
    );
    let _ = stream.write_all(head.as_bytes());
    let _ = stream.write_all(body);
    let _ = stream.flush();
    let _ = stream.shutdown(Shutdown::Both);
}

fn refuse(stream: &mut TcpStream, status: u16, detail: &str) {
    let body = serde_json::json!({ "detail": detail }).to_string();
    respond(stream, status, body.as_bytes());
}

/// A refusal: status and detail.
type Refusal = (u16, &'static str);

/// Read until the end of the head. Returns (head, bytes of body already read).
fn read_head(stream: &mut TcpStream) -> Result<(Vec<u8>, Vec<u8>), Refusal> {
    let mut buf = Vec::with_capacity(1024);
    let mut chunk = [0u8; 2048];
    loop {
        if let Some(i) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
            let rest = buf.split_off(i + 4);
            buf.truncate(i);
            return Ok((buf, rest));
        }
        if buf.len() > MAX_HEAD {
            return Err((431, "Request head too large"));
        }
        match stream.read(&mut chunk) {
            Ok(0) => return Err((400, "Incomplete request")),
            Ok(n) => buf.extend_from_slice(&chunk[..n]),
            Err(_) => return Err((400, "Request timed out")),
        }
    }
}

fn handle(mut stream: TcpStream, shared: &Shared) {
    let _ = stream.set_read_timeout(Some(CLIENT_TIMEOUT));
    let _ = stream.set_write_timeout(Some(CLIENT_TIMEOUT));
    let (head, mut body) = match read_head(&mut stream) {
        Ok(v) => v,
        Err((status, detail)) => return refuse(&mut stream, status, detail),
    };
    let accepted = match check_head(&head, &shared.auth) {
        Ok(a) => a,
        Err((status, detail)) => return refuse(&mut stream, status, detail),
    };
    if body.len() > accepted.content_length {
        return refuse(&mut stream, 400, "Body longer than Content-Length");
    }
    let missing = accepted.content_length - body.len();
    if missing > 0 {
        let mut rest = vec![0u8; missing];
        if stream.read_exact(&mut rest).is_err() {
            return refuse(&mut stream, 400, "Incomplete request body");
        }
        body.extend_from_slice(&rest);
    }
    if shared.stop.load(Ordering::SeqCst) || shared.leases.is_lost(&shared.lease_id) {
        return refuse(&mut stream, 403, "The lease is no longer active");
    }
    match shared.transport.forward(accepted.path, &shared.auth, &body, MAX_RESPONSE, HUB_TIMEOUT) {
        Ok(answer) => respond(&mut stream, answer.status, &answer.body),
        Err(_) => refuse(&mut stream, 502, "The hub is unreachable"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const AUTH: &str = "Bearer lease1.abcdef0123456789";

    fn head(lines: &[&str]) -> Vec<u8> {
        lines.join("\r\n").into_bytes()
    }

    fn ok_head(path: &str) -> Vec<u8> {
        let auth = format!("Authorization: {AUTH}");
        head(&[&format!("POST {path} HTTP/1.1"), "Host: 127.0.0.1:1234", &auth, "Content-Type: application/json", "Content-Length: 17"])
    }

    #[test]
    fn only_the_three_memory_routes_pass() {
        for p in PATHS {
            assert_eq!(check_head(&ok_head(p), AUTH), Ok(Accepted { path: p, content_length: 17 }));
        }
        for p in [
            "/v1/memory/search/", "/v1/memory/search?x=1", "/v1/memory/searchx", "/v1/memory", "/v1/memory/proj/ho_1",
            "/v1/leases/claim", "/v1/workers/heartbeat", "/v1/devices/renew", "/v1/enroll", "/V1/memory/search",
            "http://127.0.0.1:8766/v1/memory/search", "//v1/memory/search", "/v1/memory/../leases/claim", "*",
        ] {
            assert_eq!(check_head(&ok_head(p), AUTH).unwrap_err().0, 403, "{p}");
        }
    }

    #[test]
    fn methods_versions_headers_and_sizes() {
        let auth = format!("Authorization: {AUTH}");
        let cases: Vec<(Vec<&str>, u16)> = vec![
            (vec!["GET /v1/memory/search HTTP/1.1", &auth, "Content-Length: 0"], 403),
            (vec!["DELETE /v1/memory/search HTTP/1.1", &auth, "Content-Length: 0"], 403),
            (vec!["POST /v1/memory/search HTTP/1.0", &auth, "Content-Length: 1"], 403),
            (vec!["POST /v1/memory/search HTTP/2", &auth, "Content-Length: 1"], 403),
            (vec!["POST /v1/memory/search HTTP/1.1 x", &auth, "Content-Length: 1"], 400),
            (vec!["POST  /v1/memory/search HTTP/1.1", &auth, "Content-Length: 1"], 400),
            (vec!["POST /v1/memory/search HTTP/1.1", "Content-Length: 1"], 403),
            (vec!["POST /v1/memory/search HTTP/1.1", "Authorization: Bearer other.token", "Content-Length: 1"], 403),
            (vec!["POST /v1/memory/search HTTP/1.1", &auth, &auth, "Content-Length: 1"], 403),
            (vec!["POST /v1/memory/search HTTP/1.1", &auth, "Origin: http://evil.example", "Content-Length: 1"], 403),
            (vec!["POST /v1/memory/search HTTP/1.1", &auth], 411),
            (vec!["POST /v1/memory/search HTTP/1.1", &auth, "Content-Length: 1", "Content-Length: 1"], 400),
            (vec!["POST /v1/memory/search HTTP/1.1", &auth, "Content-Length: -1"], 400),
            (vec!["POST /v1/memory/search HTTP/1.1", &auth, "Content-Length: 1048577"], 413),
            (vec!["POST /v1/memory/search HTTP/1.1", &auth, "Transfer-Encoding: chunked"], 400),
            (vec!["POST /v1/memory/search HTTP/1.1", &auth, "Expect: 100-continue", "Content-Length: 1"], 417),
            (vec!["POST /v1/memory/search HTTP/1.1", &auth, " folded", "Content-Length: 1"], 400),
            (vec!["POST /v1/memory/search HTTP/1.1", &auth, "Bad Header: x", "Content-Length: 1"], 400),
        ];
        for (lines, want) in cases {
            assert_eq!(check_head(&head(&lines), AUTH).unwrap_err().0, want, "{lines:?}");
        }
        let at_limit = head(&["POST /v1/memory/handoffs HTTP/1.1", &auth, "content-length: 1048576"]);
        assert_eq!(check_head(&at_limit, AUTH).unwrap().content_length, MAX_BODY);
        assert_eq!(check_head(&[0xff, 0xfe], AUTH).unwrap_err().0, 400);
    }
}
