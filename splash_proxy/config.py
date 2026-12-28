"""Configuration loading, validation and path resolution for splash-proxy.

All user-facing paths are resolved against the directory containing config.json,
so the service can be started from any working directory.
"""
import json
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class HealthConfig:
    path: str = "/v1/models"
    timeout_s: float = 300.0


@dataclass(frozen=True)
class EngineConfig:
    path: str
    base_args: Tuple[str, ...] = ()
    env: Dict[str, str] = field(default_factory=dict)
    health: HealthConfig = field(default_factory=HealthConfig)


@dataclass(frozen=True)
class ProxyConfig:
    bind_host: str = "127.0.0.1"
    state_file: str = ""
    logs_dir: str = ""


@dataclass(frozen=True)
class PolicyConfig:
    max_live_instances: int = 1
    start_initial: bool = True
    auto_restart: bool = True
    stop_grace_s: float = 20.0


@dataclass(frozen=True)
class RouterConfig:
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 8325
    max_request_bytes: int = 128 * 1024 * 1024


@dataclass(frozen=True)
class SecurityConfig:
    """Optional API key + Host allow-list for exposing splash-proxy directly.

    An empty allowed_hosts list means only loopback Host names are accepted.
    The API key is optional; when empty, no API-key check is performed.
    """
    api_key: str = ""
    api_key_env: str = "SPLASH_PROXY_API_KEY"
    allowed_hosts: Tuple[str, ...] = ()


@dataclass(frozen=True)
class InstanceConfig:
    name: str
    model_id: str
    port: Optional[int]
    upstream_port: Optional[int]
    priority: float
    order: int
    args: Tuple[str, ...]
    env: Dict[str, str]
    health: HealthConfig
    aliases: Tuple[str, ...]
    upstream_model: str
    served_model_names: Tuple[str, ...]
    response_model: str
    description: str = ""
    bind_host: Optional[str] = None


@dataclass(frozen=True)
class Config:
    source_path: str
    base_dir: str
    engine: EngineConfig
    proxy: ProxyConfig
    policy: PolicyConfig
    router: RouterConfig
    security: SecurityConfig
    instances: Tuple[InstanceConfig, ...]
    by_name: Dict[str, InstanceConfig] = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        object.__setattr__(self, "by_name", {i.name: i for i in self.instances})

    def instance(self, name):
        try:
            return self.by_name[name]
        except KeyError:
            raise ConfigError("unknown instance: %r" % (name,))


def default_config_path():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "config.json")


def find_config_path(path=None):
    candidate = path or os.environ.get("SPLASH_PROXY_CONFIG") or default_config_path()
    return os.path.abspath(os.path.expanduser(candidate))


def _resolve_path(value, base_dir):
    if not isinstance(value, str) or not value.strip():
        raise ConfigError("path value must be a non-empty string")
    value = os.path.expanduser(value.strip())
    if not os.path.isabs(value):
        value = os.path.join(base_dir, value)
    return os.path.normpath(value)


def _expand_token(value, where):
    if not isinstance(value, str):
        raise ConfigError("%s must contain strings only" % where)
    return os.path.expanduser(value)


def _expand_env_values(env, where):
    if env is None:
        return {}
    if not isinstance(env, dict):
        raise ConfigError("%s must be an object of string values" % where)
    result = {}
    for key, value in env.items():
        if not isinstance(key, str) or not key:
            raise ConfigError("%s has an invalid variable name" % where)
        if not isinstance(value, str):
            raise ConfigError("%s.%s must be a string" % (where, key))
        result[key] = os.path.expanduser(value)
    return result


def _flag_values(tokens, flag):
    values = []
    for index, token in enumerate(tokens):
        if token == flag and index + 1 < len(tokens):
            values.append(tokens[index + 1])
        elif token.startswith(flag + "="):
            values.append(token.split("=", 1)[1])
    return values


def _check_managed_flags(tokens, where):
    for token in tokens:
        if token in ("--port", "--host") or token.startswith("--port=") or token.startswith("--host="):
            raise ConfigError(
                "%s must not set --port or --host; splash-proxy manages them "
                "via the instance port/upstream_port fields" % where)


def _parse_health(raw, default):
    if raw is None:
        return default
    if not isinstance(raw, dict):
        raise ConfigError("health must be an object")
    path = raw.get("path", default.path)
    if not isinstance(path, str) or not path.startswith("/"):
        raise ConfigError("health.path must be a string starting with '/'")
    try:
        timeout_s = float(raw.get("timeout_s", default.timeout_s))
    except (TypeError, ValueError):
        raise ConfigError("health.timeout_s must be a number")
    if timeout_s <= 0:
        raise ConfigError("health.timeout_s must be positive")
    return HealthConfig(path=path, timeout_s=timeout_s)


