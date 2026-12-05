"""The hub's front door: one ASGI app on every port daphne listens on.

``scope["server"][1]`` (the listener's port) picks what serves a request:

* the hub port (8000) and anything unknown: the hub itself, except ``/_broker``;
* the broker port (``BROKER_PORT``, 8099, bound to the docker bridge only):
  ``/_broker/`` over HTTP and nothing else;
* an app port (``APP_PORT_BASE`` + n): a reverse proxy to that app's container.

The proxy is the only way in to an app. It forwards only the app's own cookies,
drops ``Authorization`` and any ``X-BDH-*`` headers, and signs who the visitor
is (from the hub's session cookie) with the app's token. Responses may only
set the app's own cookies and may only be framed by the hub.

Before anything reaches an app (or wakes it), the visitor is resolved once,
fresh, and checked with ``hub.guest_access.allowed`` (#469): a guest asking
for an app that isn't shared with guests gets a plain 404 (a websocket is
closed before it is accepted). That same principal signs the request. Open
websockets and streaming responses are re-checked every
``guest_access.RECHECK_EVERY`` seconds and closed (4403) once access is gone.
"""
import asyncio
import logging
from http.cookies import SimpleCookie

import httpx
from asgiref.sync import sync_to_async
from bdh_sdk.identity import signed_headers
from django.conf import settings
from django.http.request import validate_host
from django.utils.encoding import escape_uri_path, iri_to_uri

from hub import guest_access

from . import conf, lifecycle, names, push, remote, starting

log = logging.getLogger(__name__)

MAX_BODY = 16 * 1024 * 1024
TIMEOUT = httpx.Timeout(30.0, connect=3.0)
HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
    "trailers", "transfer-encoding", "upgrade", "host", "content-length",
})
DROP_REQUEST = HOP_BY_HOP | {"authorization", "cookie", "forwarded", "x-forwarded-for",
                             "x-forwarded-host", "x-forwarded-proto", "x-real-ip"}
DROP_RESPONSE = HOP_BY_HOP | {"x-frame-options", "set-cookie"}
# The websocket client library writes its own handshake headers.
WS_HANDSHAKE = frozenset({"host", "origin", "sec-websocket-key", "sec-websocket-version",
                          "sec-websocket-extensions", "sec-websocket-protocol"})

# Tests swap in an httpx.MockTransport.
transport = None

STARTING_RETRY = 3


def _is_broker_path(path):
    return path == "/_broker" or path.startswith("/_broker/")


def _is_internal_path(path):
    return path == "/_bdh" or path.startswith("/_bdh/")


async def _plain(send, status, body=b"", content_type=b"text/plain; charset=utf-8", extra=()):
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", content_type),
                            (b"content-length", str(len(body)).encode()), *extra]})
    await send({"type": "http.response.body", "body": body})


NO_STORE = (b"cache-control", b"private, no-store")


PRE_ACCEPT_REFUSED = 4404  # every refusal before accept (R-1); 4403 is only for revocation after it


async def _refuse(scope, receive, send, status=404, body=b"Not found"):
    if scope["type"] == "websocket":
        await receive()  # websocket.connect
        await send({"type": "websocket.close", "code": PRE_ACCEPT_REFUSED})
        return
    await _plain(send, status, body, extra=[NO_STORE])


async def _deny(scope, receive, send):
    """Not for this visitor: the same answer as no app at all (404; a
    websocket is closed with 4404 before it is accepted, like a missing app's
    or a missing push socket's). Every other refusal before accept (a wrong
    Origin, the app refusing the handshake) is 4404 too; only a connection
    revoked after accept is closed with 4403."""
    if scope["type"] == "websocket":
        await receive()  # websocket.connect
        await send({"type": "websocket.close", "code": PRE_ACCEPT_REFUSED})
        return
    await _plain(send, 404, b"Not found", extra=[NO_STORE])


MCP_PATHS = ("/mcp", "/mcp/")


