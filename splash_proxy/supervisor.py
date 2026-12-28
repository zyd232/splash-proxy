"""Splash process supervisor: spawn, stop, evict, watch, and persist state."""
import http.client
import json
import logging
import os
import signal
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Dict, Optional, Set

log = logging.getLogger(__name__)


class SupervisorError(Exception):
    pass


class UnknownInstance(SupervisorError):
    pass


class InstanceDisabled(SupervisorError):
    pass


class ActivationError(SupervisorError):
    pass


class StateStore:
    """JSON state file with a legacy fallback for the old plain-text active file.

    {"recent": ["most-recent", ...], "disabled": ["explicitly-stopped", ...]}
    """

    def __init__(self, path):
        self.path = path

    def read(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = f.read().strip()
        except OSError:
            return [], []
        if not raw:
            return [], []
        if raw.startswith("{"):
            try:
                data = json.loads(raw)
            except ValueError:
                return [], []
            recent = [x for x in (data.get("recent") or []) if isinstance(x, str)]
            disabled = [x for x in (data.get("disabled") or []) if isinstance(x, str)]
            return recent, disabled
        # legacy plain-text state/active contained a single instance name
        return [raw], []

    def write(self, recent, disabled):
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        payload = {"recent": list(recent), "disabled": sorted(set(disabled))}
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, self.path)


@dataclass
class RunningProcess:
    inst: object
    proc: subprocess.Popen
    port: int
    started_at: float