def _parse_port(value, where, allow_none=True):
    if value is None:
        if allow_none:
            return None
        raise ConfigError("%s is required" % where)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError("%s must be an integer" % where)
    if not 1 <= value <= 65535:
        raise ConfigError("%s must be in 1..65535" % where)
    return value


def _parse_instance(raw, index, base_dir, engine, all_ports):
    if not isinstance(raw, dict):
        raise ConfigError("instances[%d] must be an object" % index)
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ConfigError("instances[%d].name must be a non-empty string" % index)
    name = name.strip()
    model_id = raw.get("model_id") or name
    if not isinstance(model_id, str) or not model_id.strip():
        raise ConfigError("instances[%d].model_id must be a non-empty string" % index)
    model_id = model_id.strip()

    port = _parse_port(raw.get("port"), "instances[%d].port" % index)
    if port is not None:
        if port in all_ports:
            raise ConfigError("port %d is configured more than once" % port)
        all_ports.add(port)
    upstream_port = _parse_port(raw.get("upstream_port"),
                                "instances[%d].upstream_port" % index)
    if upstream_port is not None:
        if upstream_port in all_ports:
            raise ConfigError("port %d is configured more than once" % upstream_port)
        all_ports.add(upstream_port)

    raw_args = raw.get("args")
    if not isinstance(raw_args, list):
        raise ConfigError("instances[%d].args must be a list of strings" % index)
    args = tuple(_expand_token(a, "instances[%d].args" % index) for a in raw_args)
    tokens = tuple(engine.base_args) + args
    _check_managed_flags(tokens, "instances[%d]" % index)

    upstream_models = _flag_values(tokens, "--model")
    if not upstream_models or not upstream_models[-1]:
        raise ConfigError("instances[%d] must provide --model" % index)
    upstream_model = upstream_models[-1]
    served = tuple(_flag_values(tokens, "--served-model-name"))
    announce = "--announce-served-name" in tokens
    if announce and not served:
        raise ConfigError("instances[%d] uses --announce-served-name without "
                          "--served-model-name" % index)
    response_model = served[0] if announce and served else upstream_model

    env = dict(engine.env)
    env.update(_expand_env_values(raw.get("env"), "instances[%d].env" % index))
    data_dir = env.get("SPLASH_DATA_DIR")
    if data_dir and not os.path.isabs(data_dir):
        raise ConfigError("instances[%d]: SPLASH_DATA_DIR must be an absolute "
                          "path (use ~/...); Splash itself rejects relative values" % index)

    health = _parse_health(raw.get("health"), engine.health)
    raw_aliases = raw.get("aliases") or []
    if not isinstance(raw_aliases, list) or not all(isinstance(a, str) for a in raw_aliases):
        raise ConfigError("instances[%d].aliases must be a list of strings" % index)
    raw_priority = raw.get("priority", 0)
    try:
        priority = float(raw_priority)
    except (TypeError, ValueError):
        raise ConfigError("instances[%d].priority must be a number" % index)
    description = raw.get("description") or ""
    if not isinstance(description, str):
        raise ConfigError("instances[%d].description must be a string" % index)
    bind_host = raw.get("bind_host")
    if bind_host is not None:
        if not isinstance(bind_host, str) or not bind_host.strip():
            raise ConfigError("instances[%d].bind_host must be a non-empty string" % index)
        bind_host = bind_host.strip()

    return InstanceConfig(
        name=name,
        model_id=model_id,
        port=port,
        upstream_port=upstream_port,
        priority=priority,
        order=index,
        args=args,
        env=env,
        health=health,
        aliases=tuple(a.strip() for a in raw_aliases if a.strip()),
        upstream_model=upstream_model,
        served_model_names=served,
        response_model=response_model,
        description=description,
        bind_host=bind_host,
    )


