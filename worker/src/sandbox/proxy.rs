//! Allowlisting egress proxy, served by the supervisor on a per-job Unix socket.
//!
//! Init forwards 127.0.0.1:3128 inside the sandbox to this socket. Accepted:
//! `CONNECT host:port` and absolute-form `http://host[:port]/...` requests to
//! exactly the listed destinations. Everything else gets `403` and is recorded
//! as "host:port" (or "invalid-request"). DNS is resolved here, on the host.
//! Nothing is logged: no URLs, no headers, no credentials.

use super::Destination;
use std::collections::HashMap;
use std::io::{self, Read, Write};
use std::net::{Shutdown, TcpStream, ToSocketAddrs};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::Duration;

const MAX_HEAD: usize = 16 * 1024;
const MAX_DENIED: usize = 64;

/// A bidirectional byte stream that can be cloned and half-closed.
pub(crate) trait Duplex: Read + Write + Send + Sized + 'static {
    fn dup(&self) -> io::Result<Self>;
    fn shut(&self, how: Shutdown);
}

impl Duplex for TcpStream {
    fn dup(&self) -> io::Result<Self> { self.try_clone() }
    fn shut(&self, how: Shutdown) { let _ = self.shutdown(how); }
}

impl Duplex for UnixStream {
    fn dup(&self) -> io::Result<Self> { self.try_clone() }
    fn shut(&self, how: Shutdown) { let _ = self.shutdown(how); }
}

/// Copy a<->b until both directions finish. `to_b` is sent to b first.
pub(crate) fn splice<A: Duplex, B: Duplex>(a: A, b: B, to_b: &[u8]) {
    let (Ok(mut a2), Ok(mut b2)) = (a.dup(), b.dup()) else { return };
    let mut b = b;
    if !to_b.is_empty() && b.write_all(to_b).is_err() {
        return;
    }
    let up = std::thread::spawn(move || {
        let mut a = a;
        let _ = io::copy(&mut a, &mut b);
        b.shut(Shutdown::Write);
    });
    let _ = io::copy(&mut b2, &mut a2);
    a2.shut(Shutdown::Write);
    let _ = up.join();
}

struct Shared {
    allow: Vec<Destination>,
    denied: Mutex<Vec<String>>,
    conns: Mutex<HashMap<u64, UnixStream>>,
    next: AtomicU64,
    stop: AtomicBool,
}

pub(crate) struct Proxy {
    path: PathBuf,
    shared: Arc<Shared>,
    thread: Option<JoinHandle<()>>,
}

impl Proxy {
    /// Bind `path` (owned by uid/gid when the supervisor is root) and start serving.
    pub(crate) fn start(path: &Path, allow: Vec<Destination>, owner: Option<(u32, u32)>) -> io::Result<Proxy> {
        let listener = UnixListener::bind(path)?;
        if let Some((uid, gid)) = owner {
            std::os::unix::fs::chown(path, Some(uid), Some(gid))?;
        }
        let shared = Arc::new(Shared {
            allow,
            denied: Mutex::new(Vec::new()),
            conns: Mutex::new(HashMap::new()),
            next: AtomicU64::new(0),
            stop: AtomicBool::new(false),
        });
        let s = shared.clone();
        let thread = std::thread::Builder::new().name("relay-egress-proxy".into()).spawn(move || {
            for conn in listener.incoming() {
                if s.stop.load(Ordering::SeqCst) {
                    break;
                }
                let Ok(conn) = conn else { continue };
                let id = s.next.fetch_add(1, Ordering::SeqCst);
                if let Ok(c) = conn.try_clone() {
                    s.conns.lock().unwrap().insert(id, c);
                }
                let s2 = s.clone();
                std::thread::spawn(move || {
                    handle(conn, &s2);
                    s2.conns.lock().unwrap().remove(&id);
                });
            }
        })?;
        Ok(Proxy { path: path.to_path_buf(), shared, thread: Some(thread) })
    }

    pub(crate) fn denied(&self) -> Vec<String> {
        self.shared.denied.lock().unwrap().clone()
    }