class PortDispatcher:
    """Sends each connection to the hub, the broker or an app by listener port."""

    def __init__(self, hub_app):
        self.hub_app = hub_app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.hub_app(scope, receive, send)
        port = (scope.get("server") or (None, None))[1]
        path = scope.get("path") or ""
        if path in MCP_PATHS:
            # MCP is served only by daphne-mcp (hub_mcp.asgi), on its own port.
            return await _refuse(scope, receive, send)
        if port is not None and conf.is_app_port(port):
            if _is_broker_path(path):
                return await _refuse(scope, receive, send)
            return await app_proxy(scope, receive, send)
        if port is not None and int(port) == conf.broker_port():
            if scope["type"] == "http" and path.startswith("/_broker/"):
                return await self.hub_app(scope, receive, send)
            return await _refuse(scope, receive, send)
        if _is_broker_path(path):
            return await _refuse(scope, receive, send)
        return await self.hub_app(scope, receive, send)


# --- the app proxy -------------------------------------------------------------

def _headers(scope):
    return [(k.decode("latin1").lower(), v.decode("latin1")) for k, v in scope.get("headers") or ()]


def _header(headers, name):
    return next((v for k, v in headers if k == name), "")


def app_cookies(cookie_header, names):
    """Only the cookies in ``names`` (the app's own)."""
    kept = []
    for part in (cookie_header or "").split(";"):
        name = part.split("=", 1)[0].strip()
        if name in names:
            kept.append(part.strip())
    return "; ".join(kept)


def hub_session(cookie_header):
    jar = SimpleCookie()
    try:
        jar.load(cookie_header or "")
    except Exception:
        return ""
    morsel = jar.get(settings.SESSION_COOKIE_NAME)
    return morsel.value if morsel else ""


def signed_path(scope):
    """The path as the app's Django sees it (``request.get_full_path()``)."""
    path = escape_uri_path(scope.get("path") or "/")
    query = (scope.get("query_string") or b"").decode("utf-8", "replace")
    return path + ("?" + iri_to_uri(query) if query else "")


async def _principal(scope, headers, native=False):
    """Who is asking, resolved now (``broker.visitor.principal``): the gate and
    the signed identity both use this one value."""
    from .visitor import principal

    return await sync_to_async(principal)(hub_session(_header(headers, "cookie")),
                                          _header(headers, "host"), native=native)


LISTEN_PATH = "/voice/api/listen"


def listen_exception(app_id, path, native):
    """The one way in for a guest to an app that is never shared: a wall
    screen's microphone, a native (no Origin) websocket to the voice app's
    listen path, while the assistant switch is on (#469)."""
    from hub_settings import assistant_switch

    return bool(native and path == LISTEN_PATH and app_id == assistant_switch.VOICE_APP
                and assistant_switch.enabled())


def admit(app_id, who, path=""):
    """The gate, for the principal the request will be signed with (R1)."""
    return guest_access.allowed(app_id, who) or listen_exception(app_id, path, who.native)


def gate(app_id, who, path=""):
    """``(admitted, cacheable)`` for one request: the gate, and whether the
    response may keep the app's own caching (``guest_access.caching_allowed``)."""
    ok = admit(app_id, who, path)
    return ok, ok and guest_access.caching_allowed(app_id, who)


def lost_authority(who, now):
    """Whether a connection opened as admin ``who`` has lost that: signed out,
    demoted, or another account. It closes even if ``now`` may still use the
    app as a guest (R-2): the app was told it's talking to an admin."""
    return bool(who.admin and (not now.admin or now.user_id != who.user_id))


def _still_allowed(app_id, who, host, path=""):
    """Re-resolve ``who`` (a sign-out or a lost staff flag shows) and ask again."""
    from .visitor import principal

    now = principal(who.session_key, host, native=who.native)
    if lost_authority(who, now):
        return False
    return admit(app_id, now, path)


async def watch(app_id, who, host, path=""):
    """Returns once ``who`` may no longer use ``app_id`` (checked every
    ``guest_access.RECHECK_EVERY`` seconds). A failed check closes a guest's
    connection and keeps an admin's."""
    while True:
        await asyncio.sleep(guest_access.RECHECK_EVERY)
        try:
            ok = await sync_to_async(_still_allowed)(app_id, who, host, path)
        except Exception:
            log.exception("guest re-check for %s failed", app_id)
            ok = who.admin
        if not ok:
            log.info("%s: access ended for an open connection (%s)", app_id, who.mode)
            return


def _client_ip(scope):
    client = scope.get("client") or ("", 0)
    return client[0] or ""


def _forwardable(name):
    # Django reads ``X_Forwarded_For`` as ``X-Forwarded-For`` (both are
    # HTTP_X_FORWARDED_FOR), so a name with an underscore could smuggle past the
    # drop list. Like nginx, drop those outright.
    return "_" not in name and name not in DROP_REQUEST and not name.startswith("x-bdh-")


