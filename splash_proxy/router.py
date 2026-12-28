"""OpenAI-compatible HTTP router, admin API and landing page."""
import html
import json
import logging
from http.server import BaseHTTPRequestHandler
from string import Template
from urllib.parse import parse_qs, unquote, urlsplit

from .http import (BadRequest, QuietHTTPServer, UpstreamConnectError, forward,
                   openai_error, read_body, send_json)
from .security import SecurityError, SecurityPolicy
from .supervisor import (ActivationError, InstanceDisabled, SupervisorError,
                         UnknownInstance)

log = logging.getLogger(__name__)

# Paths whose request body must carry a model. Unknown/new endpoints are still
# forwarded generically: if they carry a model we route by it, otherwise they
# go to the currently active/default instance.
MODEL_REQUIRED_PATHS = {
    "/v1/chat/completions",
    "/v1/chat/completions/count_tokens",
    "/v1/completions",
    "/v1/responses",
    "/v1/messages",
    "/v1/messages/count_tokens",
    "/v1/judgments",
    "/v1/systemone",
}

# Splash exposes a couple of endpoints outside /v1; do not prepend /v1 to them.
SPLASH_NON_V1_PATHS = {"/tokenize", "/apply-template", "/metrics"}


def normalize_api_path(path):
    if not path or path == "/":
        return "/"
    if not path.startswith("/"):
        path = "/" + path
    if path == "/v1" or path.startswith("/v1/"):
        return path
    if path in SPLASH_NON_V1_PATHS:
        return path
    return "/v1" + path


def _landing_page(registry, policy, active=None):
    rows = []
    for inst in registry.instances:
        obj = registry.model_object(inst)
        aliases = ", ".join(html.escape(a) for a in obj.get("aliases", [])) or "—"
        state = "（当前驻留）" if inst.name == active else ""
        rows.append(
            "<tr><td><code>%s</code><br><small>%s</small></td>"
            "<td><code>%s</code></td><td>%s</td><td>%s</td></tr>"
            % (html.escape(inst.model_id), state,
               html.escape(inst.upstream_model), aliases,
               html.escape(inst.name))
        )
    example_model = registry.instances[0].model_id if registry.instances else "model-id"
    return Template("""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>splash-proxy · OpenAI Compatible Gateway</title>
<style>
body{font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
margin:0;padding:2rem;background:#f6f7f9;color:#1f2328}
main{max-width:920px;margin:0 auto;background:#fff;border:1px solid #d8dee4;
border-radius:12px;padding:1.5rem 2rem}
h1{font-size:1.35rem;margin:.2rem 0 1rem} code,pre{font-family:ui-monospace,
SFMono-Regular,Menlo,monospace} code{background:#f0f2f5;padding:.1rem .3rem;
border-radius:4px} pre{background:#f6f8fa;border:1px solid #d8dee4;border-radius:8px;
padding:1rem;overflow:auto;font-size:13px} table{border-collapse:collapse;
width:100%;margin:1rem 0} th,td{border-bottom:1px solid #e6e9ed;padding:.55rem .4rem;
text-align:left;vertical-align:top;font-size:14px} th{color:#57606a;font-weight:600}
small{color:#57606a} a{color:#0969da} .muted{color:#57606a;font-size:13px}
</style></head><body><main>
<h1>splash-proxy · OpenAI Compatible Gateway</h1>
<p>OpenAI Compatible 端点位于本页面路径下的 <code>v1</code>（例如
<code>v1/chat/completions</code>）；也兼容省略 <code>v1</code> 的
<code>chat/completions</code>。对外前缀与鉴权由前置反向代理/网关负责；
splash-proxy 默认只监听自己的回环地址。</p>
<table><thead><tr><th>模型 ID</th><th>上游模型</th><th>可用别名</th><th>实例</th>
</tr></thead><tbody>$rows</tbody></table>
<p>模型列表：<code>GET v1/models</code>（或 <code>GET models</code>）<br>
状态：<code>GET status</code>　实例管理：<code>GET admin/instances</code></p>
<pre>curl $BASE_URL/v1/chat/completions \\
  -H "Content-Type: application/json" \\
  -d '{"model":"$example_model","messages":[{"role":"user","content":"hello"}],"stream":true}'</pre>
<p class="muted">请求体（或查询串）里的 <code>model</code> 用于选择 Splash 实例；其余
所有 OpenAI/Splash 端点与参数（<code>stream</code>、<code>reasoning_effort</code>、
<code>max_tokens</code>、tools、多模态、额外字段等）原样透传给对应的 Splash 实例。
不同模型的请求按 LRU 触发切换；当前存活实例上限为 $max_live。
管理接口：<code>POST admin/instances/{name}/start|stop|restart</code>。</p>
</main></body></html>""").safe_substitute(
        rows="".join(rows), example_model=html.escape(example_model),
        max_live=policy.max_live_instances)


class RouterHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "splash-proxy-router"

    def log_message(self, fmt, *args):
        log.debug("router: %s", fmt % args)

    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_OPTIONS(self):
        self._dispatch("OPTIONS")

    def _dispatch(self, method):
        try:
            raw_path = urlsplit(self.path).path or "/"
            self.server.security.check(self.headers, method, raw_path,
                                       public_paths={"/health"})
        except SecurityError as e:
            openai_error(self, e.status, str(e), err_type=e.err_type, code=e.code)
            return
        try:
            self._route_request(method)
        except (BrokenPipeError, ConnectionResetError):
            log.debug("client disconnected during %s %s", method, self.path)
        except BadRequest as e:
            openai_error(self, e.status, str(e))
        except Exception as e:
            log.exception("router error on %s %s: %s", method, self.path, e)
            try:
                openai_error(self, 500, "splash-proxy internal error: %s" % e,
                             err_type="server_error", code="internal_error")
            except Exception:
                pass

    def _landing(self, method):
        if method not in ("GET", "HEAD"):
            openai_error(self, 405, "method not allowed", code="method_not_allowed")
            return
        server = self.server
        accept = self.headers.get("Accept", "")
        if "application/json" in accept and "text/html" not in accept:
            send_json(self, 200, {
                "service": "splash-proxy",
                "endpoint": "/v1",
                "compatible_endpoint": "/",
                "models": [server.registry.model_object(i) for i in server.registry.instances],
                "links": {
                    "models": "/v1/models",
                    "chat_completions": "/v1/chat/completions",
                    "status": "/status",
                    "admin_instances": "/admin/instances",
                },
            })
            return
        status = server.supervisor.status()
        page = _landing_page(server.registry, server.config.policy,
                             active=status.get("active"))
        body = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if method != "HEAD":
            self.wfile.write(body)
            self.wfile.flush()
        self.close_connection = True

    def _admin(self, method, path, body):
        if method not in ("POST",):
            openai_error(self, 405, "method not allowed", code="method_not_allowed")
            return
        rest = path[len("/admin/instances/"):]
        parts = rest.split("/")
        if len(parts) != 2 or not parts[0] or parts[1] not in ("start", "stop", "restart"):
            openai_error(self, 404, "not found", code="not_found")
            return
        name = unquote(parts[0])
        action = parts[1]
        supervisor = self.server.supervisor
        try:
            if action == "start":
                supervisor.start_instance(name)
            elif action == "stop":
                supervisor.stop_instance(name)
            else:
                supervisor.restart_instance(name)
            send_json(self, 200, {"ok": True, "instance": supervisor.instance_status(name)})
        except UnknownInstance as e:
            openai_error(self, 404, str(e), code="instance_not_found")
        except ActivationError as e:
            openai_error(self, 503, str(e), err_type="server_error",
                         code="activation_failed")
        except InstanceDisabled as e:
            openai_error(self, 409, str(e), code="instance_disabled")
        except SupervisorError as e:
            openai_error(self, 409, str(e), code="instance_error")

    def _route_request(self, method):
        split = urlsplit(self.path)
        raw_path = split.path or "/"
        if not raw_path.startswith("/"):
            raw_path = "/" + raw_path
        query = ("?" + split.query) if split.query else ""
        server = self.server

        if method == "OPTIONS":
            self.send_response(204)
            self.send_header("Allow", "GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return

        if raw_path == "/":
            self._landing(method)
            return
        if raw_path == "/health":
            send_json(self, 200, {
                "status": "ok",
                "service": "splash-proxy",
                "models": [i.model_id for i in server.registry.instances],
            })
            return
        if raw_path == "/status" or raw_path == "/admin/status":
            send_json(self, 200, server.supervisor.status())
            return
        if raw_path in ("/admin/instances", "/admin/instances/"):
            if method not in ("GET", "HEAD"):
                openai_error(self, 405, "method not allowed", code="method_not_allowed")
                return
            send_json(self, 200, server.supervisor.status())
            return
        if raw_path.startswith("/admin/instances/"):
            body = read_body(self, server.config.router.max_request_bytes)
            self._admin(method, raw_path, body)
            return

        path = normalize_api_path(raw_path)
        if path in ("/v1/models", "/v1/models/"):
            if method not in ("GET", "HEAD"):
                openai_error(self, 405, "method not allowed", code="method_not_allowed")
                return
            send_json(self, 200, server.registry.list_models())
            return
        if path.startswith("/v1/models/"):
            if method not in ("GET", "HEAD"):
                openai_error(self, 405, "method not allowed", code="method_not_allowed")
                return
            requested = unquote(path[len("/v1/models/"):])
            inst = server.registry.resolve(requested)
            if inst is None:
                openai_error(self, 404, "model %r not found" % requested,
                             param="model", code="model_not_found")
                return
            send_json(self, 200, server.registry.model_object(inst))
            return

        # Generic OpenAI/Splash passthrough. We only intercept model selection;
        # every other endpoint, query string, header and parameter is forwarded.
        body = read_body(self, server.config.router.max_request_bytes)
        payload = None
        model = None
        parsed_ok = True
        if body:
            try:
                parsed = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                parsed = None
                parsed_ok = False
            if isinstance(parsed, dict):
                payload = parsed
                if "model" in parsed:
                    model = parsed.get("model")
        if model is None and split.query:
            qs = parse_qs(split.query, keep_blank_values=True)
            if qs.get("model"):
                model = qs["model"][0]

        if model is not None:
            if not isinstance(model, str) or not model.strip():
                openai_error(self, 400, "model must be a non-empty string",
                             param="model", code="invalid_model")
                return
            inst = server.registry.resolve(model)
            if inst is None:
                available = ", ".join(i.model_id for i in server.registry.instances)
                openai_error(self, 404,
                             "model %r not found; available: %s" % (model, available),
                             param="model", code="model_not_found")
                return
            log.info("llm %s %s model=%s -> %s", method, path, model, inst.name)
        elif path in MODEL_REQUIRED_PATHS:
            if body and not parsed_ok:
                openai_error(self, 400, "request body must be a JSON object",
                             param="model", code="invalid_json")
            else:
                openai_error(self, 400, "missing required field 'model'",
                             param="model", code="missing_model")
            return
        else:
            name = server.supervisor.default_name()
            if name is None:
                openai_error(self, 503, "no enabled Splash instance is configured",
                             err_type="server_error", code="no_enabled_instance")
                return
            inst = server.config.by_name[name]
            log.info("llm %s %s (no model) -> %s", method, path, inst.name)

        try:
            entry = server.supervisor.ensure_active(inst.name)
        except InstanceDisabled as e:
            openai_error(self, 503, str(e), err_type="server_error",
                         param="model", code="model_disabled")
            return
        except (ActivationError, SupervisorError) as e:
            log.error("activate %s for llm failed: %s", inst.name, e)
            openai_error(self, 503,
                         "splash-proxy: failed to activate model %r: %s"
                         % (inst.model_id, e),
                         err_type="server_error", param="model",
                         code="model_activation_failed")
            return

        # Splash only understands its own model names; rewrite alias -> response_model.
        if isinstance(payload, dict) and model is not None:
            target = inst.response_model
            if payload.get("model") != target:
                payload["model"] = target
                body = json.dumps(payload, ensure_ascii=False,
                                  separators=(",", ":")).encode("utf-8")

        try:
            forward(entry.port, method, path + query, list(self.headers.items()),
                    body, self.wfile)
        except UpstreamConnectError as e:
            log.error("llm forward to %s failed: %s", inst.name, e)
            openai_error(self, 502, "splash-proxy: upstream unavailable: %s" % e,
                         err_type="server_error", code="upstream_unavailable")
        self.close_connection = True


class RouterServer(QuietHTTPServer):
    def __init__(self, address, config, registry, supervisor, security=None):
        self.config = config
        self.registry = registry
        self.supervisor = supervisor
        self.security = security or SecurityPolicy.from_config(config)
        super().__init__(address, RouterHandler)