    /// Stop accepting, tear down open connections, join the accept thread.
    pub(crate) fn stop(&mut self) {
        self.shared.stop.store(true, Ordering::SeqCst);
        let _ = UnixStream::connect(&self.path); // wake the accept loop
        if let Some(t) = self.thread.take() {
            let _ = t.join();
        }
        for (_, c) in self.shared.conns.lock().unwrap().drain() {
            let _ = c.shutdown(Shutdown::Both);
        }
    }
}

impl Drop for Proxy {
    fn drop(&mut self) {
        self.stop();
    }
}

fn record(s: &Shared, what: String) {
    let mut d = s.denied.lock().unwrap();
    if !d.contains(&what) && d.len() < MAX_DENIED {
        d.push(what);
    }
}

fn respond(c: &mut UnixStream, status: &str) {
    let _ = write!(c, "HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n");
}

fn handle(mut client: UnixStream, s: &Shared) {
    let _ = client.set_read_timeout(Some(Duration::from_secs(30)));
    let Ok((head, rest)) = read_head(&mut client) else {
        record(s, "invalid-request".into());
        return respond(&mut client, "403 Forbidden");
    };
    let _ = client.set_read_timeout(None);
    let req = match parse(&head) {
        Ok(r) => r,
        Err(dest) => {
            record(s, dest.unwrap_or_else(|| "invalid-request".into()));
            return respond(&mut client, "403 Forbidden");
        }
    };
    let dest = match &req {
        Request::Connect(d) | Request::Http(d, _) => d,
    };
    if !s.allow.iter().any(|a| a.port == dest.port && a.host.eq_ignore_ascii_case(&dest.host)) {
        record(s, dest.to_string());
        return respond(&mut client, "403 Forbidden");
    }
    let Ok(upstream) = connect(dest) else { return respond(&mut client, "502 Bad Gateway") };
    match req {
        Request::Connect(_) => {
            if client.write_all(b"HTTP/1.1 200 Connection established\r\n\r\n").is_ok() {
                splice(client, upstream, &rest);
            }
        }
        Request::Http(_, mut head) => {
            head.extend_from_slice(&rest);
            splice(client, upstream, &head);
        }
    }
}

fn connect(d: &Destination) -> io::Result<TcpStream> {
    let mut last = io::Error::new(io::ErrorKind::NotFound, "no addresses");
    for addr in (d.host.as_str(), d.port).to_socket_addrs()? {
        match TcpStream::connect_timeout(&addr, Duration::from_secs(10)) {
            Ok(t) => return Ok(t),
            Err(e) => last = e,
        }
    }
    Err(last)
}

/// Read up to the end of the request head. Returns (head, bytes after it).
fn read_head(c: &mut UnixStream) -> io::Result<(Vec<u8>, Vec<u8>)> {
    let mut buf = Vec::with_capacity(1024);
    let mut chunk = [0u8; 2048];
    loop {
        if let Some(i) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
            let rest = buf.split_off(i + 4);
            return Ok((buf, rest));
        }
        if buf.len() > MAX_HEAD {
            return Err(io::Error::new(io::ErrorKind::InvalidData, "request head too large"));
        }
        let n = c.read(&mut chunk)?;
        if n == 0 {
            return Err(io::Error::new(io::ErrorKind::UnexpectedEof, "eof in request head"));
        }
        buf.extend_from_slice(&chunk[..n]);
    }
}

enum Request {
    Connect(Destination),
    /// Destination and the rewritten (origin-form, Connection: close) head.
    Http(Destination, Vec<u8>),
}

fn with_default_port(authority: &str, port: u16) -> String {
    let after_bracket = authority.rsplit(']').next().unwrap_or(authority);
    if after_bracket.contains(':') { authority.to_string() } else { format!("{authority}:{port}") }
}

