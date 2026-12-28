"""Permanent proxy listeners on each instance's public port.

These replace the old port-handoff gates. Splash children always listen on
private upstream ports; splash-proxy owns the public ports for their lifetime.
"""
import logging
from http.server import BaseHTTPRequestHandler

from .http import (BadRequest, QuietHTTPServer, UpstreamConnectError, forward,
                   openai_error, read_body)
from .security import SecurityError, SecurityPolicy
from .supervisor import ActivationError, InstanceDisabled, SupervisorError

log = logging.getLogger(__name__)


class InstanceFrontendHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "splash-proxy-frontend"

    def log_message(self, fmt, *args):
        log.debug("frontend %s: %s", self.server.instance_name, fmt % args)

    def _handle(self, method):
        server = self.server
        try:
            path = self.path.split("?", 1)[0] or "/"
            server.security.check(self.headers, method, path, public_paths=())
        except SecurityError as e:
            openai_error(self, e.status, str(e), err_type=e.err_type, code=e.code)
            return
        try:
            body = read_body(self, server.max_request_bytes)
        except BadRequest as e:
            openai_error(self, e.status, str(e))
            return
        try:
            entry = server.supervisor.ensure_active(server.instance_name)
        except InstanceDisabled as e:
            openai_error(self, 503, str(e), err_type="server_error",
                         code="model_disabled")
            return
        except (ActivationError, SupervisorError) as e:
            log.error("activate %s failed: %s", server.instance_name, e)
            openai_error(self, 503, "splash-proxy: %s" % e,
                         err_type="server_error", code="model_activation_failed")
            return
        try:
            forward(entry.port, method, self.path, list(self.headers.items()),
                    body, self.wfile)
        except UpstreamConnectError as e:
            log.error("forward to %s failed: %s", server.instance_name, e)
            openai_error(self, 502, "splash-proxy: upstream unavailable: %s" % e,
                         err_type="server_error", code="upstream_unavailable")
        self.close_connection = True

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_PATCH(self):
        self._handle("PATCH")

    def do_DELETE(self):
        self._handle("DELETE")

    def do_HEAD(self):
        self._handle("HEAD")

    def do_OPTIONS(self):
        self._handle("OPTIONS")


class InstanceFrontendServer(QuietHTTPServer):
    def __init__(self, address, instance_name, supervisor, max_request_bytes,
                 security=None):
        self.instance_name = instance_name
        self.supervisor = supervisor
        self.max_request_bytes = max_request_bytes
        self.security = security or SecurityPolicy()
        super().__init__(address, InstanceFrontendHandler)
