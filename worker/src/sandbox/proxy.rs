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
use std::time::{Duration, Instant};

const MAX_HEAD: usize = 16 * 1024;
const MAX_DENIED: usize = 64;
/// Connections served at once per job; more are closed without a reply.
pub(crate) const MAX_CONNS: usize = 64;
/// The whole request head must arrive within this, however slowly it is sent.
const HEAD_DEADLINE: Duration = Duration::from_secs(10);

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
    splice_limited(a, b, to_b, None)
}

/// `splice`, but at most `up_limit` bytes flow from a to b (then b's write side is closed).
pub(crate) fn splice_limited<A: Duplex, B: Duplex>(a: A, b: B, to_b: &[u8], up_limit: Option<u64>) {
    let (Ok(mut a2), Ok(mut b2)) = (a.dup(), b.dup()) else { return };
    let mut b = b;
    if !to_b.is_empty() && b.write_all(to_b).is_err() {
        return;
    }
    let up = std::thread::spawn(move || {
        let mut a = a;
        let copied = io::copy(&mut Read::by_ref(&mut a).take(up_limit.unwrap_or(u64::MAX)), &mut b).unwrap_or(0);
        // A request whose declared body is complete must not be followed by a half-close: some
        // servers (uvicorn) treat EOF on the read side as a disconnect and drop the answer. The
        // head carries `Connection: close`, so the upstream ends the exchange itself.
        if up_limit.is_none_or(|limit| copied < limit) {
            b.shut(Shutdown::Write);
        }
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
                {
                    let mut conns = s.conns.lock().unwrap();
                    if conns.len() >= MAX_CONNS {
                        continue; // over the cap: dropping `conn` closes it
                    }
                    if let Ok(c) = conn.try_clone() {
                        conns.insert(id, c);
                    }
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
    let Ok((head, rest)) = read_head(&mut client, Instant::now() + HEAD_DEADLINE) else {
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
        Request::Connect(d) | Request::Http(d, _, _) => d,
    };
    if !s.allow.iter().any(|a| a.port == dest.port && a.host.eq_ignore_ascii_case(&dest.host)) {
        record(s, dest.to_string());
        return respond(&mut client, "403 Forbidden");
    }
    if let Request::Http(_, _, body) = &req {
        // One request per connection: nothing but the declared body may follow the head.
        if rest.len() as u64 > *body {
            record(s, "invalid-request".into());
            return respond(&mut client, "403 Forbidden");
        }
    }
    let Ok(upstream) = connect(dest) else { return respond(&mut client, "502 Bad Gateway") };
    match req {
        Request::Connect(_) => {
            if client.write_all(b"HTTP/1.1 200 Connection established\r\n\r\n").is_ok() {
                splice(client, upstream, &rest);
            }
        }
        Request::Http(_, mut head, body) => {
            head.extend_from_slice(&rest);
            splice_limited(client, upstream, &head, Some(body - rest.len() as u64));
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
fn read_head(c: &mut UnixStream, deadline: Instant) -> io::Result<(Vec<u8>, Vec<u8>)> {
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
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return Err(io::Error::new(io::ErrorKind::TimedOut, "request head too slow"));
        }
        c.set_read_timeout(Some(left))?;
        let n = c.read(&mut chunk)?;
        if n == 0 {
            return Err(io::Error::new(io::ErrorKind::UnexpectedEof, "eof in request head"));
        }
        buf.extend_from_slice(&chunk[..n]);
    }
}

enum Request {
    Connect(Destination),
    /// Destination, the rewritten (origin-form, Connection: close) head, and the declared body length.
    Http(Destination, Vec<u8>, u64),
}

fn with_default_port(authority: &str, port: u16) -> String {
    let after_bracket = authority.rsplit(']').next().unwrap_or(authority);
    if after_bracket.contains(':') { authority.to_string() } else { format!("{authority}:{port}") }
}

/// Parse a request head. Err carries the "host:port" to record when one is identifiable.
fn parse(head: &[u8]) -> Result<Request, Option<String>> {
    let text = std::str::from_utf8(head).map_err(|_| None)?;
    // Lines end in CRLF and nowhere else: a bare CR or LF is how a header is smuggled past a
    // parser that splits differently from the upstream's.
    if text.replace("\r\n", "").contains(['\r', '\n']) {
        return Err(None);
    }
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
    let mut body = None;
    for h in headers {
        let name = h.split(':').next().unwrap_or("").trim().to_ascii_lowercase();
        match name.as_str() {
            // Chunked bodies cannot be bounded without parsing them; refuse rather than guess.
            "transfer-encoding" => return Err(Some(dest.to_string())),
            "content-length" => {
                let n = h.split_once(':').and_then(|(_, v)| v.trim().parse::<u64>().ok()).ok_or(None)?;
                if body.replace(n).is_some_and(|prev| prev != n) {
                    return Err(None);
                }
            }
            _ => {}
        }
        if !matches!(name.as_str(), "host" | "connection" | "proxy-connection" | "proxy-authorization" | "keep-alive") {
            out.push_str(h);
            out.push_str("\r\n");
        }
    }
    out.push_str("Connection: close\r\n\r\n");
    Ok(Request::Http(dest, out.into_bytes(), body.unwrap_or(0)))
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
            Ok(Request::Http(d, h, _)) => (d.to_string(), Some(String::from_utf8(h).unwrap())),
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

    #[test]
    fn refuses_bare_line_endings_and_unbounded_bodies() {
        // L1: a bare LF or CR inside the head, a chunked body, conflicting lengths.
        assert_eq!(dest(parse(b"GET http://a.test/ HTTP/1.1\r\nX-A: 1\nX-B: 2\r\n\r\n")).0, "err:None");
        assert_eq!(dest(parse(b"GET http://a.test/ HTTP/1.1\r\nX-A: 1\rX-B: 2\r\n\r\n")).0, "err:None");
        assert_eq!(dest(parse(b"POST http://a.test/ HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n")).0, "err:Some(\"a.test:80\")");
        assert_eq!(dest(parse(b"POST http://a.test/ HTTP/1.1\r\nContent-Length: 3\r\nContent-Length: 4\r\n\r\n")).0, "err:None");
        assert_eq!(dest(parse(b"POST http://a.test/ HTTP/1.1\r\nContent-Length: x\r\n\r\n")).0, "err:None");
        assert!(matches!(parse(b"POST http://a.test/ HTTP/1.1\r\nContent-Length: 3\r\nContent-Length: 3\r\n\r\n"), Ok(Request::Http(_, _, 3))));
    }

    fn socket_path(tag: &str) -> (tempfile::TempDir, PathBuf) {
        let d = tempfile::tempdir().unwrap();
        let p = d.path().join(format!("{tag}.sock"));
        (d, p)
    }

    #[test]
    fn head_deadline_covers_the_whole_head_not_each_read() {
        let (mut a, b) = UnixStream::pair().unwrap();
        let writer = std::thread::spawn(move || {
            // A byte every 50 ms never trips a per-read timeout but must trip the deadline.
            for _ in 0..40 {
                if b.try_clone().unwrap().write_all(b"G").is_err() {
                    return;
                }
                std::thread::sleep(Duration::from_millis(50));
            }
        });
        let started = Instant::now();
        let err = read_head(&mut a, Instant::now() + Duration::from_millis(400)).unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::TimedOut);
        assert!(started.elapsed() < Duration::from_millis(1500), "{:?}", started.elapsed());
        drop(a);
        writer.join().unwrap();
    }

    #[test]
    fn connections_are_capped() {
        let (_d, path) = socket_path("cap");
        let proxy = Proxy::start(&path, vec![], None).unwrap();
        let mut held: Vec<UnixStream> = (0..MAX_CONNS + 6).map(|_| UnixStream::connect(&path).unwrap()).collect();
        let mut closed = 0;
        for c in held.iter_mut() {
            c.set_read_timeout(Some(Duration::from_millis(300))).unwrap();
            if matches!(c.read(&mut [0u8; 1]), Ok(0)) {
                closed += 1;
            }
        }
        assert!(closed >= 6, "only {closed} connections were refused");
        drop(held);
        drop(proxy);
    }

    #[test]
    fn a_second_pipelined_request_is_refused_and_never_forwarded() {
        let upstream = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = upstream.local_addr().unwrap().port();
        upstream.set_nonblocking(true).unwrap();
        let (_d, path) = socket_path("pipe");
        let proxy = Proxy::start(&path, vec![Destination::parse(&format!("127.0.0.1:{port}")).unwrap()], None).unwrap();
        let mut c = UnixStream::connect(&path).unwrap();
        c.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
        let one = format!("GET http://127.0.0.1:{port}/a HTTP/1.1\r\n\r\n");
        c.write_all(format!("{one}{one}").as_bytes()).unwrap();
        let mut reply = String::new();
        let _ = c.read_to_string(&mut reply);
        assert!(reply.starts_with("HTTP/1.1 403"), "{reply:?}");
        assert!(upstream.accept().is_err(), "the pipelined bytes reached the upstream");
        assert_eq!(proxy.denied(), vec!["invalid-request".to_string()]);
    }
    #[test]
    fn a_complete_request_is_not_half_closed_before_the_answer() {
        // Regression: the proxy shut the upstream's write side as soon as the request was sent,
        // and uvicorn drops the answer of a request whose peer sent EOF.
        let upstream = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = upstream.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            let (mut s, _) = upstream.accept().unwrap();
            let mut buf = [0u8; 4096];
            let n = s.read(&mut buf).unwrap();
            assert!(buf[..n].starts_with(b"GET /a"));
            std::thread::sleep(Duration::from_millis(300));
            // Still open for writing: the proxy must not have sent EOF to us in the meantime.
            s.set_read_timeout(Some(Duration::from_millis(50))).unwrap();
            let eof = matches!(s.read(&mut buf), Ok(0));
            s.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok").unwrap();
            eof
        });
        let (_d, path) = socket_path("halfclose");
        let proxy = Proxy::start(&path, vec![Destination::parse(&format!("127.0.0.1:{port}")).unwrap()], None).unwrap();
        let mut c = UnixStream::connect(&path).unwrap();
        c.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
        c.write_all(format!("GET http://127.0.0.1:{port}/a HTTP/1.1\r\n\r\n").as_bytes()).unwrap();
        let mut reply = String::new();
        let _ = c.read_to_string(&mut reply);
        assert!(reply.starts_with("HTTP/1.1 200") && reply.ends_with("ok"), "{reply:?}");
        assert!(!server.join().unwrap(), "the upstream saw EOF before it answered");
        drop(proxy);
    }
}
