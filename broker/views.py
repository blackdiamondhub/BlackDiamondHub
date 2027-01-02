"""The broker's RPC endpoint and the hub pages that frame container apps."""
import asyncio
import hashlib
import json
import logging
import re
import socket

import requests
import urllib3.response
from django.core.cache import cache
from django.core.serializers.json import DjangoJSONEncoder
from django.http import (
    Http404, HttpResponse, HttpResponseNotFound, HttpResponseRedirect, JsonResponse, StreamingHttpResponse,
)
from django.shortcuts import render
from django.urls import NoReverseMatch, reverse
from django.utils.cache import patch_vary_headers
from django.utils.encoding import escape_uri_path, iri_to_uri
from django.views.decorators.csrf import csrf_exempt

from . import gateway_ops, lifecycle, names, remote, rpc as ops, services, starting, visitor
from .models import AppInstall, AuditEntry
from .ratelimit import limiter
from .tokens import authenticate, bearer

log = logging.getLogger(__name__)

RAW_TYPES = ("image/", "audio/", "video/")
RAW_TIMEOUT = (3.0, 15.0)
RAW_HEADERS = ("Content-Length", "Cache-Control", "ETag", "Last-Modified")
RAW_CACHE_MAX = 256 * 1024
STARTING_RETRY = 5
RAW_CACHE_SECONDS = 7 * 24 * 3600
# Query flag on a /_raw/ URL whose fetch may wake a sleeping on-demand app (the
# saver's live cam). Stripped before the request reaches the app.
RAW_WAKE = "_bdh_wake"
# The hub pages an app may send the visitor to by name (see embed-host.js NAV_NAMES).
NAV_NAMES = frozenset({"landing_page", "broker:shell", "broker:shell_path", "hub_settings_app",
                       # Admin-only Settings -> Network routes (device_control's "route changed" banner links
                       # here, #82). The page itself refuses anyone who isn't staff.
                       "netroutes_settings"})


# --- RPC -------------------------------------------------------------------------

def _error(code, message, status, reason=None, entity_name=None, **extra):
    # Extra fields when set: a scoped Home Assistant refusal says why and names the entity; a rate
    # limit says when to retry.
    extra = {"reason": reason, "entity_name": entity_name, **extra}
    error = {"code": code, "message": message, **{k: v for k, v in extra.items() if v not in (None, "")}}
    return JsonResponse({"ok": False, "error": error}, status=status)


def _audit(install_id, op, allowed, detail=""):
    try:
        AuditEntry.record(install_id, op, allowed, str(detail)[:500])
    except Exception:
        log.exception("audit failed")


