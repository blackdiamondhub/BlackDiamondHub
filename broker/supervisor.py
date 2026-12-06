"""Client for bdh-supervisor, the service that runs container apps.

It listens on a unix socket shared through a docker volume
(``BDH_SUPERVISOR_SOCKET``) and wants ``Authorization: Bearer
$BDH_SUPERVISOR_TOKEN``. The hub tells it which app and version to run and
what the admin approved; the supervisor owns everything Docker.

Unset either setting and :func:`enabled` is False: the hub then runs without
container apps (and :class:`SupervisorDisabled` is raised if one is asked for).
"""
import logging
import threading
import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout

import httpx
from django.conf import settings

log = logging.getLogger(__name__)

TIMEOUT = httpx.Timeout(5.0, connect=2.0)
# A quick look that mustn't hold up a page (the uninstall message's Leftover data link).
QUICK_TIMEOUT = httpx.Timeout(3.0, connect=1.0)
# POST /apps/{id}/start?wait=true waits for the app's health check (30 s by default).
START_TIMEOUT = httpx.Timeout(45.0, connect=2.0)
# DELETE /data/{id} removes up to two Docker volumes.
DATA_DELETE_TIMEOUT = httpx.Timeout(30.0, connect=2.0)
BASE_URL = "http://supervisor"

# Tests swap in httpx.MockTransport instances.
transport = None
async_transport = None


class SupervisorError(Exception):
    """The supervisor answered with an error (``status`` is the HTTP status).

    ``body`` is the reply's JSON object when it had one (so a typed ``kind``
    is never lost), else None.
    """

    def __init__(self, detail, status=None, body=None):
        super().__init__(detail)
        self.detail = detail
        self.status = status
        self.body = body

    @property
    def kind(self):
        """The supervisor's typed error (``{"kind": ...}``), ``extra_forbidden`` for a
        validation error naming a field it doesn't know (an older supervisor), or ""."""
        if not isinstance(self.body, dict):
            return ""
        kind = self.body.get("kind")
        if isinstance(kind, str):
            return kind
        detail = self.body.get("detail")
        if isinstance(detail, list) and any(isinstance(d, dict) and d.get("type") == "extra_forbidden"
                                            for d in detail):
            return "extra_forbidden"
        return ""


class SupervisorDisabled(SupervisorError):
    """BDH_SUPERVISOR_SOCKET or BDH_SUPERVISOR_TOKEN isn't set."""


class SupervisorUnavailable(SupervisorError):
    """The socket isn't there, refused the connection or timed out."""


class NotSent(SupervisorUnavailable):
    """The request never reached the supervisor (no socket, connection refused)."""


class SupervisorNoReply(SupervisorUnavailable):
    """The request may have reached the supervisor, but no reply came back
    (a read timeout, a dropped connection): whether it acted isn't known."""


class DeadlineSpent(SupervisorError):
    """A bounded ask wasn't sent: the caller's own deadline ran out first
    (before the ask, or while it waited for a free worker). Nothing reached
    the supervisor, so this says nothing about it: never an outage (no
    backoff, no stand-in view); the caller fails closed for this RPC only."""


class NotFound(SupervisorError):
    pass


class Conflict(SupervisorError):
    pass


class Invalid(SupervisorError):
    pass


class Unsupported(SupervisorError):
    """The supervisor is too old for this request (it has no capability flag); nothing was sent."""


def socket_path():
    return getattr(settings, "BDH_SUPERVISOR_SOCKET", "") or ""


def _token():
    return getattr(settings, "BDH_SUPERVISOR_TOKEN", "") or ""


def enabled():
    return bool(socket_path() and _token())


def _check():
    if not enabled():
        raise SupervisorDisabled("the supervisor isn't configured (BDH_SUPERVISOR_SOCKET/BDH_SUPERVISOR_TOKEN)")


def _headers():
    return {"Authorization": f"Bearer {_token()}"}


