"""The ``/mcp`` endpoint (served only by daphne-mcp, see ``hub_mcp.asgi``).

Never cookie-authenticated: the URL conf is only mounted by daphne-mcp, whose
handler runs no middleware, and the view reads nothing but the bearer token.
Each request is checked in order (disabled → network → method → Accept → size
→ token → rate → JSON-RPC) and writes exactly one audit row.
"""
import logging
import os
import threading
import time

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import RequestDataTooBig
from django.db import DatabaseError, connections
from django.http import HttpResponse, JsonResponse

from . import config, netguard, protocol, registry, tokens
from .models import McpAuditEntry
from .ratelimit import RETRY_AFTER, limiter
from .redact import Scrubber

log = logging.getLogger(__name__)

MAX_BODY = 256 * 1024
THROTTLE_EVERY = 60.0
THROTTLED = ("unauthenticated", "refused_network", "rate_limited", "rejected")
_throttle = {}
_throttle_lock = threading.Lock()


def _throttled(key, now=None):
    """Whether an audit row for ``key`` was written in the last minute (and note this one)."""
    now = time.monotonic() if now is None else now
    with _throttle_lock:
        if len(_throttle) > 4096:
            for k in [k for k, at in _throttle.items() if now - at >= THROTTLE_EVERY]:
                del _throttle[k]
        last = _throttle.get(key)
        if last is not None and now - last < THROTTLE_EVERY:
            return True
        _throttle[key] = now
        return False


def reset():
    with _throttle_lock:
        _throttle.clear()


class Call:
    """What one request did, for its audit row."""

    def __init__(self, request):
        self.started = time.monotonic()
        ip = netguard.peer(request)
        self.ip = str(ip) if ip is not None else None
        self.client = None
        self.method = ""
        self.tool = ""
        self.target = ""
        self.args = None
        self.outcome = "rejected"
        self.detail = ""
        self.result_bytes = 0
        self.audit = True
        self.scrubber = None

    def write(self):
        if not self.audit:
            return
        if self.outcome in THROTTLED and _throttled((self.outcome, self.ip, getattr(self.client, "pk", None))):
            return
        scrubber = self.scrubber or Scrubber()
        try:
            McpAuditEntry.objects.create(
                client=self.client, ip=self.ip, method=self.method[:40], tool=self.tool[:60],
                target=scrubber.text(self.target)[:160],
                args=scrubber.args(self.args) if self.args is not None else None,
                outcome="error" if self.outcome == "rejected" else self.outcome,
                detail=scrubber.text(self.detail)[:300], result_bytes=self.result_bytes,
                duration_ms=int((time.monotonic() - self.started) * 1000))
        except Exception:  # noqa: BLE001 - the response still goes out; the failure is logged
            log.exception("couldn't write the MCP audit row")


def _plain(status, body, **headers):
    resp = HttpResponse(body, status=status, content_type="text/plain; charset=utf-8")
    for name, value in headers.items():
        resp[name.replace("_", "-")] = value
    return resp


def _json(status, value, **headers):
    resp = HttpResponse(protocol.dumps(value), status=status, content_type="application/json")
    for name, value in headers.items():
        resp[name.replace("_", "-")] = value
    return resp


def _accepts_json(request):
    accept = request.META.get("HTTP_ACCEPT", "")
    kinds = {part.split(";")[0].strip().lower() for part in accept.split(",")}
    return bool(kinds & {"application/json", "application/*", "*/*"})


def _unauthorized():
    resp = JsonResponse({"error": "invalid_token"}, status=401)
    resp["WWW-Authenticate"] = 'Bearer realm="bdh-mcp"'
    return resp