@csrf_exempt
def rpc(request, op):
    """``POST /_broker/rpc/<op>`` with ``Authorization: Bearer <app token>``."""
    token = bearer(request.META.get("HTTP_AUTHORIZATION"))
    if op.startswith("gateway."):
        # The gateway's own channel: never an app's token, grant or op table.
        return gateway_ops.dispatch(request, op, token, _audit)
    if request.method != "POST":
        return _error("invalid", "POST only", 405)
    # Refusals before the op is known to exist audit a fixed name, never the caller's path.
    op_name = op if op in ops.OPS else "(unknown)"
    if gateway_ops.is_gateway_token(token):
        _audit(gateway_ops.AUDIT_NAME, op_name, False, "gateway token on an app op")
        return _error("forbidden", "unknown or disabled app token", 403)
    install = authenticate(token)
    if install is None:
        _audit("?", op_name, False, "bad token")
        return _error("forbidden", "unknown or disabled app token", 403)
    lifecycle.seen(install)
    fn = ops.OPS.get(op)
    if fn is None:
        return _error("unknown_op", f"no op {op!r}", 404)
    if install.pending_access:
        # The new container presents the pending token (on any call: the
        # SDK's startup announce comes first): settle the swap now, or once
        # the lease is free. Never fails the call itself.
        try:
            install = services.settle_presented(install)
        except Exception:
            log.exception("settling %s's access swap failed", install.app_id)
    limit = ops.max_body(op)
    try:
        declared = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        declared = 0
    if declared > limit:
        return _error("too_large", "request too large", 413)
    # read() rather than .body: DATA_UPLOAD_MAX_MEMORY_SIZE is for forms, uploads are bigger.
    raw = request.read(limit + 1)
    if len(raw) > limit:
        return _error("too_large", "request too large", 413)
    if not limiter.allow(install.app_id, op):
        _audit(install.app_id, op, False, "rate limited")
        return _error("rate_limited", "slow down", 429, retry_after=limiter.retry_after(install.app_id, op))
    try:
        payload = json.loads(raw or b"{}")
    except ValueError:
        return _error("invalid", "body must be JSON", 400)
    if not isinstance(payload, dict):
        return _error("invalid", "body must be a JSON object", 400)
    try:
        result = fn(install, install.grants, payload)
    except ops.OpError as exc:
        if exc.code == "forbidden" or op in ops.AUDITED:
            if op.startswith("ha."):
                # Validated metadata only: never the exception's text (it can
                # echo a rejected path, folder, filename or value).
                detail = f"{exc.code} " + _summary(op, payload, reason=exc.reason)
            else:
                detail = f"{exc.code}: {exc}"
                if op in ops.SECRET_OPS:
                    detail += " " + _summary(op, payload, reason=exc.reason)
            _audit(install.app_id, op, exc.code != "forbidden", detail)
        return _error(exc.code, str(exc), exc.status, exc.reason, exc.entity_name)
    except Exception as exc:
        log.exception("broker op %s for %s failed", op, install.app_id)
        return _error("error", type(exc).__name__, 500)
    if op in ops.AUDITED:
        _audit(install.app_id, op, True, _summary(op, payload))
    try:
        return JsonResponse({"ok": True, "result": result}, encoder=DjangoJSONEncoder)
    except (TypeError, ValueError) as exc:
        # An op returned something JSON can't carry: the hub's bug, answered
        # like any other unexpected failure rather than a crash past this view.
        log.exception("broker op %s for %s returned a result that isn't JSON", op, install.app_id)
        return _error("error", type(exc).__name__, 500)


def _summary(op, payload, reason=None):
    if op in ops.SECRET_OPS:
        name = payload.get("name")
        return json.dumps({"name": name if isinstance(name, str) else None})[:500]
    if op.startswith("ha."):
        return _ha_summary(op, payload, reason)
    keys = ("domain", "service", "entity_id", "key", "topic", "patterns", "filename", "message",
            "provider", "name", "mime", "main", "expected_revision", "kind", "speakers", "volume", "night",
            "route", "tv", "on")
    out = {k: payload[k] for k in keys if k in payload}
    return json.dumps(out, default=str)[:500]


_ID_RE = re.compile(r"[a-z0-9_]{1,64}(\.[a-z0-9_]{1,128})?")


def _ids(value):
    """Ids as given when they are ids (``switch.x``, ``area_1``, ``all``);
    anything else only as a count, never its raw text."""
    if isinstance(value, str):
        value = [v.strip() for v in value.split(",")]
    if not isinstance(value, list):
        return "<invalid>"
    good = [v for v in value[:20] if isinstance(v, str) and _ID_RE.fullmatch(v)]
    bad = len(value) - len(good)
    return good + ([f"<{bad} invalid>"] if bad > 0 else [])


def _ha_summary(op, payload, reason):
    """An HA op's audit detail: where the call was aimed, as validated ids
    only. Never raw payload text (messages, data), paths, folders or
    filenames (a rejected one could carry anything), nor URL queries."""
    from bdh_sdk.ha_scope import POLICY_VERSION

    out = {}
    for k in ("domain", "service", "instance", "engine_id"):
        v = payload.get(k)
        if v is not None:
            out[k] = v if isinstance(v, str) and _ID_RE.fullmatch(v) else "<invalid>"
    if isinstance(payload.get("data"), str):
        out["data_len"] = len(payload["data"])
    if "entity_id" in payload:
        out["entity_id"] = _ids(payload["entity_id"]) if payload["entity_id"] is not None else None
    if isinstance(payload.get("message"), str):
        out["message_len"] = len(payload["message"])
    extra = payload.get("extra_data")
    if op == "ha.call_service" and isinstance(extra, dict):
        # Every key that can aim a call, so the audit shows where it went.
        targets = {}
        for k in ("entity_id", "area_id", "device_id", "floor_id", "label_id", "group_members"):
            if k in extra:
                targets[k] = _ids(extra[k])
        if isinstance(extra.get("target"), dict):
            targets["target"] = {k: _ids(v) for k, v in list(extra["target"].items())[:6]
                                 if isinstance(k, str) and _ID_RE.fullmatch(k)}
        elif "target" in extra:
            targets["target"] = "<invalid>"
        if targets:
            out["targets"] = targets
        out["data_keys"] = sorted(k for k in extra if isinstance(k, str) and _ID_RE.fullmatch(k))[:20]
    if reason:
        out["reason"] = reason if isinstance(reason, str) and _ID_RE.fullmatch(reason) else "<invalid>"
    out["policy_version"] = POLICY_VERSION
    return json.dumps(out, default=str)[:500]