def _body(resp):
    try:
        body = resp.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _detail(resp):
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:300] or f"HTTP {resp.status_code}"
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, list):  # FastAPI validation errors
        detail = "; ".join(str(d.get("msg", d)) if isinstance(d, dict) else str(d) for d in detail)
    return str(detail or body)[:300]


def _result(resp, text=False):
    if resp.status_code < 400:
        if text:
            return resp.text
        try:
            return resp.json()
        except ValueError as exc:
            raise SupervisorError("supervisor reply isn't JSON", resp.status_code) from exc
    if resp.status_code in (401, 403):
        raise SupervisorError(f"supervisor refused the token (HTTP {resp.status_code})", resp.status_code,
                              _body(resp))
    cls = {404: NotFound, 409: Conflict, 422: Invalid}.get(resp.status_code, SupervisorError)
    raise cls(_detail(resp), resp.status_code, _body(resp))


def _sync_client(timeout):
    tr = transport or httpx.HTTPTransport(uds=socket_path())
    return httpx.Client(transport=tr, base_url=BASE_URL, timeout=timeout, headers=_headers())


def _async_client(timeout):
    tr = async_transport or httpx.AsyncHTTPTransport(uds=socket_path())
    return httpx.AsyncClient(transport=tr, base_url=BASE_URL, timeout=timeout, headers=_headers())


# Failures after the request may have been sent: the supervisor may have acted.
_NO_REPLY = (httpx.ReadTimeout, httpx.WriteTimeout, httpx.WriteError, httpx.ReadError,
             httpx.RemoteProtocolError)


# The broker's request path (a Home Assistant write's fence, a pending
# swap's settlement): every supervisor ask the thread makes inside
# ``within(deadline)`` (a capability probe, a lease's busy check, a status
# read) is answered by that one deadline or fails as no reply. Only reads:
# the request path never changes anything at the supervisor.
_scope = threading.local()


@contextmanager
def within(deadline):
    """Bound every supervisor ask this thread makes in the block by
    ``deadline`` (monotonic). Nested scopes keep the earlier deadline."""
    outer = getattr(_scope, "deadline", None)
    _scope.deadline = deadline if outer is None else min(outer, deadline)
    try:
        yield
    finally:
        _scope.deadline = outer


def scope_deadline():
    """The deadline the current thread's supervisor asks must meet, or None."""
    return getattr(_scope, "deadline", None)


def request(method, path, *, json=None, params=None, timeout=TIMEOUT, text=False, with_status=False):
    """The reply's JSON (or text); with ``with_status``, ``(HTTP status, JSON)`` for a reply under 400."""
    _check()
    deadline = scope_deadline()
    if deadline is not None:
        if method != "GET":
            raise NotSent(f"{method} {path} isn't asked on the broker's request path")
        resp = _ask(path, deadline, params=params)
        result = _result(resp, text)
        return (resp.status_code, result) if with_status else result
    try:
        with _sync_client(timeout) as client:
            resp = client.request(method, path, json=json, params=params)
    except (httpx.ConnectError, httpx.ConnectTimeout, FileNotFoundError, ConnectionRefusedError) as exc:
        raise NotSent(f"supervisor unreachable: {exc}") from exc
    except _NO_REPLY as exc:
        raise SupervisorNoReply(f"no reply from the supervisor: {exc}") from exc
    except (httpx.TransportError, OSError) as exc:
        raise SupervisorUnavailable(f"supervisor unreachable: {exc}") from exc
    result = _result(resp, text)
    return (resp.status_code, result) if with_status else result


async def arequest(method, path, *, json=None, params=None, timeout=TIMEOUT):
    _check()
    try:
        async with _async_client(timeout) as client:
            resp = await client.request(method, path, json=json, params=params)
    except (httpx.TransportError, OSError) as exc:
        raise SupervisorUnavailable(f"supervisor unreachable: {exc}") from exc
    return _result(resp)


# --- the API ---------------------------------------------------------------

def healthz():
    return request("GET", "/healthz")


