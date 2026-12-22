"""Worker listener: TLS 1.3 termination with client certificates, in process, in front of an ASGI app.

uvicorn does not hand the peer certificate to ASGI apps, so this layer terminates TLS itself with
the standard ssl module, parses HTTP/1.1 with h11 (already required by uvicorn and httpx) and calls
the app directly. The verified peer certificate travels only in the ASGI scope, next to a
per-process seal object that no client can produce. There is no internal network hop, so no
identity header exists to forge; incoming headers that look like one are stripped anyway.
"""

import asyncio
import http
import logging
import ssl
import threading

import h11

log = logging.getLogger("relay.gateway")

SEAL = object()  # Identifies scopes built by this gateway in this process.
MAX_HEADER_BYTES = 64 * 1024
MAX_BODY_BYTES = 8 * 1024 * 1024
IDLE_SECONDS = 60
HANDSHAKE_SECONDS = 15
STRIPPED_PREFIXES = (b"x-relay-", b"x-forwarded-", b"x-client-cert", b"x-ssl-")
CERT_CHECK_SECONDS = 3600


def server_context(ca, hosts=()):
    """TLS 1.3 only, server certificate from the hub CA, client certificates optional but verified."""
    ca.ensure_server(hosts)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_cert_chain(*map(str, ca.server_files))
    context.load_verify_locations(cadata=ca.ca_pem)
    # Enrollment routes need TLS without a client certificate. A presented certificate that does
    # not verify against the hub CA (unknown issuer, expired, wrong purpose) fails the handshake.
    context.verify_mode = ssl.CERT_OPTIONAL
    context.verify_flags |= ssl.VERIFY_X509_STRICT
    context.set_alpn_protocols(["http/1.1"])
    # No resumption: every connection presents and verifies its certificate again.
    context.num_tickets = 0
    context.options |= ssl.OP_NO_TICKET
    return context


def reloader(ca, context, hosts=()):
    """Reissue the server certificate when it nears expiry and load it for new connections."""
    def reload():
        if ca.ensure_server(hosts):
            context.load_cert_chain(*map(str, ca.server_files))
            log.info("Reissued the worker listener certificate")
            return True
        return False
    return reload


def _reason(status):
    try:
        return http.HTTPStatus(status).phrase.encode()
    except ValueError:
        return b""


def _response(status, body=b"", headers=()):
    return status, [(b"content-type", b"application/json"), *headers], body


