#!/usr/bin/env python3
"""Process-lifecycle test for splash-proxy's Supervisor.

Spawns the fake Splash engine (tests/fake_splash.py) as real subprocesses and
verifies start, capacity/LRU eviction, stop/start, restart, watchdog respawn,
state persistence and shutdown. Uses only files under tests/.tmp.
"""
import json
import os
import shutil
import signal
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from splash_proxy.config import load_config, validate_runtime
from splash_proxy.http import http_get_json
from splash_proxy.registry import ModelRegistry
from splash_proxy.supervisor import (ActivationError, InstanceDisabled, Supervisor)

FAKE_ENGINE = os.path.join(HERE, "fake_splash.py")
RUNTIME_ROOT = os.path.join(HERE, ".tmp")


def wait_until(predicate, timeout=10.0, interval=0.1):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class SupervisorTest(unittest.TestCase):
    def setUp(self):
        if os.name != "posix":
            self.skipTest("process-group lifecycle test runs on POSIX")
        os.makedirs(RUNTIME_ROOT, exist_ok=True)
        self.runtime = os.path.join(RUNTIME_ROOT, "supervisor-%d" % os.getpid())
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
                "bind_host": "127.0.0.1",
                "state_file": "state/state.json",
                "logs_dir": "logs",
            },
            "policy": {
                "max_live_instances": 2,
                "start_initial": True,
                "auto_restart": True,
                "stop_grace_s": 2,
            },
            "router": {"enabled": True, "host": "127.0.0.1", "port": 18465,
                       "max_request_bytes": 1024 * 1024},
            "instances": [
                {"name": "model-a", "port": 18460, "upstream_port": 18470,
                 "bind_host": "127.0.0.1", "priority": 300,
                 "args": ["--model", "local/Model-A",
                          "--served-model-name", "Model-A",
                          "--announce-served-name"]},
                {"name": "model-b", "port": 18461, "upstream_port": 18471,
                 "priority": 200,
                 "args": ["--model", "local/Model-B",
                          "--served-model-name", "Model-B",
                          "--announce-served-name"]},
                {"name": "model-c", "port": 18462, "upstream_port": 18472,
                 "priority": 100,
                 "args": ["--model", "local/Model-C",
                          "--served-model-name", "Model-C",
                          "--announce-served-name"]},
            ],
        }
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(config, f)
        self.config = load_config(self.config_path)
        validate_runtime(self.config)
        self.registry = ModelRegistry(self.config.instances)
        self.supervisors = []
        self.assertEqual(self.config.instances[0].bind_host, "127.0.0.1")
        self.assertIsNone(self.config.instances[1].bind_host)

    def tearDown(self):
        for supervisor in self.supervisors:
            try:
                supervisor.shutdown()
            except Exception:
                pass
        shutil.rmtree(self.runtime, ignore_errors=True)

    def make_supervisor(self, with_metadata=True):
        def on_ready(inst, port):
            if with_metadata:
                payload = http_get_json(port, "/v1/models", timeout=3)
                self.registry.cache_from_models_payload(inst, payload)
        sup = Supervisor(self.config, self.registry, on_ready=on_ready)
        self.supervisors.append(sup)
        return sup

    def pids(self, sup):
        return {i["name"]: i["pid"] for i in sup.status()["instances"] if i["alive"]}

    def test_lifecycle_capacity_watchdog_and_state(self):
        sup = self.make_supervisor()
        A, B, C = [i.name for i in self.config.instances]

        sup.start_initial()
        self.assertEqual(self.pids(sup), {A: self.pids(sup)[A]})
        self.assertEqual(sup.status()["active"], A)
        self.assertEqual(
            self.registry.cached_metadata(self.config.by_name[A].model_id)["context_length"], 8192)

        # max_live_instances=2: B joins A without evicting it
        sup.ensure_active(B)
        self.assertEqual(set(self.pids(sup)), {A, B})
        sup.ensure_active(A)          # touch A; B is now LRU
        sup.ensure_active(C)          # must evict B
        self.assertEqual(set(self.pids(sup)), {A, C})
        states = {i["name"]: i["state"] for i in sup.status()["instances"]}
        self.assertEqual(states[B], "idle")
        self.assertEqual(sup.status()["active"], C)
        self.assertEqual(
            self.registry.cached_metadata(self.config.by_name[B].model_id)["context_length"], 8192)

        # requesting the evicted instance evicts A (LRU) and starts B
        pid_a_before = self.pids(sup)[A]
        sup.ensure_active(B)
        self.assertEqual(set(self.pids(sup)), {B, C})
        self.assertTrue(wait_until(lambda: not _pid_alive(pid_a_before)))
        self.assertEqual(sup.instance_status(A)["state"], "idle")
        self.assertNotIn(A, self.pids(sup))

        # explicit stop disables until start; restart gets a fresh pid
        sup.stop_instance(C)
        self.assertEqual(set(self.pids(sup)), {B})
        with self.assertRaises(InstanceDisabled):
            sup.ensure_active(C)
        sup.start_instance(C)
        self.assertEqual(set(self.pids(sup)), {B, C})
        pid_b = self.pids(sup)[B]
        sup.restart_instance(B)
        self.assertNotEqual(self.pids(sup)[B], pid_b)
        self.assertIsNone(sup._running[B].proc.poll())

        # watchdog respawns a killed resident without evicting C
        pid_c = self.pids(sup)[C]
        os.kill(pid_c, signal.SIGKILL)
        self.assertTrue(wait_until(lambda: sup._running[C].proc.poll() is not None))
        sup.maintain()
        self.assertTrue(wait_until(lambda: C in self.pids(sup)))
        self.assertNotEqual(self.pids(sup)[C], pid_c)
        self.assertIn(B, self.pids(sup))

        # disable one and check state persistence + shutdown cleanup
        sup.stop_instance(C)
        with open(self.config.proxy.state_file, encoding="utf-8") as f:
            state = json.load(f)
        self.assertEqual(state["disabled"], [C])
        self.assertIn(B, state["recent"])

        running = self.pids(sup)
        sup.shutdown()
        self.assertTrue(wait_until(lambda: self.pids(sup) == {}))
        for pid in running.values():
            self.assertTrue(wait_until(lambda pid=pid: not _pid_alive(pid)))

        sup2 = self.make_supervisor(with_metadata=False)
        self.assertIn(C, sup2._disabled)
        sup2.start_initial()
        self.assertEqual(set(self.pids(sup2)), {B})
        with self.assertRaises(InstanceDisabled):
            sup2.ensure_active(C)
        pid_b2 = self.pids(sup2)[B]
        sup2.shutdown()
        self.assertTrue(wait_until(lambda: self.pids(sup2) == {}))
        self.assertTrue(wait_until(lambda: not _pid_alive(pid_b2)))


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


if __name__ == "__main__":
    unittest.main(verbosity=2)