# --- the hub's pages for container apps --------------------------------------------

class AppStarting(Exception):
    pass


def _spec(app_id):
    spec = remote.spec_for(app_id)
    if spec is None:
        if AppInstall.objects.filter(app_id=app_id, enabled=True).exists():
            raise AppStarting(app_id)
        raise Http404("No such app")
    return spec


def _starting(request, app_id):
    """An installed app whose manifest isn't in yet (it's starting or updating):
    a page that reloads itself, so a wall display isn't stranded on a 404."""
    install = AppInstall.objects.filter(app_id=app_id).first()
    name = names.install_name(install) if install else names.app_name(app_id)
    resp = HttpResponse(starting.page(name, STARTING_RETRY), status=503)
    resp["Retry-After"] = str(STARTING_RETRY)
    resp["Cache-Control"] = "private, no-store"
    return resp


def _app_src(request, spec, path):
    path = "/" + path.lstrip("/")
    if path.startswith("/_bdh"):
        raise Http404("No such page")
    query = request.META.get("QUERY_STRING", "")
    return (remote.app_origin(spec.port, request.get_host()) + escape_uri_path(path)
            + ("?" + iri_to_uri(query) if query else ""))


def _title(spec, request):
    """The navbar title until the app sends its own: the best-matching tile's
    (a tile's own label), else the app's name."""
    tiles = sorted(spec.tiles, key=lambda t: len(t.url), reverse=True)
    tile = next((t for t in tiles if request.path.startswith(t.url)), None) or next(iter(tiles), None)
    return tile.title if tile else names.app_name(spec.id, spec=spec)


def _who(request):
    from hub.guest_access import principal_for

    return principal_for(request.user, request.session.session_key or "")


def _private(resp, who, app_id):
    """Shell, pop-up and media responses depend on who is asking (#469):
    see ``broker.proxy.cache_rule``."""
    from hub.guest_access import caching_allowed

    from .proxy import cache_rule, private_cache

    rule = cache_rule(who, caching_allowed(app_id, who))
    resp["Cache-Control"] = private_cache(resp.get("Cache-Control", ""), rule)
    patch_vary_headers(resp, ("Cookie",))
    return resp


def not_available(request, status=404):
    """The page for an app this visitor can't use: the same for a hidden, a
    missing and an unknown app, so it tells a guest nothing (#469)."""
    resp = render(request, "hub/not_available.html", {
        "signed_in": request.user.is_authenticated,
    }, status=status)
    resp["Cache-Control"] = "private, no-store"
    return resp


def _no_store_404():
    resp = HttpResponseNotFound(b"Not found", content_type="text/plain; charset=utf-8")
    resp["Cache-Control"] = "private, no-store"
    return resp


def access(request, app_id):
    """``/apps/<app>/_access``: 204 if this visitor may use the app, else the
    same 404 as everything else they can't see, staff included for an app
    this hub doesn't serve (R-1). From cached facts: it never wakes the app.
    The shell asks before it tears its frame down (#469)."""
    from hub.guest_access import allowed, exists

    ok = exists(app_id) and allowed(app_id, _who(request))
    resp = HttpResponse(status=204) if ok else _no_store_404()
    resp["Cache-Control"] = "private, no-store"
    return resp


