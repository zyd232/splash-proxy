"""Optional API-key authentication and Host allow-list for splash-proxy.

Mirrors Splash's own security model for deployments where splash-proxy is
exposed directly (not only behind an authenticating reverse proxy):

- allowed_hosts is a Host-header allow-list; loopback names are always allowed.
  An empty list therefore defaults to loopback-only access.
- api_key, when non-empty, is accepted via `Authorization: Bearer <key>` or
  `x-api-key: <key>`. `/health` and OPTIONS are exempt, mirroring Splash.
"""
import hmac
import re

from .config import ConfigError, SecurityConfig

_HOST_RE = re.compile(r"^(?:\[([0-9A-Fa-f:.]+)\]|([A-Za-z0-9._-]+))(?::\d{1,5})?$")
_BARE_IPV6_RE = re.compile(r"^[0-9A-Fa-f:.]+$")

_LOOPBACK_HOSTS = frozenset(["localhost", "127.0.0.1", "::1"])


def parse_host(value):
    """Parse a Host header / allow-list entry into a lowercase hostname."""
    if not isinstance(value, str):
        raise ValueError("host must be a string")
    text = value.strip().lower().rstrip(".")
    if not text:
        raise ValueError("host is empty")
    if ":" in text and text.count(":") > 1 and not text.startswith("["):
        if _BARE_IPV6_RE.match(text):
            return text
        raise ValueError("invalid IPv6 host")
    match = _HOST_RE.match(text)
    if not match:
        raise ValueError("invalid host: %r" % value)
    return (match.group(1) or match.group(2)).lower()


def is_loopback_host(host):
    return bool(host) and (host == "localhost" or host.startswith("127.")
                           or host in ("::1", "[::1]"))


class SecurityError(Exception):
    def __init__(self, status, message, code, err_type):
        Exception.__init__(self, message)
        self.status = status
        self.code = code
        self.err_type = err_type


class SecurityPolicy:
    def __init__(self, api_key="", allowed_hosts=(), bind_hosts=()):
        self.api_key = api_key or None
        hosts = set(_LOOPBACK_HOSTS)
        for value in allowed_hosts:
            try:
                hosts.add(parse_host(value))
            except ValueError as e:
                raise ConfigError("security.allowed_hosts: %s" % e)
        for value in bind_hosts:
            if not value or value in ("0.0.0.0", "::", "::0"):
                continue
            try:
                hosts.add(parse_host(value))
            except ValueError:
                pass
        self.allowed_hosts = frozenset(hosts)

    @classmethod
    def from_config(cls, config):
        bind_hosts = [config.router.host, config.proxy.bind_host]
        bind_hosts.extend(i.bind_host for i in config.instances
                          if i.port is not None and i.bind_host)
        return cls(config.security.api_key, config.security.allowed_hosts, bind_hosts)

    def check(self, headers, method, path, public_paths=()):
        host_values = list(headers.get_all("Host") or [])
        if len(host_values) != 1:
            raise SecurityError(403, "expected exactly one Host header",
                                "forbidden", "forbidden")
        try:
            host = parse_host(host_values[0])
        except ValueError:
            raise SecurityError(403, "invalid Host header", "forbidden", "forbidden")
        if host not in self.allowed_hosts:
            raise SecurityError(
                403,
                "Host %s is not allowed; add it to security.allowed_hosts" % host,
                "forbidden", "forbidden")

        if not self.api_key or method == "OPTIONS" or path in public_paths:
            return
        auth_values = list(headers.get_all("Authorization") or [])
        key_values = list(headers.get_all("x-api-key") or [])
        supplied = []
        for value in auth_values:
            scheme, separator, token = value.partition(" ")
            supplied.append(token if separator and scheme.lower() == "bearer" else None)
        supplied.extend(key_values)
        key_bytes = self.api_key.encode("utf-8")
        if (not supplied or len(auth_values) > 1 or len(key_values) > 1
                or not all(isinstance(value, str) and value
                           and hmac.compare_digest(value.encode("utf-8"), key_bytes)
                           for value in supplied)):
            raise SecurityError(401, "invalid or missing API key",
                                "invalid_api_key", "authentication_error")
