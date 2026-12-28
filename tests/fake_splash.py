#!/usr/bin/env python3
"""Minimal fake Splash engine used by tests. Accepts `serve --port ...`."""
import json
import signal
import socketserver
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def flag_values(argv, flag):
    return [argv[i + 1] for i, tok in enumerate(argv[:-1]) if tok == flag]


def main():
    argv = sys.argv[1:]
    if argv and argv[0] == "serve":
        argv = argv[1:]
    ports = flag_values(argv, "--port")
    if not ports:
        print("fake_splash: --port is required", file=sys.stderr)
        return 2
    port = int(ports[-1])
    served = flag_values(argv, "--served-model-name") or ["fake-model"]
    upstream = (flag_values(argv, "--model") or ["local/fake"])[-1]

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def _json(self, code, payload):
            raw = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/v1/models":
                names = list(dict.fromkeys([served[0], upstream, *served]))
                self._json(200, {"object": "list", "data": [
                    {"id": n, "object": "model", "context_length": 8192,
                     "vision": False}
                    for n in names
                ]})
                return
            self._json(200, {"path": self.path, "served": served[0]})

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            try:
                body = json.loads(raw.decode()) if raw else None
            except ValueError:
                body = None
            model = body.get("model") if isinstance(body, dict) else served[0]
            if isinstance(body, dict) and body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "close")
                self.end_headers()
                event = ("data: " + json.dumps({
                    "id": "chunk_1", "object": "chat.completion.chunk",
                    "model": model,
                    "choices": [{"index": 0, "delta": {"content": "hi"},
                                 "finish_reason": None}]}) + "\n\n").encode()
                done = b"data: [DONE]\n\n"
                for chunk in (event, done):
                    self.wfile.write(("%x\r\n" % len(chunk)).encode() + chunk + b"\r\n")
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
                return
            self._json(200, {"id": "chatcmpl-fake", "object": "chat.completion",
                             "model": model, "echo": body,
                             "choices": [{"index": 0,
                                          "message": {"role": "assistant", "content": "hi"},
                                          "finish_reason": "stop"}]})

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

        def server_bind(self):
            socketserver.TCPServer.server_bind(self)
            host, bound_port = self.server_address[:2]
            self.server_name = host
            self.server_port = bound_port

    server = Server(("127.0.0.1", port), Handler)

    def stop(*_args):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print("fake_splash ready on %d model=%s served=%s" % (port, upstream, served),
          flush=True)
    server.serve_forever()
    server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