def shell(request, app_id, path=""):
    """``/apps/<app>/<path>``: the hub's chrome around the app's page."""
    from hub.guest_access import allowed

    who = _who(request)
    if not allowed(app_id, who):
        return not_available(request)
    try:
        spec = _spec(app_id)
    except AppStarting:
        return _starting(request, app_id)
    src = _app_src(request, spec, path)
    return _private(render(request, "broker/shell.html", {
        "spec": spec, "src": src, "app_origin": remote.app_origin(spec.port, request.get_host()),
        "title": _title(spec, request),
    }), who, app_id)


def bare(request, app_id, path=""):
    """``/apps/<app>/_bare/<path>``: the app's page alone (alert popups)."""
    from hub.guest_access import allowed

    who = _who(request)
    if not allowed(app_id, who):
        return _no_store_404()
    try:
        spec = _spec(app_id)
    except AppStarting:
        return _starting(request, app_id)
    return _private(render(request, "broker/bare.html", {
        "spec": spec, "src": _app_src(request, spec, path),
        "app_origin": remote.app_origin(spec.port, request.get_host()),
        "title": _title(spec, request),
    }), who, app_id)


def raw(request, app_id, path):
    """``/apps/<app>/_raw/<path>``: an image or sound from the app, on the hub's origin."""
    from hub.guest_access import allowed

    # Before the app is woken and before the hub's static copy (#469).
    who = _who(request)
    if not allowed(app_id, who):
        return _no_store_404()
    try:
        spec = _spec(app_id)
    except AppStarting:
        raise Http404("App is starting") from None
    path = "/" + path.lstrip("/")
    if path.startswith("/_bdh"):
        raise Http404("No such file")
    install = remote._install(spec.id)
    params = request.GET.copy()
    waking = params.pop(RAW_WAKE, None) is not None
    query = params.urlencode() if waking else request.META.get("QUERY_STRING", "")
    full = escape_uri_path(path) + ("?" + iri_to_uri(query) if query else "")
    from bdh_sdk.identity import signed_headers

    # An app's /static/ files (tile icons) don't change within a version, so the
    # hub keeps a copy: the home page can show them while an on-demand app sleeps.
    static = path.startswith("/static/")
    key = _raw_key(spec.id, install.version, full, _image(spec.id, install.version))
    if static:
        hit = cache.get(key)
        if hit is not None:
            return _private(_raw_response(HttpResponse(hit["body"], content_type=hit["type"]), hit["headers"]), who, app_id)

    ident = visitor.for_request(request)
    if static:
        # Round 3, item 3 (and its delta): the hub's copy is served to every
        # visitor, so it is only ever fetched as an anonymous guest: no user,
        # not staff, mode guest. Bytes the app chose for staff or for the admin
        # mode are never stored, and a guest can't be given them.
        from hub.plugins import GUEST

        ident = visitor.identity(None, GUEST, "", request.get_host())

    def send(token):
        headers = signed_headers(token, "GET", full, identity=ident)
        return requests.get(remote._upstream(install) + full, headers=headers, timeout=RAW_TIMEOUT,
                            stream=True, allow_redirects=False)

    def fetch():
        return remote.send_signed(install, send)

    try:
        try:
            remote._ready(install, static or waking)
            resp = fetch()
        except requests.ConnectionError:
            # Asleep: wake it for a static file (once per version, then cached)
            # or a flagged fetch (the saver's cam), but not for other media,
            # which status rows reference all day.
            if not (static or waking) or not remote._wake(install):
                raise
            resp = fetch()
    except (requests.RequestException, remote.RemoteError):
        raise Http404("App unavailable")
    content_type = resp.headers.get("Content-Type", "")
    if resp.status_code != 200 or not content_type.startswith(RAW_TYPES):
        resp.close()
        raise Http404("No such file")
    kept = {name: resp.headers[name] for name in RAW_HEADERS if resp.headers.get(name)}
    size = resp.headers.get("Content-Length", "")
    if static and size.isdigit() and int(size) <= RAW_CACHE_MAX:
        try:
            body = resp.content
        except requests.RequestException:
            raise Http404("App unavailable")
        cache.set(key, {"body": body, "type": content_type, "headers": kept}, RAW_CACHE_SECONDS)
        return _private(_raw_response(HttpResponse(body, content_type=content_type), kept), who, app_id)
    return _private(_raw_response(StreamingHttpResponse(_guarded(resp, app_id, who, request.get_host()),
                                                        content_type=content_type), kept), who, app_id)


