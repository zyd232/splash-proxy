# splash-proxy

[English](README.md) | 中文

Splash 官方仓库：[incoai/splash](https://github.com/incoai/splash)

> **一实例一模型，一端点服务全部。**
>
> splash-proxy 把每个配置好的 [Splash](https://github.com/incoai/splash) 实例变成一个可选模型，统一挂在一个 OpenAI 兼容端点后面。客户端像使用云端 router 一样查询 `/v1/models`、按模型名调用 `/v1/chat/completions`，而实例的加载、切换与回收全部由 splash-proxy 在底层接管。

一个 splash-proxy 进程负责：

- 从 `config.json` 读取 Splash 引擎路径、实例启动参数和运行策略；
- 按需启动、停止、重启 Splash 实例，在实例崩溃后自动重新拉起；
- 管理同时存活的 Splash 实例上限（`policy.max_live_instances`），超限按 LRU 淘汰；
- 对客户端提供 `/v1/*` OpenAI Compatible 路由、模型列表和管理 API；
- 所有 Splash 子进程只监听内部回环端口，由 splash-proxy 统一对外转发。

只需要为 splash-proxy 配置一个系统服务/开机自启动项，不需要为每个 Splash 实例单独配置守护进程。

## 环境要求

- Python >= 3.9
- 无第三方依赖，仅使用 Python 标准库；`requirements.txt` 只包含说明注释，可用于 `pip install -r requirements.txt`（不会安装任何包）。

## 快速开始

```bash
cp config.example.json config.json
# 编辑 config.json：填入 Splash 引擎路径、模型路径、端口等
python3 splash-proxy.py check
python3 splash-proxy.py run
```

`config.json` 含有本地路径，模板见 `config.example.json`。

交给系统服务管理器时，只需要把启动命令指向这一个入口：

```text
<python> /path/to/splash-proxy/splash-proxy.py run
```

工作目录可以任意（相对路径都以 `config.json` 所在目录为基准）。`run` 是默认子命令，也可以省略。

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

字段说明：

| 字段 | 说明 |
|---|---|
| `engine.path` | Splash 引擎可执行文件路径；支持 `~/...`，相对路径以 `config.json` 所在目录为基准。 |
| `engine.base_args` | 所有实例共享的前置子命令（例如 `["serve"]`）。 |
| `engine.env` / `instances[].env` | 环境变量，实例级会覆盖引擎级。`SPLASH_DATA_DIR` 是 Splash 引擎原生环境变量，Splash 要求绝对路径；splash-proxy 只负责展开 `~`。 |
| `engine.health` | 默认健康检查；实例可以通过 `instances[].health` 覆盖。 |
| `instances[].args` | Splash 的启动参数。`--port` / `--host` 不允许写在这里，由 splash-proxy 根据 `upstream_port`（或自动分配的空闲端口）统一追加并绑定回环地址。splash-proxy 始终以 `Host: 127.0.0.1:<upstream_port>` 访问实例，而 Splash 默认允许回环 Host，因此不需要在 `args` 中配置公网 `--allowed-host`；实例的对外暴露与 Host 校验由 splash-proxy 统一接管。 |
| `instances[].upstream_port` | Splash 子进程实际监听的内部端口；省略时自动分配空闲端口。显式配置时校验端口冲突。 |
| `instances[].port` | **可选**的额外直连监听端口；省略则该实例不额外监听端口，只能通过 router 访问。若配置，splash-proxy 会永久监听该端口并反代到内部端口。 |
| `instances[].bind_host` | **可选**，仅对配置了 `instances[].port` 的实例生效；覆盖 `proxy.bind_host`，让不同实例可以绑定到不同网卡/IP（例如 A 监听 `127.0.0.1:8320`，B 监听 `192.168.1.10:8321`）。未设置时使用 `proxy.bind_host`。 |
| `instances[].priority` | 优先级；启动时的默认实例按最近使用顺序选择，没有历史时选优先级最高者。 |
| `instances[].aliases` | 额外模型别名；`name`、`--model`、`--served-model-name` 自动成为别名。规范模型 ID 默认取 `name`，可用 `model_id` 显式覆盖。 |
| `--served-model-name` / `--announce-served-name` | 规范模型名放在第一个 `--served-model-name` 并带 `--announce-served-name`，Splash 才会在响应里回显该名称；旧短名可作为后续 `--served-model-name` 保留为别名。 |
| `proxy.bind_host` | 可选的实例直连端口（`instances[].port`）的默认监听地址，默认 `127.0.0.1`。当前配置未启用任何实例直连端口时，它没有监听用途；它不影响 `router` 监听，也不改变 Splash 子进程的监听地址（子进程始终绑定 `127.0.0.1:<upstream_port>`）。 |
| `proxy.state_file` / `proxy.logs_dir` | 相对 `config.json` 所在目录解析。状态文件为 JSON，记录最近使用顺序和已停止实例；显式 `stop` 的实例在服务重启后仍保持停止，直到 `start`。 |
| `policy.max_live_instances` | 同时存活的 Splash 实例上限，必须 ≥ 1。`1` 表示单活；`2` 表示最多两个实例同时常驻。超过上限时按最近最少使用（LRU）淘汰。启动时只拉起最近使用（或优先级最高）的一个实例，其余在首次请求时按需加载。 |
| `policy.start_initial` | 启动时是否自动拉起初始实例。 |
| `policy.auto_restart` | 驻留实例进程崩溃后是否自动重新拉起。 |
| `policy.stop_grace_s` | 收到 SIGTERM 后的等待宽限时间（秒），超时后强制杀死进程。 |
| `router.enabled` / `host` / `port` | OpenAI 路由监听；默认 `127.0.0.1:8325`。 |
| `router.max_request_bytes` | 请求体大小上限。 |
| `security.api_key` / `security.api_key_env` | 可选的 API key。`api_key` 非空时直接使用；否则读取 `api_key_env` 指向的环境变量（默认 `SPLASH_PROXY_API_KEY`）。为空表示不校验 API key。key 只能包含可见 ASCII 字符。 |
| `security.allowed_hosts` | Host 请求头白名单（主机名或 IP，不带端口）。默认空列表表示只允许回环 Host（`localhost`、`127.0.0.1`、`::1` 以及监听地址自身）；直接从公网访问时请把公网域名/IP 填进来。每次请求都会校验 Host（包括 `/health` 与 OPTIONS）。 |
| `instances[].model_id` / `instances[].description` | 可选，覆盖规范模型 ID 和说明文字。 |

## 运行与管理

```bash
# 校验配置并打印引擎/实例摘要
python3 splash-proxy.py check

# 运行守护进程（默认子命令）；可选 --api-key / --allowed-host 覆盖本次运行的配置
python3 splash-proxy.py run
python3 splash-proxy.py run --api-key "your-secret-key" --allowed-host llm.example.com
# 也可以把 API key 放在环境变量里（默认变量名 SPLASH_PROXY_API_KEY）
SPLASH_PROXY_API_KEY="your-secret-key" python3 splash-proxy.py run

# 通过本机管理 API 查询/控制正在运行的 splash-proxy
python3 splash-proxy.py status
python3 splash-proxy.py start <实例名>
python3 splash-proxy.py stop <实例名>
python3 splash-proxy.py restart <实例名>
```

`--config /path/to/config.json` 可以指定配置文件，也可用环境变量 `SPLASH_PROXY_CONFIG`。控制类命令通过 router 的管理 API 与本机 127.0.0.1 通信。

HTTP 管理接口（默认在 router 根路径下）：

- `GET /admin/instances`（同 `GET /status`）：实例列表、运行状态、PID、内部端口、`residents`、`disabled`、`max_live_instances`
- `POST /admin/instances/{name}/start`：取消 disabled 并加载/切换到该实例
- `POST /admin/instances/{name}/stop`：杀掉该实例进程并标记为 disabled
- `POST /admin/instances/{name}/restart`：杀掉并重新加载该实例

`active` 表示最近使用的驻留实例；`running` 列出当前存活的所有实例。

**鉴权与暴露说明**：splash-proxy 支持自己的 API key 和 Host 白名单，适合直接暴露在公网或局域网：

- API key 通过 `Authorization: Bearer <key>` 或 `x-api-key: <key>` 传入；如果同时提供，两者都必须匹配。未配置 `security.api_key`（及对应环境变量）时不校验 key。
- 配置了 API key 后，除 `GET /health` 和 `OPTIONS` 外的所有接口都要求 key，包括 `/`、`/status`、`/admin/*`、`/v1/*` 以及可选的实例直连端口。
- Host 白名单始终生效；不在 `security.allowed_hosts` 中的 Host 会被返回 403，即使没有配置 API key。
- 如果监听地址不是回环且未配置 API key，启动时会打印安全警告。
- 控制类 CLI 命令会从配置或环境变量读取 API key 并自动携带；如果只在 `run --api-key` 中临时指定，请同时设置 `SPLASH_PROXY_API_KEY`（或写入配置），否则 CLI 控制命令会被拒绝。
- 如果你的部署前面还有带鉴权的反向代理，可以只在 splash-proxy 配置 `allowed_hosts` 而把 `api_key` 留空，由反向代理把关；对外路径前缀完全由反向代理决定，splash-proxy 只关心自己的监听端口，不需要配置任何外网地址或前缀。

## OpenAI Compatible 路由

直连 router 时的 Base URL 是 `http://<host>:8325/v1`；如果经反向代理挂载在某个路径前缀下，外部 Base URL 就是 `<反向代理地址>/<前缀>/v1`，该前缀由反向代理负责，splash-proxy 无需感知。忘记写 `/v1` 时（如 `/models`、`/chat/completions`）也会自动兼容。

- `GET /v1/models` 返回所有配置实例的模型列表（不触发加载）；已激活过的模型会附带缓存的 `context_length`、`reasoning`、`vision`、`limits` 等能力字段。`GET /v1/models/{id}` 可按规范名或别名查询单个模型。
- **其他所有 OpenAI / Splash 端点都做通用透传**，不设端点白名单：
  - 解析请求体 JSON 或查询串里的 `model` 选择实例；支持规范名、上游模型名、`--served-model-name`、`aliases`，大小写不敏感；
  - 除 `/v1/models` 本地处理外，任意 `/v1/*` 路径及其方法、查询串、请求头和请求体原样转发；Splash 的非 `/v1` 端点（如 `/tokenize`、`/apply-template`）也保留原路径；
  - 请求体里的其他字段（`stream`、`temperature`、`reasoning_effort`、`max_tokens`、tools、多模态、未知扩展字段等）不改动；只有 `model` 是别名、Splash 不认识时才改写成其 `response_model`；
  - 没有 `model` 的控制/检索类接口（如 `/v1/memory/release`、`GET /v1/responses/{id}`）交给当前最近使用的实例；
  - SSE 响应按字节流式转发，不缓冲。
- 错误响应为 OpenAI 错误信封：未知模型 404 `model_not_found`；生成类接口缺 `model` 400 `missing_model`；非法 JSON 400 `invalid_json`；实例被 stop 503 `model_disabled`；激活失败 503 `model_activation_failed`；上游不可达 502 `upstream_unavailable`。
- 本地/说明接口：`GET /health`、`GET /status`、`GET /`（HTML 说明页或带 `Accept: application/json` 的 JSON 摘要）。

## 许可证

MIT © [zyd232](LICENSE)