def _fit(payload, limit):
    """``payload`` (a dict) trimmed until its JSON fits ``limit`` bytes: the longest list is cut from the end."""
    text = protocol.dumps(payload)
    if len(text.encode()) <= limit or not isinstance(payload, dict):
        return text
    payload = dict(payload, truncated=True)
    lists = [k for k, v in payload.items() if isinstance(v, list) and v]
    while lists:
        key = max(lists, key=lambda k: len(protocol.dumps(payload[k])))
        payload[key] = payload[key][:-max(1, len(payload[key]) // 8)]
        text = protocol.dumps(payload)
        if len(text.encode()) <= limit:
            return text
        lists = [k for k, v in payload.items() if isinstance(v, list) and v]
    return protocol.dumps({"truncated": True, "error": "result too large"})


def _call_tool(call, message, client, token):
    params = message.get("params") or {}
    name = params.get("name")
    args = params.get("arguments") or {}
    call.tool = name if isinstance(name, str) else ""
    call.args = args
    if isinstance(args, dict) and isinstance(args.get("app"), str):
        call.target = args["app"]
    tool = registry.get(name) if isinstance(name, str) else None
    if tool is None:
        call.outcome, call.detail = "error", "unknown tool"
        return protocol.error(message["id"], protocol.METHOD_NOT_FOUND, f"unknown tool {name!r}")
    if tool.scope not in client.scopes:
        call.outcome, call.detail = "denied", f"scope {tool.scope}"
        return protocol.error(message["id"], protocol.SCOPE_DENIED, f"this token lacks the {tool.scope} scope")
    scrubber = call.scrubber
    try:
        clean = registry.validate(tool.input_schema, args)
        if getattr(tool.handler, "wants_scrubber", False):
            value = tool.handler(clean, scrubber)
        else:
            value = tool.handler(clean)
        text = _fit(scrubber.result(value), tool.max_bytes)
        is_error = False
        call.outcome = "ok"
    except registry.ToolError as exc:
        text = protocol.dumps({"error": scrubber.text(exc)})
        is_error = True
        call.outcome, call.detail = "error", str(exc)
    except Exception as exc:  # noqa: BLE001 - a tool bug is the model's problem to report, not a 500
        log.exception("MCP tool %s failed", tool.name)
        text = protocol.dumps({"error": f"internal error ({type(exc).__name__})"})
        is_error = True
        call.outcome, call.detail = "error", f"{type(exc).__name__}: {exc}"
    call.result_bytes = len(text.encode())
    return protocol.result(message["id"], protocol.tool_result(text, is_error))


def _dispatch(call, message, client, token):
    method = message["method"]
    msg_id = message["id"]
    if method == "initialize":
        call.outcome = "ok"
        return protocol.result(msg_id, protocol.initialize_result(message.get("params"), os.environ.get("HUB_BUILD")))
    if method == "ping":
        call.outcome = "ok"
        return protocol.result(msg_id, {})
    if method == "tools/list":
        call.outcome = "ok"
        return protocol.result(msg_id, {"tools": [t.describe() for t in registry.allowed(client.scopes)]})
    if method == "tools/call":
        return _call_tool(call, message, client, token)
    call.outcome, call.detail = "error", "unknown method"
    return protocol.error(msg_id, protocol.METHOD_NOT_FOUND, f"unknown method {method!r}")


def serve(request):
    """The whole request, synchronously (DB and tools)."""
    try:
        if not config.enabled():
            return _plain(404, "Not Found")
    except DatabaseError:
        log.exception("MCP: database unavailable")
        return _plain(503, "Service Unavailable")
    call = Call(request)
    try:
        return _serve(request, call)
    finally:
        call.write()


def _serve(request, call):
    why = netguard.check(request)
    if why:
        call.method, call.outcome, call.detail = "network", "refused_network", why
        return _plain(403, "Forbidden")
    if request.method != "POST":
        call.method, call.detail = request.method[:40], f"method {request.method} not allowed"
        return _plain(405, "Method Not Allowed", Allow="POST")
    if not _accepts_json(request):
        call.method, call.detail = "http", "Accept lacks application/json"
        return _plain(406, "Accept must include application/json")
    try:
        length = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    if length > MAX_BODY:
        call.method, call.detail = "http", f"body of {length} bytes"
        return _plain(413, "Request Entity Too Large")
    try:
        body = request.body
    except RequestDataTooBig:
        call.method, call.detail = "http", "body too large"
        return _plain(413, "Request Entity Too Large")
    if len(body) > MAX_BODY:
        call.method, call.detail = "http", f"body of {len(body)} bytes"
        return _plain(413, "Request Entity Too Large")

    token = tokens.bearer(request.META.get("HTTP_AUTHORIZATION"))
    client, reason, known = tokens.verify(token)
    if client is None:
        call.method, call.outcome, call.detail, call.client = "auth", "unauthenticated", reason, known
        return _unauthorized()
    call.client = client
    call.scrubber = Scrubber(extra=[(token, "mcp_token")])
    tokens.touch(client, call.ip)
    if not limiter.allow_client(client.pk):
        call.method, call.outcome, call.detail = "http", "rate_limited", "5/s per client"
        return _json(429, protocol.error(None, protocol.RATE_LIMITED, "rate limited"), Retry_After=RETRY_AFTER)

    try:
        message = protocol.parse(body)
    except protocol.ProtocolError as exc:
        call.method, call.outcome, call.detail = "jsonrpc", "error", exc.message
        return _json(exc.status, protocol.error(exc.msg_id, exc.code, exc.message))
    call.method = message.get("method", "response") if isinstance(message.get("method"), str) else "response"
    if not protocol.is_request(message):
        call.outcome = "ok"
        return HttpResponse(status=202)
    version = request.META.get("HTTP_MCP_PROTOCOL_VERSION")
    if message["method"] != "initialize" and version is not None and version not in protocol.SUPPORTED:
        call.outcome, call.detail = "error", f"protocol version {version[:20]}"
        return _json(400, protocol.error(message["id"], protocol.INVALID_REQUEST,
                                         f"unsupported MCP-Protocol-Version {version[:20]!r}"))
    return _json(200, _dispatch(call, message, client, token))


def _serve_closing(request):
    try:
        return serve(request)
    finally:
        if not getattr(settings, "MCP_THREAD_SENSITIVE", False):
            # Pool threads aren't request threads: Django won't close their connections.
            connections.close_all()


async def endpoint(request):
    """Tools may wait on apps and the network, so requests run on pool threads, not
    the one thread Django gives sync code (tests run them there, for the test DB)."""
    thread_sensitive = getattr(settings, "MCP_THREAD_SENSITIVE", False)
    return await sync_to_async(_serve_closing, thread_sensitive=thread_sensitive)(request)


endpoint.csrf_exempt = True
