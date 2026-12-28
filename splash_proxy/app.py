"""Composition root: wire config, registry, supervisor, listeners and watchdog."""
import errno
import logging
import os
import signal
import sys
import threading
import time

from .config import validate_runtime
from .frontends import InstanceFrontendServer
from .http import http_get_json
from .registry import ModelRegistry
from .router import RouterServer
from .security import SecurityPolicy, is_loopback_host
from .supervisor import Supervisor

log = logging.getLogger(__name__)


def configure_logging():
    level_name = os.environ.get("SPLASH_PROXY_LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
        datefmt="%m-%d %H:%M:%S",
        stream=sys.stderr,
    )


def _bind_with_retry(factory, address, timeout=15.0):
    deadline = time.time() + timeout
    while True:
        try:
            return factory()
        except OSError as e:
            if e.errno != errno.EADDRINUSE or time.time() >= deadline:
                raise
            log.warning("address %s:%s is busy, waiting for the previous process...",
                        address[0], address[1])
            time.sleep(0.5)


class Application:
    def __init__(self, config):
        self.config = config
        self.registry = ModelRegistry(config.instances)
        self.security = SecurityPolicy.from_config(config)
        self.supervisor = Supervisor(config, self.registry, on_ready=self._on_instance_ready)
        self._servers = []
        self._threads = []
        self._started = False
        if not config.security.api_key:
            exposed = []
            if config.router.enabled and not is_loopback_host(config.router.host):
                exposed.append("router %s:%d" % (config.router.host, config.router.port))
            for inst in config.instances:
                if inst.port is None:
                    continue
                host = inst.bind_host or config.proxy.bind_host
                if not is_loopback_host(host):
                    exposed.append("instance frontend %s on %s:%d"
                                   % (inst.name, host, inst.port))
            if exposed:
                log.warning("security.api_key is empty while listening on non-loopback "
                            "address(es) (%s); configure security.api_key or "
                            "security.api_key_env to require a key",
                            ", ".join(exposed))

    def _on_instance_ready(self, inst, port):
        try:
            payload = http_get_json(port, "/v1/models", timeout=10.0)
        except Exception as e:
            log.warning("could not cache model metadata for %s: %s", inst.name, e)
            return
        self.registry.cache_from_models_payload(inst, payload)

    def _serve(self, server):
        thread = threading.Thread(target=server.serve_forever,
                                  kwargs={"poll_interval": 0.5}, daemon=True)
        thread.start()
        self._servers.append(server)
        self._threads.append(thread)

    def start_listeners(self):
        config = self.config
        for inst in config.instances:
            if inst.port is None:
                continue
            address = (inst.bind_host or config.proxy.bind_host, inst.port)
            server = _bind_with_retry(
                lambda address=address, inst=inst: InstanceFrontendServer(
                    address, inst.name, self.supervisor, config.router.max_request_bytes,
                    security=self.security),
                address)
            self._serve(server)
            log.info("instance frontend %s listening on %s:%d (upstream %s)",
                     inst.name, address[0], address[1],
                     inst.upstream_port if inst.upstream_port is not None else "auto")
        if config.router.enabled:
            address = (config.router.host, config.router.port)
            server = _bind_with_retry(
                lambda: RouterServer(address, config, self.registry, self.supervisor,
                                     security=self.security),
                address)
            self._serve(server)
            log.info("llm router listening on %s:%d", address[0], address[1])

    def start(self):
        validate_runtime(self.config)
        self.start_listeners()
        self._started = True
        log.info("splash-proxy started (max_live_instances=%d, model ids: %s)",
                 self.config.policy.max_live_instances,
                 ", ".join(i.model_id for i in self.registry.instances))
        if self.config.policy.start_initial:
            self.supervisor.start_initial()

    def stop(self):
        if not self._started and not self._servers:
            return
        self.supervisor.request_stop()
        self.supervisor.shutdown()
        for server in self._servers:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        for thread in self._threads:
            thread.join(timeout=2.0)
        self._servers = []
        self._threads = []
        self._started = False


def run(config):
    configure_logging()
    app = Application(config)
    stop_event = threading.Event()

    def handle_signal(signum, _frame):
        log.info("received signal %s, stopping", signum)
        app.supervisor.request_stop()
        stop_event.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    exit_code = 0
    try:
        app.start()
        while not stop_event.wait(1.0):
            app.supervisor.maintain()
    except Exception as e:
        if stop_event.is_set():
            log.info("splash-proxy stopped during startup")
        else:
            log.exception("splash-proxy failed: %s", e)
            exit_code = 1
    finally:
        log.info("shutting down splash-proxy")
        app.stop()
    return exit_code