def load_config(path=None):
    """Load and validate config.json. Does not require the engine to exist yet."""
    cfg_path = find_config_path(path)
    if not os.path.isfile(cfg_path):
        raise ConfigError("config file not found: %s (copy config.example.json to "
                          "config.json and fill in real values)" % cfg_path)
    base_dir = os.path.dirname(cfg_path)
    try:
        with open(cfg_path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError) as e:
        raise ConfigError("cannot read config %s: %s" % (cfg_path, e))
    if not isinstance(raw, dict):
        raise ConfigError("config root must be a JSON object")

    engine_raw = raw.get("engine")
    if not isinstance(engine_raw, dict):
        raise ConfigError("engine must be an object with a path")
    engine_path = _resolve_path(engine_raw.get("path"), base_dir)
    engine_base_args_raw = engine_raw.get("base_args") or []
    if not isinstance(engine_base_args_raw, list):
        raise ConfigError("engine.base_args must be a list of strings")
    engine_base_args = tuple(_expand_token(a, "engine.base_args")
                             for a in engine_base_args_raw)
    _check_managed_flags(engine_base_args, "engine.base_args")
    engine_env = _expand_env_values(engine_raw.get("env"), "engine.env")
    engine_health = _parse_health(engine_raw.get("health"), HealthConfig())
    engine = EngineConfig(path=engine_path, base_args=engine_base_args,
                          env=engine_env, health=engine_health)

    proxy_raw = raw.get("proxy") or {}
    if not isinstance(proxy_raw, dict):
        raise ConfigError("proxy must be an object")
    bind_host = proxy_raw.get("bind_host") or "127.0.0.1"
    if not isinstance(bind_host, str):
        raise ConfigError("proxy.bind_host must be a string")
    proxy = ProxyConfig(
        bind_host=bind_host,
        state_file=_resolve_path(proxy_raw.get("state_file") or "state/active", base_dir),
        logs_dir=_resolve_path(proxy_raw.get("logs_dir") or "logs", base_dir),
    )

    policy_raw = raw.get("policy") or {}
    if not isinstance(policy_raw, dict):
        raise ConfigError("policy must be an object")
    try:
        max_live = int(policy_raw.get("max_live_instances", 1))
    except (TypeError, ValueError):
        raise ConfigError("policy.max_live_instances must be an integer")
    if max_live < 1:
        raise ConfigError("policy.max_live_instances must be at least 1")
    policy = PolicyConfig(
        max_live_instances=max_live,
        start_initial=bool(policy_raw.get("start_initial", True)),
        auto_restart=bool(policy_raw.get("auto_restart", True)),
        stop_grace_s=float(policy_raw.get("stop_grace_s", 20.0)),
    )
    if policy.stop_grace_s <= 0:
        raise ConfigError("policy.stop_grace_s must be positive")

    router_raw = raw.get("router") or {}
    if not isinstance(router_raw, dict):
        raise ConfigError("router must be an object")
    router = RouterConfig(
        enabled=bool(router_raw.get("enabled", True)),
        host=str(router_raw.get("host", "127.0.0.1")),
        port=_parse_port(router_raw.get("port", 8325), "router.port", allow_none=False),
        max_request_bytes=int(router_raw.get("max_request_bytes", 128 * 1024 * 1024)),
    )
    if router.max_request_bytes <= 0:
        raise ConfigError("router.max_request_bytes must be positive")

    security_raw = raw.get("security") or {}
    if not isinstance(security_raw, dict):
        raise ConfigError("security must be an object")
    api_key = security_raw.get("api_key") or ""
    api_key_env = security_raw.get("api_key_env", "SPLASH_PROXY_API_KEY")
    if not isinstance(api_key, str) or not isinstance(api_key_env, str):
        raise ConfigError("security.api_key and security.api_key_env must be strings")
    if not api_key and api_key_env:
        api_key = os.environ.get(api_key_env, "")
    api_key = api_key.strip()
    if api_key and any(ord(ch) <= 32 or ord(ch) >= 127 for ch in api_key):
        raise ConfigError("security.api_key must contain only visible ASCII characters")
    allowed_hosts = security_raw.get("allowed_hosts") or []
    if not isinstance(allowed_hosts, list) or not all(isinstance(h, str) and h.strip()
                                                      for h in allowed_hosts):
        raise ConfigError("security.allowed_hosts must be a list of non-empty strings")
    security = SecurityConfig(
        api_key=api_key,
        api_key_env=api_key_env,
        allowed_hosts=tuple(h.strip() for h in allowed_hosts),
    )

    all_ports = {router.port}
    raw_instances = raw.get("instances")
    if not isinstance(raw_instances, list) or not raw_instances:
        raise ConfigError("instances must be a non-empty list")
    instances = tuple(_parse_instance(item, i, base_dir, engine, all_ports)
                      for i, item in enumerate(raw_instances))

    names = set()
    model_ids = set()
    for inst in instances:
        if inst.name in names:
            raise ConfigError("duplicate instance name: %r" % inst.name)
        names.add(inst.name)
        if inst.model_id in model_ids:
            raise ConfigError("duplicate model_id: %r" % inst.model_id)
        model_ids.add(inst.model_id)
        if inst.upstream_model is None:
            raise ConfigError("instance %r has no upstream model" % inst.name)

    return Config(source_path=cfg_path, base_dir=base_dir, engine=engine,
                  proxy=proxy, policy=policy, router=router, security=security,
                  instances=instances)


def validate_runtime(config):
    """Checks that only make sense on a real deployment, not in config parse."""
    engine = config.engine.path
    if not os.path.isfile(engine):
        raise ConfigError("Splash engine not found: %s" % engine)
    if not os.access(engine, os.X_OK):
        raise ConfigError("Splash engine is not executable: %s" % engine)