/// Parse a request head. Err carries the "host:port" to record when one is identifiable.
fn parse(head: &[u8]) -> Result<Request, Option<String>> {
    let text = std::str::from_utf8(head).map_err(|_| None)?;
    let mut lines = text.split("\r\n");
    let first = lines.next().unwrap_or("");
    let mut parts = first.split(' ');
    let (Some(method), Some(target), Some(version), None) = (parts.next(), parts.next(), parts.next(), parts.next()) else {
        return Err(None);
    };
    if !version.starts_with("HTTP/1.") || method.is_empty() || !method.bytes().all(|b| b.is_ascii_uppercase()) {
        return Err(None);
    }
    let headers: Vec<&str> = lines.filter(|l| !l.is_empty()).collect();
    if method == "CONNECT" {
        return Destination::parse(target).map(Request::Connect).map_err(|_| None);
    }
    let lower = target.get(..7).map(|s| s.to_ascii_lowercase());
    if lower.as_deref() != Some("http://") {
        // Origin-form, https:// or anything else: refuse, naming the Host if there is one.
        let host = headers.iter().find_map(|h| {
            let (k, v) = h.split_once(':')?;
            k.trim().eq_ignore_ascii_case("host").then(|| v.trim().to_string())
        });
        let dest = host.and_then(|h| Destination::parse(&with_default_port(&h, 80)).ok());
        return Err(dest.map(|d| d.to_string()));
    }
    let after = &target[7..];
    let end = after.find(['/', '?', '#']).unwrap_or(after.len());
    let authority = after[..end].rsplit('@').next().unwrap_or("");
    let dest = Destination::parse(&with_default_port(authority, 80)).map_err(|_| None)?;
    let mut path = after[end..].split('#').next().unwrap_or("").to_string();
    if !path.starts_with('/') {
        path.insert(0, '/');
    }
    let mut out = format!("{method} {path} {version}\r\nHost: {}\r\n", host_header(&dest));
    for h in headers {
        let name = h.split(':').next().unwrap_or("").trim().to_ascii_lowercase();
        if !matches!(name.as_str(), "host" | "connection" | "proxy-connection" | "proxy-authorization" | "keep-alive") {
            out.push_str(h);
            out.push_str("\r\n");
        }
    }
    out.push_str("Connection: close\r\n\r\n");
    Ok(Request::Http(dest, out.into_bytes()))
}

fn host_header(d: &Destination) -> String {
    if d.port == 80 {
        if d.host.contains(':') { format!("[{}]", d.host) } else { d.host.clone() }
    } else {
        d.to_string()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn dest(r: Result<Request, Option<String>>) -> (String, Option<String>) {
        match r {
            Ok(Request::Connect(d)) => (d.to_string(), None),
            Ok(Request::Http(d, h)) => (d.to_string(), Some(String::from_utf8(h).unwrap())),
            Err(e) => (format!("err:{e:?}"), None),
        }
    }

    #[test]
    fn parses_connect_and_absolute_form() {
        assert_eq!(dest(parse(b"CONNECT API.example.com:443 HTTP/1.1\r\nHost: x\r\n\r\n")).0, "api.example.com:443");
        let (d, h) = dest(parse(b"GET http://user:pw@Example.com/a?b=1 HTTP/1.1\r\nHost: evil\r\nProxy-Connection: keep-alive\r\nAccept: */*\r\n\r\n"));
        assert_eq!(d, "example.com:80");
        assert_eq!(h.unwrap(), "GET /a?b=1 HTTP/1.1\r\nHost: example.com\r\nAccept: */*\r\nConnection: close\r\n\r\n");
        assert_eq!(dest(parse(b"GET http://[::1]:8080 HTTP/1.0\r\n\r\n")).0, "[::1]:8080");
    }

    #[test]
    fn refuses_other_forms() {
        assert_eq!(dest(parse(b"GET / HTTP/1.1\r\nHost: a.test:81\r\n\r\n")).0, "err:Some(\"a.test:81\")");
        assert_eq!(dest(parse(b"GET https://a.test/ HTTP/1.1\r\n\r\n")).0, "err:None");
        assert_eq!(dest(parse(b"garbage\r\n\r\n")).0, "err:None");
    }
}
