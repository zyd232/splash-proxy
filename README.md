# splash-proxy

English | [中文](README.zh-CN.md)

Upstream Splash repository: [incoai/splash](https://github.com/incoai/splash)

> **Every instance, a model. One endpoint for them all.**
>
> splash-proxy turns every configured [Splash](https://github.com/incoai/splash) instance into a selectable model behind a single OpenAI-compatible endpoint. Clients browse `/v1/models` and call `/v1/chat/completions` exactly like they would a hosted router — picking a model by name — while splash-proxy supervises the loading, switching and recycling of the instances underneath.

One splash-proxy process is responsible for:

- reading the Splash engine path, per-instance launch arguments and runtime policy from `config.json`;
- starting, stopping and restarting Splash instances on demand, and respawning instances that crash;
- enforcing a cap on how many Splash instances may be live at once (`policy.max_live_instances`), evicting the least-recently-used instance when the cap is exceeded;
- exposing `/v1/*` OpenAI-compatible routes, a model list and a management API to clients;
- keeping every Splash child on an internal loopback port while splash-proxy owns all client-facing forwarding.

Only one system service/autostart entry is needed for splash-proxy; there is no need for a separate daemon per Splash instance.

## Requirements

- Python >= 3.9
- No third-party dependencies; only the Python standard library is used. `requirements.txt` contains comments only and can be passed to `pip install -r requirements.txt` (it installs nothing).

## Quick start

```bash
cp config.example.json config.json
# Edit config.json: fill in the Splash engine path, model paths, ports, etc.
python3 splash-proxy.py check
python3 splash-proxy.py run
```

`config.json` contains local paths; see `config.example.json` for the template.

When handing it to a system service manager, point the launch command at this single entry point:

```text
<python> /path/to/splash-proxy/splash-proxy.py run
```

The working directory does not matter (relative paths are resolved against the directory containing `config.json`). `run` is the default subcommand and may be omitted.

## config.json

```json
{
  "engine": {
    "path": "/path/to/splash",
    "base_args": ["serve"],
    "env": { "SPLASH_DATA_DIR": "~/splash/data" },
    "health": { "path": "/v1/models", "timeout_s": 300 }
  },
  "proxy": {
    "bind_host": "127.0.0.1",
    "state_file": "state/active",
    "logs_dir": "logs"
  },
  "security": {
    "api_key": "",
    "api_key_env": "SPLASH_PROXY_API_KEY",
    "allowed_hosts": []
  },
  "policy": {
    "max_live_instances": 1,
    "start_initial": true,
    "auto_restart": true,
    "stop_grace_s": 20
  },
  "router": {
    "enabled": true,
    "host": "127.0.0.1",
    "port": 8325,
    "max_request_bytes": 134217728
  },
  "instances": [
    {
      "name": "example-a",
      "bind_host": "127.0.0.1",
      "upstream_port": 9320,
      "priority": 100,
      "args": [
        "--model", "local/Example-Model-A",
        "--model-dir", "/path/to/models/example-a/model.gguf",
        "--served-model-name", "example-a",
        "--served-model-name", "example-a-short",
        "--announce-served-name"
      ],
      "env": {},
      "aliases": ["example-a-extra"]
    }
  ]
}
```

Fields:

| Field | Description |
|---|---|
| `engine.path` | Path to the Splash engine executable; supports `~/...`; relative paths resolve against the directory containing `config.json`. |
| `engine.base_args` | Leading subcommand shared by all instances (for example `["serve"]`). |
| `engine.env` / `instances[].env` | Environment variables; instance-level values override engine-level values. `SPLASH_DATA_DIR` is a native Splash environment variable and Splash requires it to be absolute; splash-proxy only expands `~`. |
| `engine.health` | Default health check; an instance can override it with `instances[].health`. |
| `instances[].args` | Splash launch arguments. `--port` / `--host` are not allowed here; splash-proxy appends them from `upstream_port` (or an automatically allocated free port) and binds loopback. splash-proxy always talks to instances with `Host: 127.0.0.1:<upstream_port>`, which Splash accepts by default, so public `--allowed-host` flags are unnecessary in `args`; exposure and Host validation are owned by splash-proxy. |
| `instances[].upstream_port` | The internal port the Splash child actually listens on; if omitted, a free port is allocated automatically. Explicit values are checked for conflicts. |
| `instances[].port` | **Optional** extra direct listener; if omitted, the instance has no extra port and is reachable only through the router. When configured, splash-proxy permanently listens on that port and reverse-proxies it to the internal port. |
| `instances[].bind_host` | **Optional**, only effective when `instances[].port` is configured; overrides `proxy.bind_host` so different instances can bind different interfaces/IPs (for example A on `127.0.0.1:8320`, B on `192.168.1.10:8321`). When omitted, `proxy.bind_host` is used. |
| `instances[].priority` | Priority; the instance started at boot is the most recently used one, or the highest-priority instance when there is no history. |
| `instances[].aliases` | Extra model aliases; `name`, `--model` and `--served-model-name` are aliases automatically. The canonical model ID defaults to `name` and can be overridden with `model_id`. |
| `--served-model-name` / `--announce-served-name` | Put the canonical model name first in `--served-model-name` together with `--announce-served-name` for Splash to echo that name in responses; shorter legacy names can remain as additional `--served-model-name` aliases. |
| `proxy.bind_host` | Default listen address for optional per-instance direct ports (`instances[].port`), default `127.0.0.1`. With no instance direct ports enabled it has no listening effect; it does not affect the `router` listener and does not change where Splash children listen (children always bind `127.0.0.1:<upstream_port>`). |
| `proxy.state_file` / `proxy.logs_dir` | Resolved relative to the directory containing `config.json`. The state file is JSON recording recently used and disabled instances; explicitly stopped instances stay stopped across service restarts until `start` is called. |
| `policy.max_live_instances` | Maximum number of simultaneously live Splash instances, must be >= 1. `1` means single-active; `2` allows up to two resident instances. Beyond the cap, the least-recently-used instance is evicted. At startup only the most-recently-used (or highest-priority) instance is started; the rest load on first request. |
| `policy.start_initial` | Whether to start an initial instance at boot. |
| `policy.auto_restart` | Whether crashed resident instances are respawned automatically. |
| `policy.stop_grace_s` | Grace period in seconds after SIGTERM before a process is force-killed. |
| `router.enabled` / `host` / `port` | OpenAI router listener; default `127.0.0.1:8325`. |
| `router.max_request_bytes` | Request body size limit. |
| `security.api_key` / `security.api_key_env` | Optional API key. A non-empty `api_key` is used directly; otherwise the environment variable named by `api_key_env` is read (default `SPLASH_PROXY_API_KEY`). Empty disables API-key checking. Keys may contain only visible ASCII characters. |
| `security.allowed_hosts` | Host header allow-list (hostname or IP, without port). An empty list accepts loopback Hosts only (`localhost`, `127.0.0.1`, `::1` and the configured listener host itself); add public hostnames/IPs when exposing directly to the internet. Host is validated on every request, including `/health` and `OPTIONS`. |
| `instances[].model_id` / `instances[].description` | Optional overrides for the canonical model ID and description text. |

## Operating and managing

```bash
# Validate config and print an engine/instance summary
python3 splash-proxy.py check

# Run the daemon (default subcommand); optional --api-key / --allowed-host override this run
python3 splash-proxy.py run
python3 splash-proxy.py run --api-key "your-secret-key" --allowed-host llm.example.com
# Or put the API key in the environment (default variable: SPLASH_PROXY_API_KEY)
SPLASH_PROXY_API_KEY="your-secret-key" python3 splash-proxy.py run

# Query/control the running splash-proxy through its local admin API
python3 splash-proxy.py status
python3 splash-proxy.py start <instance-name>
python3 splash-proxy.py stop <instance-name>
python3 splash-proxy.py restart <instance-name>
```

`--config /path/to/config.json` selects the configuration file; `SPLASH_PROXY_CONFIG` also works. Control commands talk to the router's admin API on local `127.0.0.1`.

HTTP management API (under the router root by default):

- `GET /admin/instances` (same as `GET /status`): instance list, state, PIDs, internal ports, `residents`, `disabled`, `max_live_instances`
- `POST /admin/instances/{name}/start`: clear disabled and load/switch to the instance
- `POST /admin/instances/{name}/stop`: kill the instance process and mark it disabled
- `POST /admin/instances/{name}/restart`: kill and reload the instance

`active` is the most-recently-used resident instance; `running` lists all currently live instances.

**Authentication and exposure**: splash-proxy has its own API key and Host allow-list, so it can be exposed directly to a LAN or the public internet:

- Supply the API key via `Authorization: Bearer <key>` or `x-api-key: <key>`; if both are provided, both must match. If neither `security.api_key` nor its environment variable is configured, no key is required.
- With an API key configured, every endpoint requires it except `GET /health` and `OPTIONS`, including `/`, `/status`, `/admin/*`, `/v1/*` and optional per-instance direct ports.
- The Host allow-list is always enforced; a Host not in `security.allowed_hosts` gets 403 even when no API key is configured.
- If a listener binds a non-loopback address without an API key, a security warning is logged at startup.
- Control CLI commands read the API key from config or the environment and send it automatically; if you only pass `run --api-key`, also set `SPLASH_PROXY_API_KEY` (or put it in config), otherwise control commands will be rejected.
- If an authenticating reverse proxy sits in front, you can configure only `allowed_hosts` in splash-proxy and leave `api_key` empty, letting the proxy enforce auth. Any external path prefix is entirely the reverse proxy's concern; splash-proxy only needs to know its own listen port and never needs a public address or prefix.

## OpenAI-compatible routes

The direct router base URL is `http://<host>:8325/v1`; when mounted under a path prefix by a reverse proxy, the external base URL is `<proxy-address>/<prefix>/v1`, and that prefix is the reverse proxy's concern. Missing `/v1` (for example `/models`, `/chat/completions`) is also accepted.

- `GET /v1/models` lists every configured instance's models (without triggering a load); already-activated models include cached capability metadata such as `context_length`, `reasoning`, `vision` and `limits`. `GET /v1/models/{id}` looks up one model by canonical ID or alias.
- **All other OpenAI / Splash endpoints are forwarded generically**, with no endpoint allow-list:
  - the instance is selected from `model` in the JSON request body or query string; canonical names, upstream model names, `--served-model-name` values and `aliases` are accepted case-insensitively;
  - except for the locally handled `/v1/models`, any `/v1/*` path with its method, query string, headers and body is forwarded as-is; Splash's non-`/v1` endpoints (such as `/tokenize` and `/apply-template`) keep their original paths too;
  - every other body field (`stream`, `temperature`, `reasoning_effort`, `max_tokens`, tools, multimodal inputs, unknown extension fields, etc.) is untouched; only `model` is rewritten to the instance's `response_model` when it is an alias Splash does not understand;
  - endpoints without a model (for example `/v1/memory/release`, `GET /v1/responses/{id}`) go to the most recently used instance;
  - SSE responses are streamed byte-for-byte without buffering.
- Errors use OpenAI's error envelope: unknown model 404 `model_not_found`; missing `model` on generation endpoints 400 `missing_model`; invalid JSON 400 `invalid_json`; stopped instance 503 `model_disabled`; activation failure 503 `model_activation_failed`; unreachable upstream 502 `upstream_unavailable`.
- Local/landing endpoints: `GET /health`, `GET /status`, `GET /` (HTML landing page, or a JSON summary with `Accept: application/json`).

## License

MIT © [zyd232](LICENSE)