def _guarded(resp, app_id, who, host, chunk=64 * 1024):
    """A streamed ``_raw`` body that ends once the visitor may no longer use
    the app (#469), within ``guest_access.RECHECK_EVERY`` seconds whether or
    not the app is sending anything (R-2).

    An async iterator, so Daphne streams it as it comes (Django's ASGI handler
    runs a sync one chunk by chunk in a thread, and a blocked read there can't
    be interrupted): each read runs in a worker thread and races
    ``broker.proxy.watch``, which also ends an admin's stream once they sign
    out or lose staff, even on a shared app. A read still blocked when access
    ends is abandoned; ``resp.close()`` and the read timeout end it."""
    from asgiref.sync import sync_to_async

    from .proxy import watch

    reader = resp.iter_content(chunk)
    raw = getattr(resp, "raw", None)
    partial = isinstance(raw, urllib3.response.HTTPResponse)

    def read():
        if partial:
            # Whatever has arrived, up to ``chunk``: a body read to EOF
            # (``Connection: close``, no length) would otherwise wait for a
            # whole chunk before the visitor saw a byte.
            return raw.read1(chunk, decode_content=True) or None
        return next(reader, None)

    async def body():
        guard = asyncio.ensure_future(watch(app_id, who, host))
        part = None
        try:
            while True:
                part = asyncio.ensure_future(sync_to_async(read, thread_sensitive=False)())
                done, _ = await asyncio.wait({part, guard}, return_when=asyncio.FIRST_COMPLETED)
                if guard in done:
                    log.info("%s: media stream ended, access gone", app_id)
                    return
                data = part.result()
                if data is None:
                    return
                if data:
                    yield data
        finally:
            guard.cancel()
            # Never close on the event loop while a read is blocked in a worker
            # thread: the socket's buffered reader holds its lock for the read,
            # so close() would stall every connection until the upstream's read
            # timeout. Shut the socket down (wakes the read), close off the loop.
            if part is not None and not part.done() and not _shutdown(resp):
                # No socket to wake: let the close wait out the read in a
                # worker thread, and don't hold this response's task on it.
                asyncio.get_running_loop().run_in_executor(None, resp.close)
            else:
                await sync_to_async(resp.close, thread_sensitive=False)()

    return body()


def _sockets(resp):
    """The socket(s) under ``resp``: the connection's (urllib3 2:
    ``raw.connection.sock``) and the one the body is read from. A reply with
    ``Connection: close`` has no connection socket (http.client drops it once
    the headers are in), but its ``fp`` still reads from the socket."""
    raw = getattr(resp, "raw", None)
    found = []
    sock = getattr(getattr(raw, "connection", None), "sock", None)
    if sock is not None:
        found.append(sock)
    fp = getattr(getattr(raw, "_fp", None), "fp", None)   # http.client.HTTPResponse.fp
    sock = getattr(getattr(fp, "raw", None), "_sock", None)  # BufferedReader -> SocketIO
    if sock is not None and all(sock is not s for s in found):
        found.append(sock)
    return found


def _shutdown(resp):
    """Wake a read blocked on ``resp``'s socket. False if there was none to wake."""
    woke = False
    for sock in _sockets(resp):
        try:
            sock.shutdown(socket.SHUT_RDWR)
            woke = True
        except OSError:
            pass
    return woke


def _image(app_id, version):
    """The image the supervisor runs for ``app_id`` (from the cached view), so
    the static copy of a replaced image (same version) isn't served again."""
    from hub import guest_access

    views = guest_access.supervisor_views()
    if not isinstance(views, dict):
        return ""
    return guest_access.running_image(views.get(app_id), version) or ""


def _raw_key(app_id, version, full, image=""):
    # Only /static/ files are cached, fetched as nobody: the same bytes for
    # every visitor (the gate runs before the cache, and the response is made
    # private per visitor). "raw2": copies made before that rule aren't used.
    digest = hashlib.sha256(image.encode()).hexdigest()[:16] if image else "-"
    return f"broker:raw2:{app_id}:{version}:{digest}:{full}"


