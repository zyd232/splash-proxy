#!/usr/bin/env python3
"""Offline smoke test for the modular OpenAI router.

Uses config.example.json, a fake Splash HTTP upstream and a fake supervisor, so
no real model or Splash process is started. Covers generic endpoint passthrough,
model aliases, SSE, admin API, errors and local pages.
"""
import dataclasses
import http.client
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import quote

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from splash_proxy.config import load_config
from splash_proxy.registry import ModelRegistry
from splash_proxy.router import RouterServer
from splash_proxy.supervisor import InstanceDisabled, UnknownInstance

UPSTREAM_PORT = 18320
ROUTER_PORT = 18325

loaded_config = load_config(os.path.join(ROOT, "config.example.json"))
config = dataclasses.replace(
    loaded_config,
    router=dataclasses.replace(loaded_config.router, port=ROUTER_PORT),
)
registry = ModelRegistry(config.instances)
A, B = config.instances[0], config.instances[1]
A_ID, B_ID = A.model_id, B.model_id
A_UP, B_UP = A.upstream_model, B.upstream_model
A_ALIAS = next(x for x in (A.upstream_model, *A.served_model_names, *A.aliases) if x != A_ID)
B_ALIAS = next(x for x in (B.upstream_model, *B.served_model_names, *B.aliases) if x != B_ID)

calls = []
actions = []
RECORDS = []


class FakeSupervisor:
    def __init__(self):
        self.active = None
        self.disabled = set()
        self.fail_start = None

    def ensure_active(self, name):
        calls.append(name)
        if name in self.disabled:
            raise InstanceDisabled("instance %r is stopped" % name)
        self.active = name
        return SimpleNamespace(port=UPSTREAM_PORT, inst=config.by_name[name])

    def default_name(self):
        if self.active is not None:
            return self.active
        return A.name

    def start_instance(self, name):
        if name not in config.by_name:
            raise UnknownInstance("unknown instance: %r" % name)
        if self.fail_start == name:
            raise RuntimeError("boom")
        actions.append(("start", name))
        self.disabled.discard(name)
        self.active = name
        return self.instance_status(name)

    def stop_instance(self, name):
        if name not in config.by_name:
            raise UnknownInstance("unknown instance: %r" % name)
        actions.append(("stop", name))
        self.disabled.add(name)
        if self.active == name:
            self.active = None
        return self.instance_status(name)

    def restart_instance(self, name):
        if name not in config.by_name:
            raise UnknownInstance("unknown instance: %r" % name)
        actions.append(("restart", name))
        self.disabled.discard(name)
        self.active = name
        return self.instance_status(name)

    def instance_status(self, name):
        inst = config.by_name[name]
        return {"name": name, "model_id": inst.model_id,
                "enabled": name not in self.disabled,
                "state": "stopped" if name in self.disabled else "running",
                "alive": name not in self.disabled}

    def status(self):
        return {"service": "splash-proxy", "active": self.active,
                "instances": [self.instance_status(i.name) for i in config.instances]}