class Gateway:
    def __init__(self, app, context, *, reload=None):
        self.app = app
        self.context = context
        self._reload = reload  # Called hourly; returns True when the server certificate changed.
        self._server = None
        self.port = None

    async def start(self, host, port):
        self._server = await asyncio.start_server(
            self._connection, host, port, ssl=self.context, ssl_handshake_timeout=HANDSHAKE_SECONDS,
            limit=MAX_HEADER_BYTES)
        self.port = self._server.sockets[0].getsockname()[1]
        if self._reload:
            asyncio.get_running_loop().create_task(self._refresh_certificate())
        return self

    async def _refresh_certificate(self):
        while True:
            await asyncio.sleep(CERT_CHECK_SECONDS)
            try:
                await asyncio.to_thread(self._reload)
            except Exception:  # Keep serving with the current certificate.
                log.exception("Server certificate check failed")

    async def serve_forever(self):
        async with self._server:
            await self._server.serve_forever()

    async def close(self):
        if self._server:
            self._server.close()
            await self._server.wait_closed()

    async def _connection(self, reader, writer):
        ssl_object = writer.get_extra_info("ssl_object")
        peer_der = ssl_object.getpeercert(binary_form=True) if ssl_object else None
        tls = {"seal": SEAL, "client_cert_der": peer_der, "tls_version": ssl_object.version() if ssl_object else None}
        conn = h11.Connection(h11.SERVER, max_incomplete_event_size=MAX_HEADER_BYTES)
        try:
            while True:
                request, body = await self._read_request(conn, reader, writer)
                if request is None:
                    break
                if body is None:
                    status, headers, payload = _response(413, b'{"detail":"Request body too large"}')
                    conn_close = True
                else:
                    status, headers, payload = await self._call(request, body, tls, writer)
                    conn_close = False
                headers = [(k, v) for k, v in headers if k.lower() not in (b"content-length", b"connection")]
                headers.append((b"content-length", str(len(payload)).encode()))
                if conn_close:
                    headers.append((b"connection", b"close"))
                writer.write(conn.send(h11.Response(status_code=status, headers=headers, reason=_reason(status))))
                writer.write(conn.send(h11.Data(data=payload)) if payload else b"")
                writer.write(conn.send(h11.EndOfMessage()))
                await writer.drain()
                if conn.our_state is h11.MUST_CLOSE or conn_close:
                    break
                conn.start_next_cycle()
        except h11.RemoteProtocolError as exc:
            try:
                writer.write(conn.send(h11.Response(status_code=exc.error_status_hint,
                                                    headers=[(b"content-length", b"0"), (b"connection", b"close")])))
                writer.write(conn.send(h11.EndOfMessage()))
                await writer.drain()
            except Exception:
                pass
        except (ConnectionError, ssl.SSLError, asyncio.TimeoutError, asyncio.IncompleteReadError):
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _read_request(self, conn, reader, writer):
        request, chunks, size = None, [], 0
        while True:
            event = conn.next_event()
            if event is h11.NEED_DATA:
                try:
                    data = await asyncio.wait_for(reader.read(65536), IDLE_SECONDS)
                except (ConnectionError, ssl.SSLError):
                    data = b""
                if not data and conn.their_state is h11.IDLE:
                    return None, None
                conn.receive_data(data)
                continue
            if isinstance(event, h11.ConnectionClosed):
                return None, None
            if isinstance(event, h11.Request):
                request = event
                if conn.they_are_waiting_for_100_continue:
                    writer.write(conn.send(h11.InformationalResponse(status_code=100, headers=[])))
            elif isinstance(event, h11.Data):
                size += len(event.data)
                if size > MAX_BODY_BYTES:
                    return request, None
                chunks.append(event.data)
            elif isinstance(event, h11.EndOfMessage):
                return request, b"".join(chunks)

    async def _call(self, request, body, tls, writer):
        target = request.target
        path, _, query = target.partition(b"?")
        headers = [(name.lower(), value) for name, value in request.headers
                   if not name.lower().startswith(STRIPPED_PREFIXES)]
        host = writer.get_extra_info("sockname")
        peer = writer.get_extra_info("peername")
        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": request.http_version.decode(), "method": request.method.decode(),
            "scheme": "https", "path": path.decode("latin-1"), "raw_path": path,
            "query_string": query, "root_path": "", "headers": headers,
            "client": tuple(peer[:2]) if peer else None, "server": tuple(host[:2]) if host else None,
            "extensions": {"relay.tls": tls},
        }
        sent = {"body": b""}
        delivered = False

        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.Event().wait()  # Never disconnects mid-request.

        async def send(message):
            if message["type"] == "http.response.start":
                sent["status"], sent["headers"] = message["status"], list(message.get("headers", []))
            elif message["type"] == "http.response.body":
                sent["body"] += message.get("body", b"")

        try:
            await self.app(scope, receive, send)
        except Exception:
            log.exception("Worker listener request failed")
            return _response(500, b'{"detail":"Internal error"}')
        if "status" not in sent:
            return _response(500, b'{"detail":"Internal error"}')
        return sent["status"], sent["headers"], sent["body"]


class ThreadedGateway:
    """Run a gateway on its own event loop thread: for tests and for embedding."""

    def __init__(self, app, context, host="127.0.0.1", port=0, reload=None):
        self._gateway = Gateway(app, context, reload=reload)
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(host, port), daemon=True)
        self._error = None

    def _run(self, host, port):
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._gateway.start(host, port))
        except Exception as exc:
            self._error = exc
            self._ready.set()
            return
        self._ready.set()
        self._loop.run_forever()
        self._loop.run_until_complete(self._gateway.close())
        self._loop.close()

    def __enter__(self):
        self._thread.start()
        self._ready.wait(10)
        if self._error:
            raise self._error
        return self

    @property
    def port(self):
        return self._gateway.port

    def __exit__(self, *exc):
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)