# What the supervisor can do (#505): NEW has PUT modes, auto_update and the
# nightly rebuild window; OLD answered without them; UNKNOWN couldn't be asked.
NEW, OLD, UNKNOWN = "new", "old", "unknown"
CAPABILITY_TTL = 60.0
_caps_lock = threading.Lock()
_caps = None  # (checked_at, NEW | OLD, healthz body)


def capabilities(fresh=False):
    """NEW, OLD or UNKNOWN. Only a real answer is cached (60 s); a failed probe
    is UNKNOWN and is asked again next time."""
    return _probe(fresh)[0]


def health_info(fresh=False):
    """The cached ``/healthz`` body ({} when the supervisor can't be asked)."""
    return _probe(fresh)[1]


def _probe(fresh):
    global _caps
    now = time.monotonic()
    with _caps_lock:
        hit = _caps
    if hit is not None and not fresh and now - hit[0] < CAPABILITY_TTL:
        return hit[1], hit[2]
    if not enabled():
        return UNKNOWN, {}
    try:
        body = healthz()  # on the request path: bounded, and never during the backoff
    except SupervisorError as exc:
        log.info("supervisor capabilities unknown: %s", exc)
        return UNKNOWN, {}
    if not isinstance(body, dict):
        return UNKNOWN, {}
    flag = body.get("rebuild_window")
    state = NEW if isinstance(flag, int) and not isinstance(flag, bool) and flag >= 1 else OLD
    with _caps_lock:
        _caps = (now, state, body)
    return state, body


def inspects_containers():
    """True when the supervisor reports container evidence (``running``,
    ``container_image``, ``container_token_id`` from one inspection) on
    GET /apps/<id>; False when it answered without the flag (too old); None
    when it can't be asked."""
    state, body = _probe(False)
    if state == UNKNOWN or not isinstance(body, dict):
        return None
    return body.get("container_evidence") is True


def forget_capabilities():
    global _caps
    with _caps_lock:
        _caps = None
    forget_views()


# What runs, for the broker's HA checks. Every check asks the supervisor
# (no positive cache: a cached view could predate its own rollback), through
# one pooled connection, bounded by FENCE_DEADLINE (a hung Docker daemon
# behind the supervisor never holds a write up longer; the rest of the 500 ms
# fence budget is the hub's own work). A failed ask starts an OUTAGE_BACKOFF
# during which nobody asks again, and after it one probe asks while the
# others don't; meanwhile, and while it stays down, the last good view
# stands in for at most VIEW_STALE seconds (outages only), then None (the
# caller refuses scoped calls). Nobody ever shares another caller's answer:
# an ask sent before a rollback could vouch for the build it replaced.
FENCE_DEADLINE = 0.45
OUTAGE_BACKOFF = 1.0
VIEW_STALE = 120.0
FENCE_WORKERS = 8
MAX_VIEW_BYTES = 256 * 1024
_views = {}  # app_id -> (monotonic, view): the last good one, for outages only
_outage_until = 0.0  # 0: no outage; else no ask before this (monotonic)
_probing = False  # after the backoff, one caller probes; the others stand in
_fence_lock = threading.Lock()
_fence = None  # ((socket or transport, token), httpx.Client, ThreadPoolExecutor)


def _fence_parts():
    """The pooled client and its workers (made again when the socket or
    the test transport changes)."""
    global _fence
    key = (id(transport) if transport is not None else socket_path(), _token())
    with _fence_lock:
        if _fence is None or _fence[0] != key:
            tr = transport or httpx.HTTPTransport(uds=socket_path())
            client = httpx.Client(transport=tr, base_url=BASE_URL, headers=_headers(),
                                  timeout=httpx.Timeout(FENCE_DEADLINE),
                                  limits=httpx.Limits(max_connections=FENCE_WORKERS,
                                                      max_keepalive_connections=FENCE_WORKERS))
            _fence = (key, client, ThreadPoolExecutor(FENCE_WORKERS, thread_name_prefix="bdh-fence"))
        return _fence[1], _fence[2]