async def _request_headers(scope, headers, install, method, who, token):
    ident = who.ident
    out = [(k, v) for k, v in headers if _forwardable(k)]
    cookies = app_cookies(_header(headers, "cookie"), install.cookie_names)
    if cookies:
        out.append(("cookie", cookies))
    # The app's CSRF check compares Origin with Host, so it sees the public host.
    host = _header(headers, "host")
    if host:
        out.append(("host", host))
    out += [("x-forwarded-for", _client_ip(scope)), ("x-forwarded-proto", scope.get("scheme") or "http")]
    out += list(signed_headers(token, method, signed_path(scope), identity=ident).items())
    return out


def _signing_tokens(install):
    from .tokens import signing_tokens

    return signing_tokens(install)


def _confirm_token(install, generation):
    from .tokens import confirm_token

    return confirm_token(install, generation)


async def _send_signed(client, install, tokens, build):
    """Send the request ``build(client, token)`` makes; ``(response, raw)`` (#505).

    Like ``remote.send_signed``: while a token change is pending the previous
    token signs first and, after the app refuses the signature, the new one
    once; only a successful answer to it (< 400) confirms the change. ``raw``
    is the body when it had to be read to tell a refusal (a 403), else None.
    """
    for i, (token, generation) in enumerate(tokens):
        resp = await client.send(await build(client, token), stream=True)
        raw = None
        if len(tokens) > 1 and resp.status_code == 403:
            raw = b"".join([chunk async for chunk in resp.aiter_raw()])
            if remote.auth_rejected(403, raw.decode("utf-8", "replace")):
                if i + 1 < len(tokens):
                    await resp.aclose()
                    continue
                return resp, raw
        if i and resp.status_code < 400:
            await sync_to_async(_confirm_token)(install, generation)
        return resp, raw


def cache_rule(who, cacheable):
    """How a response for ``who`` is cached (:func:`private_cache`): "keep" the
    app's own caching only when ``cacheable`` (``guest_access.caching_allowed``:
    an admin on an app guests can use too); an admin's copy of an app guests
    can't see is never stored ("no-store"), so a sign-out can't leave it in
    the browser; a guest's browser asks again every time ("revalidate")."""
    if cacheable:
        return "keep"
    return "no-store" if who.admin else "revalidate"


def private_cache(value, rule):
    """The Cache-Control for an app response under ``rule`` (:func:`cache_rule`),
    never a shared cache: what you see depends on who you are (#469)."""
    if rule == "revalidate":
        return "private, no-cache"
    if rule != "keep":
        return "private, no-store"
    parts = [p.strip() for p in (value or "").split(",") if p.strip()]
    parts = [p for p in parts if p.lower() not in ("public", "private")]
    return ", ".join(["private", *parts])


def response_headers(raw_headers, install, host, who=None, cacheable=False):
    """Upstream response headers made safe to hand to the visitor."""
    out = []
    cache_control, vary = "", []
    for key, value in raw_headers:
        name = key.decode("latin1").lower() if isinstance(key, bytes) else key.lower()
        raw = value if isinstance(value, bytes) else value.encode("latin1")
        if name == "set-cookie":
            cookie = raw.decode("latin1").split("=", 1)[0].strip()
            if cookie in install.cookie_names:
                out.append((b"set-cookie", raw))
            continue
        if name in DROP_RESPONSE:
            continue
        if who is not None and name == "cache-control":
            cache_control = raw.decode("latin1")
            continue
        if who is not None and name == "vary":
            vary += [v.strip() for v in raw.decode("latin1").split(",") if v.strip()]
            continue
        out.append((name.encode("latin1"), raw))
    if who is not None:
        out.append((b"cache-control", private_cache(cache_control, cache_rule(who, cacheable)).encode("latin1")))
        if "*" not in vary and "cookie" not in (v.lower() for v in vary):
            vary.append("Cookie")
        out.append((b"vary", ", ".join(vary).encode("latin1")))
    out.append((b"content-security-policy",
                f"frame-ancestors {remote.hub_origin(host)}".encode("latin1")))
    return out


async def _read_body(receive):
    chunks, size = [], 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return None
        chunk = message.get("body") or b""
        size += len(chunk)
        if size > MAX_BODY:
            return False
        chunks.append(chunk)
        if not message.get("more_body"):
            return b"".join(chunks)