def cached_static(url):
    """The hub's copy of an app's static file (``/apps/<app>/_raw/static/...``)
    as ``(body, content_type)``, or None if it isn't cached yet. Never fetches."""
    prefix = "/apps/"
    if not url.startswith(prefix) or "?" in url or "#" in url:
        return None
    app_id, sep, rest = url[len(prefix):].partition("/_raw/")
    if not sep or not rest.startswith("static/") or "/" in app_id:
        return None
    try:
        spec = remote.spec_for(app_id)
        if spec is None:
            return None
        install = remote._install(spec.id)
    except Exception:
        return None
    from urllib.parse import unquote

    hit = cache.get(_raw_key(spec.id, install.version, escape_uri_path("/" + unquote(rest)),
                             _image(spec.id, install.version)))
    if not hit:
        return None
    return hit["body"], hit["type"]


def _raw_response(out, headers):
    for name, value in headers.items():
        out[name] = value
    out["X-Content-Type-Options"] = "nosniff"
    out["Content-Security-Policy"] = "sandbox; default-src 'none'"
    return out


def _session_principal(request):
    """Who is asking, from the hub session alone (#470): an active staff
    account whose session is valid is an admin, anyone else a guest.

    Not ``request.user``, which a middleware could replace; a wall screen's
    session counts only while its lease holds (``wallscreens``).
    App cookies, ``X-BDH-*`` headers, the query and ``Referer`` play no part."""
    from hub.guest_access import principal_for
    from wallscreens.core import user_for_store

    return principal_for(user_for_store(request.session), request.session.session_key or "")


def _blob_etag_matches(request, etag):
    header = request.headers.get("If-None-Match", "")
    for tag in (t.strip() for t in header.split(",")):
        if tag == "*" or (tag[2:] if tag.startswith("W/") else tag) == etag:
            return True
    return False


def _share_denied():
    resp = _no_store_404()
    patch_vary_headers(resp, ("Cookie",))
    return resp


def share_blob(request, sha):
    """``/apps/_share/<sha256>``: an image attached to the current revision of a
    share, for visitors who may use the provider or a consumer granted that
    share (#470, see ``shares.blob_for``). Anything else is the same 404 as
    every hidden app. Never cached as public: a copy a guest could also see
    is revalidated on every use (``private, no-cache`` + ETag), an admin-only
    one isn't stored. Never wakes an app."""
    from . import shares

    if request.method not in ("GET", "HEAD"):
        resp = HttpResponse(status=405, headers={"Allow": "GET, HEAD"})
        resp["Cache-Control"] = "private, no-store"
        return resp
    found = shares.blob_for(sha, _session_principal(request))
    if found is None:
        return _share_denied()
    blob, guest_capable = found
    etag = f'"{blob.sha256}"'
    if guest_capable and _blob_etag_matches(request, etag):
        out = HttpResponse(status=304)          # the deferred data is never read
    else:
        try:
            data = bytes(blob.data)
        except shares.ShareBlob.DoesNotExist:
            return _share_denied()              # collected after the check
        out = HttpResponse(data, content_type=blob.mime)
    out = _raw_response(out, {})
    if guest_capable:
        out["Cache-Control"] = "private, no-cache"
        out["ETag"] = etag
    else:
        out["Cache-Control"] = "private, no-store"
    out["Cross-Origin-Resource-Policy"] = "same-site"
    patch_vary_headers(out, ("Cookie",))
    return out


def navigate(request):
    """``/apps/_nav/?name=<url name>&args=[...]``: an app asked for a hub page by name."""
    name = request.GET.get("name", "")
    if name not in NAV_NAMES:
        raise Http404("No such page")
    try:
        args = json.loads(request.GET.get("args") or "[]")
        if not isinstance(args, list) or not all(isinstance(a, (str, int)) for a in args):
            raise ValueError
        # Not the broker's own pages under an app (_bare, _raw) or /apps/_nav itself.
        if any(isinstance(a, str) and a.lstrip("/").startswith("_") for a in args):
            raise ValueError
        url = reverse(name, args=args)
    except (ValueError, NoReverseMatch):
        raise Http404("No such page")
    return HttpResponseRedirect(url)