class _Send:
    """One bounded ask's hand-off between the caller and its worker: the
    worker sends only if the deadline hasn't passed and the caller hasn't
    given up; the caller, on giving up, knows whether it was sent."""

    __slots__ = ("lock", "sent", "abandoned")

    def __init__(self):
        self.lock = threading.Lock()
        self.sent = self.abandoned = False

    def claim(self, deadline):
        """Worker entry, before the GET: raises DeadlineSpent (nothing sent)
        when the deadline passed or the caller gave up while it was queued."""
        with self.lock:
            if self.abandoned or time.monotonic() >= deadline:
                self.abandoned = True
                raise DeadlineSpent("the request's deadline ran out before the supervisor was asked")
            self.sent = True

    def give_up(self):
        """Caller's timeout: True when the GET was sent (a real timeout),
        False when it never will be."""
        with self.lock:
            if not self.sent:
                self.abandoned = True
            return self.sent


def _fetch(client, path, deadline, params=None, send=None):
    if send is not None:
        send.claim(deadline)
    with client.stream("GET", path, params=params) as resp:
        body = bytearray()
        for chunk in resp.iter_bytes():
            body += chunk
            if len(body) > MAX_VIEW_BYTES:
                raise SupervisorError("supervisor reply too big")
            if time.monotonic() > deadline:
                raise SupervisorNoReply("no reply from the supervisor in time")
    return httpx.Response(resp.status_code, headers=resp.headers, content=bytes(body))


def get_app_bounded(app_id, deadline=None):
    """GET /apps/<id>, answered by ``deadline`` (monotonic; default
    FENCE_DEADLINE from now) or raising :class:`SupervisorUnavailable`.
    The caller never waits past the deadline: the request runs on a pooled
    worker and is abandoned (it ends by its own timeout) when it's late."""
    _check()
    if deadline is None:
        deadline = scope_deadline() or time.monotonic() + FENCE_DEADLINE
    return _result(_ask(f"/apps/{app_id}", deadline))


def _ask(path, deadline, params=None):
    """The one way a bounded ask reaches the supervisor (get_app_bounded,
    running_view and every request() inside ``within``): nothing is asked
    during the OUTAGE_BACKOFF a failed ask started, after it one caller
    probes while the others are told no; a failed ask (no reply in time,
    unreachable, a 5xx) starts the backoff and any answer ends it. Returns
    the raw reply."""
    global _probing
    if deadline - time.monotonic() <= 0:
        # The caller's own deadline first: an expired RPC fails closed for
        # itself, never standing in a backoff refusal (and its stale view).
        raise DeadlineSpent("the request's deadline ran out before the supervisor was asked")
    with _fence_lock:
        probe = False
        if _outage_until:
            if time.monotonic() < _outage_until or _probing:
                raise SupervisorNoReply("the supervisor is down; not asked again yet")
            _probing = probe = True
    try:
        try:
            resp = _bounded(path, deadline, params=params)
        except DeadlineSpent:
            raise  # a local condition: it says nothing about the supervisor
        except SupervisorError as exc:
            if _outage(exc):
                _start_outage()
            raise
        if resp.status_code >= 500:
            _start_outage()
        else:
            _answered()
        return resp
    finally:
        if probe:
            with _fence_lock:
                _probing = False


