"""Low-level HTTP helpers shared by the router and instance frontends."""
import http.client
import json
import logging
import socket
import socketserver
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger(__name__)


class BadRequest(Exception):
    def __init__(self, message, status=400):
        Exception.__init__(self, message)
        self.status = status


class UpstreamConnectError(Exception):
    pass


class QuietHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that skips the reverse-DNS lookup in server_bind.

    HTTPServer.server_bind() calls socket.getfqdn(host), which can block for
    ~35 seconds on macOS/Python 3.12 for 127.0.0.1. We never use server_name
    for anything, so set it directly instead.
    """
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port


def send_json(handler, status, payload, extra_headers=None):
    body = json.dumps(payload, ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Connection", "close")
    if extra_headers:
        for key, value in extra_headers.items():
            handler.send_header(key, value)
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(body)
        handler.wfile.flush()
    handler.close_connection = True


def error_payload(message, err_type="invalid_request_error", param=None, code=None):
    return {
        "error": {
            "message": message,
            "type": err_type,
            "param": param,
            "code": code,
        }
    }


def openai_error(handler, status, message, err_type="invalid_request_error",
                 param=None, code=None):
    send_json(handler, status,
              error_payload(message, err_type=err_type, param=param, code=code))


def read_body(handler, limit):
    te = (handler.headers.get("Transfer-Encoding") or "").lower()
    if "chunked" in te:
        chunks = []
        total = 0
        while True:
            line = handler.rfile.readline(65537)
            if not line:
                raise BadRequest("incomplete chunked request body")
            line = line.split(b";", 1)[0].strip()
            try:
                size = int(line, 16)
            except ValueError:
                raise BadRequest("malformed chunked request body")
            if size == 0:
                while True:
                    trailer = handler.rfile.readline(65537)
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                break
            total += size
            if total > limit:
                raise BadRequest("request body too large", 413)
            data = handler.rfile.read(size)
            if len(data) != size:
                raise BadRequest("incomplete chunked request body")
            chunks.append(data)
            handler.rfile.read(2)
        return b"".join(chunks)
    raw = handler.headers.get("Content-Length")
    if raw is None:
        return b""
    try:
        length = int(raw)
    except ValueError:
        raise BadRequest("invalid Content-Length")
    if length < 0:
        raise BadRequest("invalid Content-Length")
    if length > limit:
        raise BadRequest("request body too large", 413)
    if length == 0:
        return b""
    body = handler.rfile.read(length)
    if len(body) != length:
        raise BadRequest("incomplete request body")
    return body


def forward(port, method, path, headers, body, wfile, host="127.0.0.1"):
    """Forward a request to a local Splash instance, streaming the response bytes."""
    try:
        sock = socket.create_connection((host, port), timeout=30)
    except OSError as e:
        raise UpstreamConnectError(str(e))
    started = False
    try:
        sock.settimeout(None)
        lines = ["%s %s HTTP/1.1" % (method, path),
                 "Host: %s:%d" % (host, port),
                 "Connection: close",
                 "Content-Length: %d" % len(body)]
        for key, value in headers:
            low = key.lower()
            if low in ("host", "connection", "content-length",
                       "transfer-encoding", "expect", "keep-alive",
                       "proxy-connection", "te", "trailer", "upgrade"):
                continue
            lines.append("%s: %s" % (key, value))
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body)
        stream = sock.makefile("rb")
        try:
            head = b""
            while b"\r\n\r\n" not in head:
                byte = stream.read(1)
                if not byte:
                    break
                head += byte
            if not head:
                raise OSError("empty response from upstream")
            if b"\r\n\r\n" in head:
                h, rest = head.split(b"\r\n\r\n", 1)
                wfile.write(h + b"\r\n\r\n")
                if rest:
                    wfile.write(rest)
            else:
                wfile.write(head)
            wfile.flush()
            started = True
            while True:
                # read1(), not read(): read(n) waits until n bytes or EOF, which
                # would batch small SSE chunks into 64 KiB bursts; read1()
                # returns as soon as the upstream sends anything.
                data = stream.read1(65536)
                if not data:
                    break
                wfile.write(data)
                wfile.flush()
        finally:
            stream.close()
    except OSError as e:
        if not started:
            sock.close()
            raise UpstreamConnectError(str(e))
        log.warning("forward to %s:%d interrupted: %s", host, port, e)
    finally:
        sock.close()


def http_get_json(port, path, timeout=10.0, host="127.0.0.1"):
    """GET a JSON document from a local upstream; raises on failure."""
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        raw = response.read()
        if response.status != 200:
            raise OSError("HTTP %s" % response.status)
        return json.loads(raw.decode("utf-8"))
    finally:
        conn.close()