class FakeSplash(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _json(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/v1/models":
            self._json(200, {"object": "list", "data": [
                {"id": A_ID, "object": "model", "context_length": 1048576,
                 "vision": True, "reasoning": {"thinks": True}},
                {"id": B_ID, "object": "model", "context_length": 131072},
            ]})
        elif self.path.startswith("/v1/responses/"):
            self._json(200, {"id": "resp_1", "object": "response", "path": self.path})
        else:
            self._json(200, {"path": self.path, "method": "GET"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            body = json.loads(raw.decode()) if raw else None
        except ValueError:
            body = {"raw": raw.decode("utf-8", "replace")}
        RECORDS.append({"path": self.path, "headers": dict(self.headers.items()),
                        "body": body})
        model = body.get("model") if isinstance(body, dict) else None
        if isinstance(body, dict) and body.get("stream") and body.get("delay_first"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()

            def chunked(payload):
                return ("%x\r\n" % len(payload)).encode() + payload + b"\r\n"

            event = ("data: " + json.dumps({
                "id": "chunk_1", "object": "chat.completion.chunk", "model": model,
                "choices": [{"index": 0, "delta": {"content": "a"},
                             "finish_reason": None}],
            }) + "\n\n").encode()
            self.wfile.write(chunked(event))
            self.wfile.flush()
            time.sleep(0.3)
            done = b"data: [DONE]\n\n"
            self.wfile.write(chunked(done) + b"0\r\n\r\n")
            self.wfile.flush()
            time.sleep(0.2)
            return
        if isinstance(body, dict) and body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            event = ("data: " + json.dumps({
                "id": "chunk_1", "object": "chat.completion.chunk", "model": model,
                "choices": [{"index": 0, "delta": {"content": "hi"},
                             "finish_reason": None}],
            }) + "\n\n").encode()
            done = b"data: [DONE]\n\n"
            for chunk in (event, done):
                self.wfile.write(("%x\r\n" % len(chunk)).encode() + chunk + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            return
        if self.path.endswith("/embeddings"):
            self._json(200, {"object": "list", "model": model,
                             "data": [{"embedding": [0.1, 0.2]}],
                             "received": body})
            return
        if self.path.endswith("/responses"):
            self._json(200, {"id": "resp_1", "object": "response", "model": model,
                             "echo": body})
            return
        self._json(200, {"id": "chatcmpl-1", "object": "chat.completion",
                         "model": model, "echo": body,
                         "choices": [{"index": 0,
                                      "message": {"role": "assistant", "content": "hi"},
                                      "finish_reason": "stop"}]})


def request(method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", ROUTER_PORT, timeout=15)
    payload = None
    hdrs = dict(headers or {})
    if body is not None:
        if isinstance(body, (dict, list)):
            payload = json.dumps(body).encode()
            hdrs.setdefault("Content-Type", "application/json")
        else:
            payload = body
    conn.request(method, path, body=payload, headers=hdrs)
    response = conn.getresponse()
    data = response.read()
    status = response.status
    resp_headers = dict(response.getheaders())
    conn.close()
    return status, resp_headers, data


upstream = ThreadingHTTPServer(("127.0.0.1", UPSTREAM_PORT), FakeSplash)
upstream.daemon_threads = True
threading.Thread(target=upstream.serve_forever, daemon=True).start()
supervisor = FakeSupervisor()
router = RouterServer(("127.0.0.1", ROUTER_PORT), config, registry, supervisor)
threading.Thread(target=router.serve_forever, kwargs={"poll_interval": 0.1},
                 daemon=True).start()

try:
    # relative state_file resolves against the config.json directory
    assert config.proxy.state_file == os.path.normpath(os.path.join(ROOT, "state", "active"))
    assert config.source_path == os.path.join(ROOT, "config.example.json")

    # model list, both with and without /v1, never activates a process
    n_calls = len(calls)
    status, _, data = request("GET", "/v1/models")
    assert status == 200, status
    models = json.loads(data)
    assert [m["id"] for m in models["data"]] == [A_ID, B_ID], models
    assert any(m.get("context_length") for m in models["data"]) is False
    status2, _, data2 = request("GET", "/models")
    assert status2 == 200 and json.loads(data2) == models
    assert len(calls) == n_calls, "listing models must not activate anything"

    status, _, data = request("GET", "/v1/models/" + quote(A_ID, safe=""))
    assert status == 200 and json.loads(data)["id"] == A_ID
    status, _, data = request("GET", "/models/" + quote(B_UP, safe=""))
    assert status == 200 and json.loads(data)["id"] == B_ID
    status, _, data = request("GET", "/v1/models/" + quote(B_ALIAS, safe=""))
    assert status == 200 and json.loads(data)["id"] == B_ID

    # chat by alias: all OpenAI fields and extra custom params pass through
    auth = {"Authorization": "Bearer test-token"}
    payload = {"model": B_ALIAS, "messages": [{"role": "user", "content": "hi"}],
               "temperature": 0.25, "reasoning_effort": "none",
               "max_tokens": 32, "custom_field": {"x": [1, 2]}}
    status, _, data = request("POST", "/v1/chat/completions", payload, auth)
    assert status == 200, (status, data)
    assert json.loads(data)["model"] == B.response_model
    assert calls[-1] == B.name
    rec = RECORDS[-1]
    assert rec["path"] == "/v1/chat/completions"
    assert rec["body"] == dict(payload, model=B.response_model), rec["body"]
    assert rec["headers"].get("Authorization") == "Bearer test-token"
    assert rec["headers"].get("Host") == "127.0.0.1:%d" % UPSTREAM_PORT

    # missing /v1 prefix, upstream alias rewrite, query string preserved
    status, _, data = request("POST", "/chat/completions?trace=1", {
        "model": A_UP, "messages": [{"role": "user", "content": "hi"}]})
    assert status == 200, (status, data)
    assert calls[-1] == A.name
    assert json.loads(data)["model"] == A.response_model
    rec = RECORDS[-1]
    assert rec["path"] == "/v1/chat/completions?trace=1"
    assert rec["body"]["model"] == A.response_model

    # generic future/other OpenAI endpoints are not whitelisted away
    for endpoint, extra in ((("/v1/embeddings"), {"input": "hello", "encoding_format": "float"}),
                            (("/v1/responses"), {"input": "hello", "max_output_tokens": 8}),
                            (("/v1/audio/transcriptions"), {"file": "ignored-by-fake",
                                                            "language": "zh"})):
        status, _, data = request("POST", endpoint, dict({"model": A_ALIAS}, **extra))
        assert status == 200, (endpoint, status, data)
        rec = RECORDS[-1]
        assert rec["path"] == endpoint
        assert rec["body"]["model"] == A.response_model
        for key, value in extra.items():
            assert rec["body"][key] == value, (endpoint, key)
        assert calls[-1] == A.name

    # Splash's non-/v1 endpoints keep their path
    status, _, data = request("POST", "/tokenize", {"model": A_ID, "text": "hello",
                                                    "add_special_tokens": True})
    assert status == 200, (status, data)
    assert RECORDS[-1]["path"] == "/tokenize"
    assert RECORDS[-1]["body"]["add_special_tokens"] is True

    # streaming SSE through the router; alias matched case-insensitively
    status, headers, data = request("POST", "/v1/chat/completions",
                                    {"model": B_ALIAS.upper(),
                                     "messages": [{"role": "user", "content": "hi"}],
                                     "stream": True})
    assert status == 200, (status, data)
    assert headers.get("Content-Type") == "text/event-stream"
    assert b"chat.completion.chunk" in data and b"data: [DONE]" in data
    assert calls[-1] == B.name
    assert RECORDS[-1]["body"]["stream"] is True
    assert RECORDS[-1]["body"]["model"] == B.response_model

    # no-model endpoints go to the currently active/default instance
    supervisor.active = B.name
    status, _, data = request("POST", "/v1/memory/release", {"foo": "bar"})
    assert status == 200, (status, data)
    assert calls[-1] == B.name and RECORDS[-1]["body"] == {"foo": "bar"}
    status, _, data = request("GET", "/v1/responses/resp_1")
    assert status == 200 and json.loads(data)["path"] == "/v1/responses/resp_1"
    supervisor.active = None

    # streaming must arrive incrementally: the proxy must not buffer small SSE
    # chunks until 64 KiB or until the upstream closes (read vs read1 bug)
    conn = http.client.HTTPConnection("127.0.0.1", ROUTER_PORT, timeout=10)
    conn.request("POST", "/v1/chat/completions",
                 body=json.dumps({"model": A_ID, "messages": [],
                                  "stream": True, "delay_first": True}).encode(),
                 headers={"Content-Type": "application/json"})
    response = conn.getresponse()
    t_start = time.time()
    first_line = response.readline()
    t_first = time.time() - t_start
    assert first_line.startswith(b"data:"), first_line
    assert t_first < 0.25, "first SSE chunk took %.2fs (proxy is buffering)" % t_first
    while response.readline():
        pass
    conn.close()

    # metadata cached from an active/ready instance is included
    registry.cache_from_models_payload(A, {
        "data": [{"id": A_ID, "context_length": 1048576, "vision": True,
                  "reasoning": {"thinks": True}}]})
    status, _, data = request("GET", "/v1/models")
    first = json.loads(data)["data"][0]
    assert first["context_length"] == 1048576 and first["vision"] is True

    # OpenAI error envelopes
    status, _, data = request("POST", "/v1/chat/completions",
                              {"model": "unknown-model", "messages": []})
    assert status == 404 and json.loads(data)["error"]["code"] == "model_not_found"
    status, _, data = request("POST", "/v1/chat/completions", {"messages": []})
    assert status == 400 and json.loads(data)["error"]["code"] == "missing_model"
    status, _, data = request("POST", "/v1/chat/completions", b"not json",
                              {"Content-Type": "application/json"})
    assert status == 400 and json.loads(data)["error"]["code"] == "invalid_json"
    status, _, data = request("POST", "/v1/chat/completions",
                              {"model": "  ", "messages": []})
    assert status == 400 and json.loads(data)["error"]["code"] == "invalid_model"

    # explicitly stopped instance -> model_disabled, and admin can start it again
    status, _, data = request("POST", "/admin/instances/%s/stop" % quote(B.name, safe=""))
    assert status == 200 and json.loads(data)["ok"] is True
    assert actions[-1] == ("stop", B.name)
    status, _, data = request("POST", "/v1/chat/completions",
                              {"model": B_ID, "messages": []})
    assert status == 503 and json.loads(data)["error"]["code"] == "model_disabled"
    status, _, data = request("POST", "/admin/instances/%s/start" % quote(B.name, safe=""))
    assert status == 200 and actions[-1] == ("start", B.name)
    status, _, data = request("POST", "/admin/instances/%s/restart" % quote(B.name, safe=""))
    assert status == 200 and actions[-1] == ("restart", B.name)
    status, _, data = request("GET", "/admin/instances")
    assert status == 200 and "instances" in json.loads(data)
    status, _, data = request("POST", "/admin/instances/nope/start")
    assert status == 404 and json.loads(data)["error"]["code"] == "instance_not_found"

    # local endpoints
    status, _, data = request("GET", "/health")
    assert status == 200 and json.loads(data)["status"] == "ok"
    status, _, data = request("GET", "/status")
    assert status == 200 and json.loads(data)["service"] == "splash-proxy"
    status, headers, data = request("GET", "/", headers={"Accept": "text/html"})
    assert status == 200 and "text/html" in headers.get("Content-Type", "")
    assert b"splash-proxy" in data and b"v1/models" in data
    status, _, data = request("GET", "/", headers={"Accept": "application/json"})
    assert status == 200 and json.loads(data)["endpoint"] == "/v1"
    status, _, _ = request("OPTIONS", "/v1/chat/completions")
    assert status == 204

    print("OK: all router smoke assertions passed (%d upstream requests)" % len(RECORDS))
finally:
    router.shutdown()
    router.server_close()
    upstream.shutdown()
    upstream.server_close()