async def app_proxy(scope, receive, send):
    port = scope["server"][1]
    path = scope.get("path") or "/"
    headers = _headers(scope)
    kind = scope["type"]
    push_info = kind == "http" and path == push.INFO_PATH
    push_ws = kind == "websocket" and path == push.WS_PATH
    if _is_internal_path(path) and not (push_info or push_ws):
        return await _refuse(scope, receive, send, 403, b"Forbidden")
    # The hub port gets this from Django; without it a DNS-rebinding page could drive apps.
    if not validate_host(remote.hostname(_header(headers, "host")), settings.ALLOWED_HOSTS):
        if push_ws:
            return await push.websocket(scope, receive, send, headers, None)
        return await _refuse(scope, receive, send, 400, b"Bad Request")
    install = await sync_to_async(remote.install_for_port)(port)
    if install is None or not install.upstream:
        # The same answer as a hidden app (R-1): 404, or 4404 before accept.
        return await _deny(scope, receive, send)
    # Browsers always send Origin on a websocket; without one it's a native
    # client (the kiosk's talk button), which is an anonymous guest.
    native = kind == "websocket" and not _header(headers, "origin")
    who = await _principal(scope, headers, native=native)
    admitted, cacheable = await sync_to_async(gate)(install.app_id, who, path)
    if not admitted:
        # Before waking or touching the app: a hidden app stays asleep.
        return await _deny(scope, receive, send)
    # The hub answers these itself; they don't wake or keep the app awake.
    if push_info:
        return await push.info(scope, receive, send, headers)
    if push_ws:
        return await push.websocket(scope, receive, send, headers, who)
    if not await lifecycle.ensure_running(install):
        return await _starting(scope, receive, send, install)
    lifecycle.touch(install)
    if kind == "websocket":
        return await _websocket(scope, receive, send, install, who)
    return await _http(scope, receive, send, install, who, cacheable)


async def _starting(scope, receive, send, install):
    if scope["type"] == "websocket":
        await receive()  # websocket.connect
        await send({"type": "websocket.close", "code": 1013})
        return
    body = starting.page(names.install_name(install), STARTING_RETRY).encode()
    await _plain(send, 503, body, b"text/html; charset=utf-8",
                 [(b"retry-after", str(STARTING_RETRY).encode()), NO_STORE])


async def _pump(resp, send, raw=None):
    if raw is not None:  # already read (a 403 checked for a token refusal)
        if raw:
            await send({"type": "http.response.body", "body": raw, "more_body": True})
        return
    async for chunk in resp.aiter_raw():
        if chunk:
            await send({"type": "http.response.body", "body": chunk, "more_body": True})