class Supervisor:
    """Owns every Splash process for one config.

    Up to policy.max_live_instances processes are kept resident. When a new
    instance is requested and the cap is reached, the least-recently-used
    resident is stopped. Explicitly stopped instances stay disabled until
    start_instance() is called.
    """

    def __init__(self, config, registry, on_ready=None):
        self.config = config
        self.registry = registry
        self._on_ready = on_ready
        self._lock = threading.RLock()
        self._running: Dict[str, RunningProcess] = {}
        self._should_run: Set[str] = set()
        self._disabled: Set[str] = set()
        self._last_used: Dict[str, int] = {}
        self._retry_at: Dict[str, float] = {}
        self._counter = 0
        self._stopping = False
        self._state = StateStore(config.proxy.state_file)
        known = set(config.by_name)
        recent, disabled = self._state.read()
        for name in reversed(recent):
            if name in known and name not in self._last_used:
                self._counter += 1
                self._last_used[name] = self._counter
        self._disabled = {name for name in disabled if name in known}
        self._persisted = (tuple(self._recent_locked()), tuple(sorted(self._disabled)))

    # ------------------------------------------------------------ state helpers
    def _recent_locked(self):
        names = [n for n in self._last_used if n in self.config.by_name]
        names.sort(key=lambda n: (-self._last_used[n], self.config.by_name[n].order))
        return names

    def _persist(self):
        recent = self._recent_locked()
        disabled = sorted(self._disabled)
        key = (tuple(recent), tuple(disabled))
        if key == self._persisted:
            return
        try:
            self._state.write(recent, disabled)
        except OSError as e:
            log.error("cannot write state %s: %s", self.config.proxy.state_file, e)
            return
        self._persisted = key

    def _touch(self, name):
        self._counter += 1
        self._last_used[name] = self._counter

    def _check_name(self, name):
        inst = self.config.by_name.get(name)
        if inst is None:
            raise UnknownInstance("unknown instance: %r" % (name,))
        return inst

    def _initial_name(self):
        for name in self._recent_locked():
            if name not in self._disabled:
                return name
        candidates = [i for i in self.config.instances if i.name not in self._disabled]
        if not candidates:
            return None
        return max(candidates, key=lambda i: (i.priority, -i.order)).name

    # ------------------------------------------------------------ process helpers
    def _pick_upstream_port(self, inst):
        if inst.upstream_port is not None:
            for other_name, other in self._running.items():
                if other_name != inst.name and other.port == inst.upstream_port:
                    raise ActivationError("upstream_port %d is already used by %s"
                                          % (inst.upstream_port, other_name))
            return inst.upstream_port
        used = {entry.port for entry in self._running.values()}
        used.update(i.port for i in self.config.instances if i.port is not None)
        used.add(self.config.router.port)
        for _ in range(20):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            except OSError:
                continue
            finally:
                sock.close()
            if port not in used:
                return port
        raise ActivationError("cannot allocate an upstream port")

    def _command(self, inst, port):
        return ([self.config.engine.path]
                + list(self.config.engine.base_args)
                + list(inst.args)
                + ["--port", str(port), "--host", "127.0.0.1"])

    def _is_ready(self, port, health_path):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
        try:
            conn.request("GET", health_path)
            response = conn.getresponse()
            response.read()
            return response.status == 200
        finally:
            conn.close()

    def _wait_ready(self, entry):
        inst = entry.inst
        deadline = time.time() + inst.health.timeout_s
        while time.time() < deadline:
            if self._stopping:
                raise ActivationError("splash-proxy is stopping")
            code = entry.proc.poll()
            if code is not None:
                raise ActivationError("%s exited during load (code=%s)" % (inst.name, code))
            try:
                if self._is_ready(entry.port, inst.health.path):
                    return
            except OSError:
                pass
            time.sleep(0.25)
        raise ActivationError("%s not ready within %ss"
                              % (inst.name, inst.health.timeout_s))

    def _kill_entry(self, entry):
        proc = entry.proc
        if proc is None:
            return
        if proc.poll() is None:
            self._signal(proc, signal.SIGTERM)
            deadline = time.time() + self.config.policy.stop_grace_s
            while time.time() < deadline and proc.poll() is None:
                time.sleep(0.1)
            if proc.poll() is None:
                self._hard_kill(proc)
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        log.info("stopped instance %s pid=%s", entry.inst.name, proc.pid)

    def _signal(self, proc, sig):
        if os.name == "posix":
            try:
                os.killpg(os.getpgid(proc.pid), sig)
                return
            except OSError:
                pass
        try:
            proc.send_signal(sig)
        except OSError:
            pass

    def _hard_kill(self, proc):
        if os.name == "posix":
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                return
            except OSError:
                pass
        try:
            proc.kill()
        except OSError:
            pass

    def _spawn_locked(self, inst):
        old = self._running.pop(inst.name, None)
        if old is not None and old.proc.poll() is None:
            self._kill_entry(old)
        port = self._pick_upstream_port(inst)
        env = os.environ.copy()
        env.update(inst.env)
        os.makedirs(self.config.proxy.logs_dir, exist_ok=True)
        log_path = os.path.join(self.config.proxy.logs_dir, inst.name + ".log")
        cmd = self._command(inst, port)
        try:
            log_file = open(log_path, "ab")
        except OSError as e:
            raise ActivationError("cannot open log %s: %s" % (log_path, e))
        try:
            proc = subprocess.Popen(cmd, cwd=self.config.base_dir, env=env,
                                    stdout=log_file, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        except OSError as e:
            raise ActivationError("failed to spawn %s: %s" % (inst.name, e))
        finally:
            log_file.close()
        entry = RunningProcess(inst=inst, proc=proc, port=port, started_at=time.time())
        self._running[inst.name] = entry
        log.info("spawned instance %s pid=%s upstream_port=%d", inst.name, proc.pid, port)
        try:
            self._wait_ready(entry)
            if self._on_ready is not None:
                try:
                    self._on_ready(inst, port)
                except Exception as e:
                    log.warning("post-ready callback for %s failed: %s", inst.name, e)
            log.info("instance %s ready", inst.name)
            self._retry_at.pop(inst.name, None)
            return entry
        except Exception as e:
            self._running.pop(inst.name, None)
            self._kill_entry(entry)
            if isinstance(e, ActivationError):
                raise
            raise ActivationError("instance %s failed to become ready: %s" % (inst.name, e))

    # ------------------------------------------------------------ lifecycle API
    def start_initial(self):
        with self._lock:
            name = self._initial_name()
            if name is None:
                log.warning("no enabled Splash instances configured")
                return None
            log.info("starting initial instance %s", name)
            return self.ensure_active(name)

    def default_name(self):
        """Most recently resident/enabled name, else the configured default."""
        with self._lock:
            return self._initial_name()

    def ensure_active(self, name):
        with self._lock:
            if name not in self.config.by_name:
                raise UnknownInstance("unknown instance: %r" % (name,))
            if name in self._disabled:
                raise InstanceDisabled("instance %r is stopped" % (name,))
            if self._stopping:
                raise ActivationError("splash-proxy is stopping")
            was_resident = name in self._should_run
            if not was_resident:
                while len(self._should_run) >= self.config.policy.max_live_instances:
                    candidates = [n for n in self._should_run if n != name]
                    if not candidates:
                        break
                    victim = min(
                        candidates,
                        key=lambda n: (self._last_used.get(n, 0),
                                       self.config.by_name[n].priority))
                    log.info("max_live_instances=%d reached; evicting %s (LRU)",
                             self.config.policy.max_live_instances, victim)
                    self._drop_locked(victim)
                self._should_run.add(name)
            try:
                entry = self._running.get(name)
                if entry is None or entry.proc.poll() is not None:
                    entry = self._spawn_locked(self.config.by_name[name])
                self._touch(name)
                self._persist()
                return entry
            except Exception:
                if not was_resident:
                    self._should_run.discard(name)
                    self._persist()
                raise

    def _drop_locked(self, name):
        entry = self._running.pop(name, None)
        if entry is not None:
            self._kill_entry(entry)
        self._should_run.discard(name)

    def stop_instance(self, name):
        with self._lock:
            self._check_name(name)
            self._disabled.add(name)
            self._drop_locked(name)
            self._last_used.pop(name, None)
            self._retry_at.pop(name, None)
            self._persist()
            return self._instance_status_locked(self.config.by_name[name])

    def start_instance(self, name):
        with self._lock:
            self._check_name(name)
            self._disabled.discard(name)
            self._persist()
            return self.ensure_active(name)

    def restart_instance(self, name):
        with self._lock:
            self._check_name(name)
            self._disabled.discard(name)
            entry = self._running.pop(name, None)
            if entry is not None:
                self._kill_entry(entry)
            self._persist()
            return self.ensure_active(name)

    def maintain(self):
        """Watchdog pass: respawn resident instances whose process has died."""
        with self._lock:
            if self._stopping:
                return
            for name in list(self._should_run):
                if name in self._disabled:
                    continue
                entry = self._running.get(name)
                if entry is not None and entry.proc.poll() is None:
                    continue
                if not self.config.policy.auto_restart:
                    continue
                if time.time() < self._retry_at.get(name, 0):
                    continue
                code = entry.proc.poll() if entry is not None else None
                log.warning("instance %s died (code=%s), respawning", name, code)
                try:
                    self._spawn_locked(self.config.by_name[name])
                    self._touch(name)
                except Exception as e:
                    self._retry_at[name] = time.time() + 5
                    log.error("respawn %s failed: %s", name, e)
            self._persist()

    def request_stop(self):
        self._stopping = True

    def shutdown(self):
        with self._lock:
            self._stopping = True
            for name in list(self._running):
                entry = self._running.pop(name, None)
                if entry is not None:
                    self._kill_entry(entry)
            self._should_run.clear()
            self._persist()

    # ------------------------------------------------------------ introspection
    def _instance_status_locked(self, inst):
        entry = self._running.get(inst.name)
        alive = bool(entry is not None and entry.proc.poll() is None)
        if inst.name in self._disabled:
            state = "stopped"
        elif entry is None:
            state = "idle"
        elif alive:
            state = "running"
        else:
            state = "dead"
        return {
            "name": inst.name,
            "model_id": inst.model_id,
            "port": inst.port,
            "bind_host": (inst.bind_host or self.config.proxy.bind_host)
                         if inst.port is not None else None,
            "upstream_port": entry.port if entry is not None else inst.upstream_port,
            "priority": inst.priority,
            "state": state,
            "enabled": inst.name not in self._disabled,
            "alive": alive,
            "pid": entry.proc.pid if entry is not None else None,
            "last_used": self._last_used.get(inst.name),
        }

    def instance_status(self, name):
        with self._lock:
            return self._instance_status_locked(self._check_name(name))

    def status(self):
        with self._lock:
            instances = [self._instance_status_locked(i) for i in self.config.instances]
            by_name = {item["name"]: item for item in instances}
            residents = [n for n in self._recent_locked() if n in self._should_run]
            active = residents[0] if residents else None
            running = [item for item in instances if item["alive"]]
            return {
                "service": "splash-proxy",
                "router": {
                    "enabled": self.config.router.enabled,
                    "host": self.config.router.host,
                    "port": self.config.router.port,
                },
                "policy": {
                    "max_live_instances": self.config.policy.max_live_instances,
                    "start_initial": self.config.policy.start_initial,
                    "auto_restart": self.config.policy.auto_restart,
                    "stop_grace_s": self.config.policy.stop_grace_s,
                },
                "active": active,
                "active_alive": bool(active is not None and by_name[active]["alive"]),
                "residents": residents,
                "running": running,
                "disabled": sorted(self._disabled),
                "instances": instances,
            }