def _bounded(path, deadline, params=None):
    """GET ``path`` on a pooled worker, its reply by ``deadline`` or a
    :class:`SupervisorError` (the caller never waits past it)."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise DeadlineSpent("the request's deadline ran out before the supervisor was asked")
    client, pool = _fence_parts()
    send = _Send()
    future = pool.submit(_fetch, client, path, deadline, params, send)
    try:
        return future.result(timeout=left)
    except FutureTimeout as exc:
        future.cancel()
        if not send.give_up():
            # Never sent (queued, or its worker started too late): local.
            raise DeadlineSpent("the request's deadline ran out waiting for a worker") from exc
        raise SupervisorNoReply("no reply from the supervisor in time") from exc
    except (httpx.ConnectError, httpx.ConnectTimeout, FileNotFoundError, ConnectionRefusedError) as exc:
        raise NotSent(f"supervisor unreachable: {exc}") from exc
    except (httpx.TimeoutException, httpx.ReadError, httpx.RemoteProtocolError) as exc:
        raise SupervisorNoReply(f"no reply from the supervisor: {exc}") from exc
    except (httpx.TransportError, OSError) as exc:
        raise SupervisorUnavailable(f"supervisor unreachable: {exc}") from exc


def _outage(exc):
    """Whether ``exc`` means the supervisor can't answer: a transport
    failure or timeout against it, or a 5xx. Never a local condition (the
    caller's deadline, configuration) nor a definite reply."""
    if isinstance(exc, (DeadlineSpent, SupervisorDisabled)):
        return False
    status = getattr(exc, "status", None)
    return isinstance(exc, SupervisorUnavailable) or bool(status and status >= 500)


def running_view(app_id, fresh=True, deadline=None):
    """The supervisor's view of ``app_id``, asked now (bounded), or during
    an outage the last good one up to VIEW_STALE old; None when neither can
    be had (no supervisor, unknown app, down past VIEW_STALE). Every view is
    asked fresh (``fresh`` is kept for callers)."""
    with _fence_lock:
        hit = _views.get(app_id)
    try:
        view = get_app_bounded(app_id, deadline)  # the backoff is _ask's
    except NotFound:
        forget_view(app_id)
        return None
    except SupervisorError as exc:
        log.info("%s: supervisor view unavailable: %s", app_id, exc)
        if not _outage(exc):
            return None  # a definite refusal is no outage: nothing stands in
    else:
        if not isinstance(view, dict):
            return None
        with _fence_lock:
            _views[app_id] = (time.monotonic(), view)
        return view
    if hit is not None and time.monotonic() - hit[0] < VIEW_STALE:
        return hit[1]
    return None


def _start_outage():
    global _outage_until
    with _fence_lock:
        _outage_until = time.monotonic() + OUTAGE_BACKOFF


def _answered():
    """The supervisor answered: the outage (if any) is over."""
    global _outage_until
    with _fence_lock:
        _outage_until = 0.0


def forget_view(app_id):
    with _fence_lock:
        _views.pop(app_id, None)


def forget_views():
    global _outage_until, _probing
    with _fence_lock:
        _views.clear()
        _outage_until, _probing = 0.0, False


def list_apps():
    return request("GET", "/apps")["apps"]


INSTALL, SETTINGS, REBUILD = "install", "settings", "rebuild"


def put_app(app_id, *, version, token, slot, network, allow_lan=False, time_zone="UTC", hub_brand=None,
            mode=INSTALL, auto_update=None, legacy_time_zone="UTC", caps=None, expect_image=None):
    """Tell the supervisor what to run for ``app_id``.

    ``mode`` (install, settings or rebuild), ``auto_update`` and an empty
    ``time_zone`` are only sent to a supervisor that has them (NEW). Otherwise
    the hub sends today's body (``legacy_time_zone``), which an install means
    the same to either supervisor; a settings sync or rebuild re-probes a
    failed probe first and raises :class:`SupervisorUnavailable` if it still
    fails, and a rebuild to an OLD one raises :class:`Unsupported`. A 422
    naming a field it doesn't know (a stale cached flag) re-probes: only a
    confirmed OLD supervisor gets the legacy retry, and never for a rebuild.
    ``expect_image`` (rebuild only) is the build the hub checked: the
    supervisor refuses ``409 digest_changed`` if its catalog now names another.
    """
    caps = caps or capabilities()
    if caps == UNKNOWN and mode != INSTALL:
        caps = capabilities(fresh=True)
        if caps == UNKNOWN:
            raise SupervisorUnavailable("the supervisor can't be reached")
    legacy = {"version": version, "token": token, "slot": slot, "network": network,
              "allow_lan": bool(allow_lan), "time_zone": time_zone or legacy_time_zone, "hub_brand": hub_brand or {}}
    if caps != NEW:
        # OLD, or an install whose probe failed: today's body means the same
        # to either supervisor (mode install, auto_update kept as stored).
        if mode == REBUILD:
            raise Unsupported("the supervisor is too old for this")
        return request("PUT", f"/apps/{app_id}", json=legacy)
    body = {**legacy, "time_zone": time_zone, "mode": mode}
    if auto_update is not None:
        body["auto_update"] = bool(auto_update)
    # The hub's level isn't sent: the supervisor reads it live from the
    # broker (GET /_broker/level) before every start, so an older hub image
    # (which sends nothing) still stops what it can't police.
    if mode == REBUILD and expect_image:
        body["expect_image"] = expect_image
    try:
        return request("PUT", f"/apps/{app_id}", json=body,
                       timeout=START_TIMEOUT if mode == REBUILD else TIMEOUT)
    except Invalid as exc:
        if getattr(exc, "kind", "") != "extra_forbidden":
            raise
        forget_capabilities()
        if mode == REBUILD or capabilities(fresh=True) != OLD:
            raise
        log.info("%s: the supervisor is older than the hub thought; sending a plain PUT", app_id)
        return request("PUT", f"/apps/{app_id}", json=legacy)


def get_app(app_id):
    return request("GET", f"/apps/{app_id}")


def refresh_catalog():
    return request("POST", "/catalog/refresh", timeout=START_TIMEOUT)


def delete_app(app_id, purge_data=False):
    return request("DELETE", f"/apps/{app_id}", params={"purge_data": "true" if purge_data else "false"})


def start(app_id, wait=True):
    return request("POST", f"/apps/{app_id}/start", params={"wait": "true" if wait else "false"},
                   timeout=START_TIMEOUT if wait else TIMEOUT)


def stop(app_id):
    return request("POST", f"/apps/{app_id}/stop")


def restart(app_id):
    return request("POST", f"/apps/{app_id}/restart", timeout=START_TIMEOUT)


def activity(app_id):
    return request("POST", f"/apps/{app_id}/activity")


def hold(app_id, key, until, reason=""):
    """Keep ``app_id`` from idling until ``until`` (Unix time; a past time clears it)."""
    return request("PUT", f"/apps/{app_id}/holds/{key}", json={"until": until, "reason": reason})


def release(app_id, key):
    return request("DELETE", f"/apps/{app_id}/holds/{key}")


def wake_at(app_id, key, at, reason=""):
    """Start ``app_id`` at ``at`` (Unix time) if it's asleep then."""
    return request("PUT", f"/apps/{app_id}/wakes/{key}", json={"at": at, "reason": reason})


def cancel_wake(app_id, key):
    return request("DELETE", f"/apps/{app_id}/wakes/{key}")


def health(app_id):
    return request("GET", f"/apps/{app_id}/health")


def logs(app_id, lines=200):
    return request("GET", f"/apps/{app_id}/logs", params={"lines": int(lines)}, text=True)


def stats(app_id):
    return request("GET", f"/apps/{app_id}/stats")


def leftover_data(timeout=TIMEOUT):
    """``GET /data``: app data kept after an uninstall (``{"supported": 1, "leftovers": [...]}``)."""
    return request("GET", "/data", timeout=timeout)


def delete_data(app_id, generation):
    """``DELETE /data/{app_id}``: delete the kept data of ``generation`` (an opaque token from the listing).

    Returns ``(HTTP status, JSON)``: only a 200 confirms a delete, so the caller checks the status too.
    """
    return request("DELETE", f"/data/{app_id}", json={"generation": generation}, timeout=DATA_DELETE_TIMEOUT,
                   with_status=True)


async def astart(app_id, wait=True):
    return await arequest("POST", f"/apps/{app_id}/start", params={"wait": "true" if wait else "false"},
                          timeout=START_TIMEOUT if wait else TIMEOUT)


async def aactivity(app_id):
    return await arequest("POST", f"/apps/{app_id}/activity")