async def _http(scope, receive, send, install, who, cacheable=False):
    headers = _headers(scope)
    method = scope.get("method") or "GET"
    body = await _read_body(receive)
    if body is None:
        return
    if body is False:
        return await _plain(send, 413, b"Request too large")
    url = install.upstream.rstrip("/") + signed_path(scope)
    host = _header(headers, "host")
    tokens = await sync_to_async(_signing_tokens)(install)

    async def build(client, token):
        out = await _request_headers(scope, headers, install, method, who, token)
        return client.build_request(method, url, headers=out, content=body or None)

    try:
        async with httpx.AsyncClient(transport=transport, timeout=TIMEOUT) as client:
            resp, raw = await _send_signed(client, install, tokens, build)
            try:
                await send({"type": "http.response.start", "status": resp.status_code,
                            "headers": response_headers(resp.headers.raw, install, host, who, cacheable)})
                # A long response (a stream) ends when the visitor loses access.
                pump = asyncio.ensure_future(_pump(resp, send, raw))
                guard = asyncio.ensure_future(watch(install.app_id, who, host))
                try:
                    await asyncio.wait({pump, guard}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in (pump, guard):
                        if not task.done():
                            task.cancel()
                if pump.done() and not pump.cancelled():
                    pump.result()  # an upstream error is handled below
                await send({"type": "http.response.body", "body": b""})
            finally:
                await resp.aclose()
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        log.info("%s is down: %s", install.app_id, exc)
        lifecycle.forget(install.app_id)
        await _starting(scope, receive, send, install)
    except httpx.HTTPError as exc:
        log.warning("%s proxy error: %s", install.app_id, exc)
        await _plain(send, 502, b"Bad gateway")


# --- websockets ----------------------------------------------------------------

def _ws_connect(url, headers, subprotocols):
    try:
        from websockets.asyncio.client import connect
        return connect(url, additional_headers=headers, subprotocols=subprotocols or None,
                       open_timeout=5, max_size=MAX_BODY)
    except ImportError:  # websockets < 13
        import websockets
        return websockets.connect(url, extra_headers=headers, subprotocols=subprotocols or None,
                                  open_timeout=5, max_size=MAX_BODY)


def _refused_status(exc):
    """The HTTP status an app refused a websocket handshake with, if it did."""
    response = getattr(exc, "response", None)  # websockets >= 13: InvalidStatus
    status = getattr(response, "status_code", None) or getattr(exc, "status_code", None)
    return status if isinstance(status, int) and 400 <= status < 500 else None


async def _websocket(scope, receive, send, install, who):
    headers = _headers(scope)
    message = await receive()
    if message["type"] != "websocket.connect":
        return
    host = _header(headers, "host")
    origin = _header(headers, "origin")
    if origin and origin != remote.app_origin(scope["server"][1], host):
        await send({"type": "websocket.close", "code": PRE_ACCEPT_REFUSED})
        return
    if not origin:
        # A native client (see app_proxy): proxied as an anonymous visitor.
        headers = [(k, v) for k, v in headers if k != "cookie"]
    url = "ws" + install.upstream.rstrip("/")[len("http"):] + signed_path(scope)
    subprotocols = list(scope.get("subprotocols") or ())
    tokens = await sync_to_async(_signing_tokens)(install)
    for i, (token, generation) in enumerate(tokens):
        out = [(k, v) for k, v in await _request_headers(scope, headers, install, "GET", who, token)
               if k not in WS_HANDSHAKE]
        if origin:
            out.append(("origin", origin))
        try:
            upstream = await _ws_connect(url, out, subprotocols)
        except Exception as exc:
            if _refused_status(exc) == 403 and i + 1 < len(tokens):
                # A pending token change (#505): the app may already run the new one.
                continue
            if _refused_status(exc):
                # The app answered and closed the handshake (e.g. a guest asking for
                # something they may not see): refused before accept, so 4404 (R-1).
                await send({"type": "websocket.close", "code": PRE_ACCEPT_REFUSED})
                return
            log.info("%s websocket refused: %s", install.app_id, exc)
            lifecycle.forget(install.app_id)
            await send({"type": "websocket.close", "code": 1013})
            return
        if i:
            await sync_to_async(_confirm_token)(install, generation)
        break
    client_gone = False
    revoked = False
    try:
        await send({"type": "websocket.accept", "subprotocol": upstream.subprotocol})

        async def client_to_app():
            nonlocal client_gone
            while True:
                msg = await receive()
                if msg["type"] == "websocket.disconnect":
                    client_gone = True
                    return
                if msg.get("bytes") is not None:
                    await upstream.send(msg["bytes"])
                elif msg.get("text") is not None:
                    await upstream.send(msg["text"])

        async def app_to_client():
            async for data in upstream:
                if isinstance(data, bytes):
                    await send({"type": "websocket.send", "bytes": data})
                else:
                    await send({"type": "websocket.send", "text": data})

        guard = asyncio.ensure_future(watch(install.app_id, who, host, scope.get("path") or ""))
        tasks = [asyncio.ensure_future(client_to_app()), asyncio.ensure_future(app_to_client()), guard]
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        revoked = guard in done and not guard.cancelled() and guard.exception() is None
        for task in done:
            if not task.cancelled() and task.exception() is not None:
                log.info("%s websocket ended: %r", install.app_id, task.exception())
    except Exception as exc:
        log.debug("%s websocket ended: %s", install.app_id, exc)
    finally:
        if not client_gone:
            # However the app's side ended (a clean close, a dropped connection, a
            # failed send), close the client's too: daphne leaves it open when the
            # app returns without closing, and the client would talk to nobody.
            try:
                code = 4403 if revoked else _client_close_code(upstream)
                await send({"type": "websocket.close", "code": code})
            except Exception:
                pass
        await upstream.close()


def _client_close_code(upstream):
    """The app's close code if a client may be sent it, else 1011 (server error)."""
    code = getattr(upstream, "close_code", None)
    if isinstance(code, int) and (code in (1000, 1001, 1011, 1012, 1013, 1014) or 3000 <= code <= 4999):
        return code
    return 1011
