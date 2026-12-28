#!/usr/bin/env python3
"""Integration test for optional per-instance direct frontends.

Verifies instances[].bind_host is honored, the shared SecurityPolicy applies,
and requests on a direct port still go through the Supervisor.
"""
import http.client
import json
import os
import shutil
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from splash_proxy.app import Application
from splash_proxy.config import load_config

FAKE_ENGINE = os.path.join(HERE, "fake_splash.py")
RUNTIME_ROOT = os.path.join(HERE, ".tmp")


class FrontendTest(unittest.TestCase):
    def setUp(self):
        if os.name != "posix":
            self.skipTest("frontend bind_host test runs on POSIX")
        os.makedirs(RUNTIME_ROOT, exist_ok=True)
        self.runtime = os.path.join(RUNTIME_ROOT, "frontends-%d" % os.getpid())
        shutil.rmtree(self.runtime, ignore_errors=True)
        os.makedirs(self.runtime)
        self.config_path = os.path.join(self.runtime, "config.json")
        config = {
            "engine": {
                "path": sys.executable,
                "base_args": [FAKE_ENGINE, "serve"],
                "env": {"SPLASH_DATA_DIR": os.path.join(self.runtime, "data")},
                "health": {"path": "/v1/models", "timeout_s": 15},
            },
            "proxy": {
                "bind_host": "0.0.0.0",
                "state_file": "state/state.json",
                "logs_dir": "logs",
            },
            "security": {"api_key": "front-key", "api_key_env": ""},
            "policy": {"max_live_instances": 1, "start_initial": False,
                       "auto_restart": True, "stop_grace_s": 2},
            "router": {"enabled": False, "host": "127.0.0.1", "port": 18495,
                       "max_request_bytes": 1024 * 1024},
            "instances": [
                {"name": "model-a", "port": 18490, "bind_host": "127.0.0.1",
                 "upstream_port": 18491, "priority": 100,
                 "args": ["--model", "local/Model-A",
                          "--served-model-name", "Model-A",
                          "--announce-served-name"]},
                {"name": "model-b", "port": 18492, "upstream_port": 18493,
                 "priority": 90,
                 "args": ["--model", "local/Model-B",
                          "--served-model-name", "Model-B",
                          "--announce-served-name"]},
            ],
        }
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(config, f)
        self.config = load_config(self.config_path)
        self.app = Application(self.config)
        self.app._started = False
        self.app.start()

    def tearDown(self):
        if hasattr(self, "app"):
            self.app.stop()
        if hasattr(self, "runtime"):
            shutil.rmtree(self.runtime, ignore_errors=True)

    def _request(self, host, port, method, path, headers=None):
        conn = http.client.HTTPConnection(host, port, timeout=20)
        conn.request(method, path, headers=dict(headers or {}))
        response = conn.getresponse()
        data = response.read()
        status = response.status
        conn.close()
        try:
            payload = json.loads(data)
        except ValueError:
            payload = None
        return status, payload

    def test_bind_host_override_security_and_supervisor(self):
        # instance A overrides proxy.bind_host (0.0.0.0) to 127.0.0.1;
        # instance B uses the global proxy.bind_host default (0.0.0.0).
        addresses = {server.server_address[1]: server.server_address[0]
                     for server in self.app._servers}
        self.assertEqual(addresses[18490], "127.0.0.1")
        self.assertEqual(addresses[18492], "0.0.0.0")
        # requiring auth and Host allow-list on the override listener
        status, _ = self._request("127.0.0.1", 18490, "GET", "/v1/models")
        self.assertEqual(status, 401)
        status, _ = self._request("127.0.0.1", 18490, "GET", "/v1/models",
                                  {"x-api-key": "front-key", "Host": "evil.test"})
        self.assertEqual(status, 403)
        # valid request triggers Supervisor.ensure_active and forwards to fake Splash
        status, payload = self._request("127.0.0.1", 18490, "GET", "/v1/models",
                                        {"x-api-key": "front-key"})
        self.assertEqual(status, 200, payload)
        ids = [m["id"] for m in payload["data"]]
        self.assertIn("Model-A", ids)
        status = self.app.supervisor.status()
        self.assertEqual(status["active"], "model-a")
        self.assertEqual(status["running"][0]["bind_host"], "127.0.0.1")
        # instance B uses the global proxy.bind_host default (0.0.0.0:18492)
        status, _ = self._request("127.0.0.1", 18492, "GET", "/v1/models",
                                  {"x-api-key": "front-key"})
        self.assertEqual(status, 200)
        status = self.app.supervisor.status()
        self.assertEqual(status["running"][0]["bind_host"], "0.0.0.0")


if __name__ == "__main__":
    unittest.main(verbosity=2)
