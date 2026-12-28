#!/usr/bin/env python3
"""Offline tests for splash-proxy's own API-key and Host allow-list security."""
import dataclasses
import http.client
import json
import os
import sys
import threading
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from splash_proxy.config import SecurityConfig, load_config
from splash_proxy.registry import ModelRegistry
from splash_proxy.router import RouterServer
from splash_proxy.security import parse_host

ROUTER_PORT = 18326
KEY = "test-secret-key"


class FakeSupervisor:
    def status(self):
        return {"service": "splash-proxy", "active": None, "instances": []}

    def default_name(self):
        return None

    def ensure_active(self, name):  # pragma: no cover - local endpoints only
        raise AssertionError("upstream must not be called in security tests")


def request(method, path, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", ROUTER_PORT, timeout=10)
    conn.request(method, path, headers=dict(headers or {}))
    response = conn.getresponse()
    body = response.read()
    status = response.status
    conn.close()
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    return status, payload, body


with mock.patch.dict(os.environ, {"SPLASH_PROXY_API_KEY": ""}):
    base = load_config(os.path.join(ROOT, "config.example.json"))
config = dataclasses.replace(
    base,
    router=dataclasses.replace(base.router, port=ROUTER_PORT),
    security=SecurityConfig(api_key=KEY, api_key_env="", allowed_hosts=("example.test",)),
)
registry = ModelRegistry(config.instances)
router = RouterServer(("127.0.0.1", ROUTER_PORT), config, registry, FakeSupervisor())
threading.Thread(target=router.serve_forever, kwargs={"poll_interval": 0.1},
                 daemon=True).start()

try:
    good_bearer = {"Authorization": "Bearer " + KEY}
    good_xkey = {"x-api-key": KEY}

    # Host parsing and defaults
    assert parse_host("Example.COM:8011") == "example.com"
    assert parse_host("[::1]:8325") == "::1"
    for bad in ("bad host", "", "a/b", "[zz]"):
        try:
            parse_host(bad)
        except ValueError:
            pass
        else:
            raise AssertionError("expected invalid host: %r" % bad)

    # loopback Host is always allowed, but API key is required
    status, payload, _ = request("GET", "/v1/models")
    assert status == 401 and payload["error"]["code"] == "invalid_api_key", (status, payload)
    assert payload["error"]["type"] == "authentication_error"

    for headers in (good_bearer, good_xkey):
        status, payload, _ = request("GET", "/v1/models", headers)
        assert status == 200 and [m["id"] for m in payload["data"]] == ["example-a", "example-b"]

    # wrong / malformed / conflicting credentials are refused
    for headers in (
        {"Authorization": "Bearer wrong"},
        {"x-api-key": "wrong"},
        {"Authorization": "Basic " + KEY},
        {"x-api-key": KEY, "Authorization": "Bearer wrong"},
        {"x-api-key": "wrong", "Authorization": "Bearer " + KEY},
    ):
        status, _, _ = request("GET", "/v1/models", headers)
        assert status == 401, (headers, status)
    status, _, _ = request("GET", "/v1/models",
                           {"x-api-key": KEY, "Authorization": "Bearer " + KEY})
    assert status == 200

    # Host allow-list: configured public host works, unknown host is 403
    public_host = dict(good_bearer, Host="example.test:9999")
    status, _, _ = request("GET", "/v1/models", public_host)
    assert status == 200, status
    status, payload, _ = request("GET", "/v1/models",
                                 {"x-api-key": KEY, "Host": "evil.test"})
    assert status == 403 and payload["error"]["code"] == "forbidden", (status, payload)
    status, payload, _ = request("GET", "/v1/models", {"Host": "evil.test"})
    assert status == 403, status

    # /health and OPTIONS do not require the API key (still require an allowed Host)
    status, payload, _ = request("GET", "/health", {"Host": "example.test"})
    assert status == 200 and payload["status"] == "ok", (status, payload)
    status, _, _ = request("OPTIONS", "/v1/models", {"Host": "example.test"})
    assert status == 204, status

    # landing page requires auth; auth works with the public host
    status, _, _ = request("GET", "/", {"Host": "example.test"})
    assert status == 401, status
    status, _, body = request("GET", "/", public_host)
    assert status == 200 and b"splash-proxy" in body

    # API key can come from the configured environment variable
    with mock.patch.dict(os.environ, {"SPLASH_PROXY_API_KEY": "from-env"}):
        env_config = load_config(os.path.join(ROOT, "config.example.json"))
    assert env_config.security.api_key == "from-env"

    # per-instance bind_host is added to the Host allow-list for its frontend
    from splash_proxy.security import SecurityPolicy
    frontend_inst = dataclasses.replace(base.instances[0], port=18330,
                                        bind_host="127.0.0.2")
    frontend_cfg = dataclasses.replace(base,
                                       instances=(frontend_inst, *base.instances[1:]))
    frontend_policy = SecurityPolicy.from_config(frontend_cfg)
    assert "127.0.0.2" in frontend_policy.allowed_hosts

    # CLI run overrides: --api-key and --allowed-host are additive/applied in memory
    from argparse import Namespace
    from splash_proxy.cli import _apply_run_overrides
    overridden = _apply_run_overrides(base, Namespace(api_key="cli-key",
                                                       allowed_host=["cli.test"]))
    assert overridden.security.api_key == "cli-key"
    assert "cli.test" in overridden.security.allowed_hosts

    print("OK: all security smoke assertions passed")
finally:
    router.shutdown()
    router.server_close()
