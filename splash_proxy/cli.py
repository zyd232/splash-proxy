"""Command line interface for splash-proxy.

    splash-proxy.py [--config PATH] run       # daemon (default)
    splash-proxy.py [--config PATH] check     # validate config and print summary
    splash-proxy.py [--config PATH] status    # query the running daemon
    splash-proxy.py [--config PATH] start NAME
    splash-proxy.py [--config PATH] stop NAME
    splash-proxy.py [--config PATH] restart NAME

The control commands talk to the router's local admin API. If
security.api_key is configured, the CLI reads it from config (or its env var)
and sends it automatically; loopback Host names are always allowed.
"""
import argparse
import dataclasses
import http.client
import json
import sys
from urllib.parse import quote

from . import __version__
from .app import run
from .config import ConfigError, load_config, validate_runtime
from .security import SecurityPolicy


def _build_parser():
    parser = argparse.ArgumentParser(prog="splash-proxy")
    parser.add_argument("--version", action="version",
                        version="splash-proxy %s" % __version__)
    parser.add_argument("--config", default=None,
                        help="path to config.json (default: $SPLASH_PROXY_CONFIG "
                             "or ./config.json)")
    sub = parser.add_subparsers(dest="command")
    run_parser = sub.add_parser("run", help="run the daemon (default)")
    run_parser.add_argument("--api-key", default=None,
                            help="API key override for this run (default: config/env)")
    run_parser.add_argument("--allowed-host", action="append", default=[],
                            help="additional allowed Host name (repeatable)")
    sub.add_parser("check", help="validate config.json and print a summary")
    sub.add_parser("status", help="show running instances via the admin API")
    for action, help_text in (("start", "start (or switch to) an instance"),
                              ("stop", "stop an instance"),
                              ("restart", "restart an instance")):
        p = sub.add_parser(action, help=help_text)
        p.add_argument("instance")
    return parser


def _check(config):
    validate_runtime(config)
    SecurityPolicy.from_config(config)
    print("config: %s" % config.source_path)
    print("engine: %s (executable)" % config.engine.path)
    print("policy: max_live_instances=%d start_initial=%s auto_restart=%s"
          % (config.policy.max_live_instances, config.policy.start_initial,
             config.policy.auto_restart))
    print("state: %s" % config.proxy.state_file)
    print("logs: %s" % config.proxy.logs_dir)
    print("router: %s:%d enabled=%s" % (config.router.host, config.router.port,
                                         config.router.enabled))
    print("security: api_key=%s allowed_hosts=%s"
          % ("configured" if config.security.api_key else "off",
             ",".join(config.security.allowed_hosts) or "loopback-only"))
    for inst in config.instances:
        print("instance %s: model_id=%s port=%s upstream=%s aliases=%s"
              % (inst.name, inst.model_id, inst.port, inst.upstream_port,
                 ",".join([inst.upstream_model, *inst.served_model_names, *inst.aliases])))
    return 0


def _control(config, command, instance=None):
    host = config.router.host
    if host in ("", "0.0.0.0", "::"):
        host = "127.0.0.1"
    port = config.router.port
    timeout = max([60.0] + [i.health.timeout_s + config.policy.stop_grace_s + 10
                            for i in config.instances])
    headers = {"Content-Type": "application/json"}
    if config.security.api_key:
        headers["Authorization"] = "Bearer " + config.security.api_key
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        if command == "status":
            method, path, body = "GET", "/status", None
        else:
            method = "POST"
            path = "/admin/instances/%s/%s" % (quote(instance, safe=""), command)
            body = b""
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            status = response.status
        except OSError as e:
            print("splash-proxy is not reachable at %s:%d: %s" % (host, port, e),
                  file=sys.stderr)
            return 1
    finally:
        conn.close()
    try:
        payload = json.loads(raw.decode("utf-8"))
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    except ValueError:
        sys.stdout.write(raw.decode("utf-8", "replace"))
    return 0 if status < 400 else 1


def _apply_run_overrides(config, args):
    api_key_override = getattr(args, "api_key", None)
    extra_hosts = tuple(getattr(args, "allowed_host", []) or [])
    if api_key_override is None and not extra_hosts:
        return config
    security = config.security
    api_key = security.api_key if api_key_override is None else api_key_override.strip()
    allowed_hosts = tuple(security.allowed_hosts) + extra_hosts
    security = dataclasses.replace(security, api_key=api_key,
                                   allowed_hosts=allowed_hosts)
    return dataclasses.replace(config, security=security)


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    command = args.command or "run"
    try:
        config = load_config(args.config)
        if command == "run":
            config = _apply_run_overrides(config, args)
    except ConfigError as e:
        print("config error: %s" % e, file=sys.stderr)
        return 2
    try:
        if command == "run":
            return run(config)
        if command == "check":
            return _check(config)
        return _control(config, command, getattr(args, "instance", None))
    except ConfigError as e:
        print("config error: %s" % e, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
