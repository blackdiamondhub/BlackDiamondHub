"""Apps in their own containers, seen by the hub as plugin specs.

Each enabled :class:`~broker.models.AppInstall` becomes a :class:`RemoteSpec`
built from the manifest its runtime serves at ``GET /_bdh/manifest``. Its
hook attributes are markers (``remote:<app>:<hook>``) that
``hub.status._resolve`` turns into signed ``POST /_bdh/hook`` calls; the app
returns hook results already converted to the hub's JSON shapes, wrapped in
:class:`Converted` so the hub's converters pass them through.

App pages are on the app's own origin (``http://<hub host>:<app port>``) and
shown in an iframe by the shell page at ``/apps/<app>/<path>``. Paths an app
returns (images, card links, alert popups) are rewritten onto the hub:
``/apps/<app>/_raw/...`` for media, ``/apps/<app>/...`` for pages.
"""
import io
import itertools
import json
import logging
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace

import requests
from bdh_sdk.identity import signed_headers
from bdh_sdk.plugins import ALL_MODES, CHOICE, MULTI, Setting, stay_is_admin
from bdh_sdk.provides import MAX_SAVER_SOURCES, SAVER_TEXT_MAX, SaverSource
from bdh_sdk.tools import ToolError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import conf
from .paths import app_url

log = logging.getLogger(__name__)

PREFIX = "remote:"
MANIFEST_TIMEOUT = 5.0
HOT_MANIFEST_TIMEOUT = 2.0
MANIFEST_RETRY = 60.0
# How often to retry while an app's manifest is missing or an old version's.
STALE_RETRY = 10.0
# ... and while that app is stopped (each retry only asks the supervisor; the
# app is never woken for it). A retry interval, not a detection bound: a start
# the hub doesn't see is noticed on the first load after it (cached specs add
# up to STALE_RETRY). Seeing the app up (app_running) retries on the next load.
STOPPED_RETRY = 60.0
HOOK_TIMEOUT = (2.0, 5.5)
REMOTE_HOOKS = ("status", "shortcuts", "run_shortcut", "run_action", "stay", "card", "tools", "run_tool",
                "occupancy", "occupancy_status", "account", "account_accept")
# An assistant tool may take a while (it may call out to a service).
TOOL_TIMEOUT = (2.0, 20.0)
# Occupancy hooks only record the request; allow for a busy app thread.
OCCUPANCY_TIMEOUT = (2.0, 10.0)
# How old a sleeping app's cached tiles may get before the hub wakes it, unless
# its manifest says otherwise (``wake_every``).
DEFAULT_WAKE_EVERY = 6 * 3600


class RemoteError(Exception):
    pass


class Refused(RemoteError):
    """The app turned an occupancy request down (bdh_sdk.occupancy.OccupancyError)."""


class Stale(RemoteError):
    """The install moved on (a newer install attempt or version, or a newer
    fetch) while its manifest was being fetched; nothing was written."""


class Unverified(RemoteError):
    """The manifest couldn't be tied to the image running now (the supervisor
    couldn't say, or the image changed during the fetch); nothing was written."""


class Stopped(RemoteError):
    """The app is stopped and the call may not wake it (from :func:`fetch_manifest`)."""


class _NotRunning(requests.ConnectionError):
    """:func:`_ready`: the supervisor says the app is stopped and it may not wake."""


class Held(RemoteError):
    """The app runs an image its stored manifest wasn't verified for (or the
    supervisor can't say which): nothing app-derived is dispatched until the
    new manifest is (#505)."""


def live_image(install, fresh=False):
    """The image the supervisor runs for ``install``'s version per its current
    view (cached 2 s): an image, None when it can't say, or "off" when no
    supervisor is configured. ``fresh`` asks the supervisor now (no cache):
    what a dispatch that sends app-bound data checks (#505)."""
    from hub import guest_access

    from . import supervisor

    if fresh and supervisor.enabled():
        try:
            view = supervisor.get_app(install.app_id)
        except supervisor.SupervisorError:
            return None
        return guest_access.running_image(view, install.version)
    views = guest_access.supervisor_views()
    if views == "off":
        return "off"
    if not isinstance(views, dict):
        return None
    return guest_access.running_image(views.get(install.app_id), install.version)


def dispatchable(install):
    """Whether hooks, providers and actions of ``install`` may run: always for
    in-process and external apps; for a container the supervisor runs, only
    while its live image is the one ``manifest_image`` was verified against.
    With no supervisor configured (dev hubs, tests) there is no image to
    check, so it isn't held."""
    if not getattr(install, "is_container", False):
        return True
    image = live_image(install)
    if image == "off":
        return True
    return bool(image) and image == install.manifest_image


def deliverable(app_id):
    """:func:`dispatchable` by id, for results already in hand: True for apps
    the hub runs itself (not installed apps)."""
    with _lock:
        install = _installs.get(app_id)
    if install is None:
        from django.conf import settings

        from .models import AppInstall

        if any(getattr(s, "id", None) == app_id for s in getattr(settings, "HUB_PLUGINS", ())):
            return True  # built in
        try:
            install = AppInstall.objects.filter(app_id=app_id, enabled=True).first()
        except Exception as exc:  # before migrations, or from async code
            log.debug("deliverable(%s): %s", app_id, exc)
            return False
        if install is None:
            return True
    return dispatchable(install)

class Asleep(RemoteError):
    """An on-demand app is stopped and the hook may not wake it: serve what the
    hub has cached, or call again inside :func:`waking`."""

    def __init__(self, app_id, wake_every):
        super().__init__(f"{app_id} is asleep")
        self.app_id = app_id
        self.wake_every = wake_every


_wake_state = threading.local()


@contextmanager
def waking(if_desired=None):
    """Let tile hooks called in this block start a sleeping app. With ``if_desired`` (the hub's reads pass
    ``"idle"``) the start is conditional (``supervisor.start``): an app an admin stopped, or one in a crash
    backoff, stays as it is, and a supervisor that can't compare starts nothing."""
    before = getattr(_wake_state, "on", False), getattr(_wake_state, "if_desired", None)
    _wake_state.on, _wake_state.if_desired = True, if_desired
    try:
        yield
    finally:
        _wake_state.on, _wake_state.if_desired = before


def can_sleep(install):
    """On-demand apps the supervisor runs are stopped when idle."""
    from . import supervisor

    return install.is_container and install.lifecycle == "on_demand" and supervisor.enabled()


def wake_every(install):
    value = (install.manifest or {}).get("wake_every")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return DEFAULT_WAKE_EVERY


class Converted:
    """A hook result the app already converted; the hub's converters return
    ``value`` untouched."""

    __slots__ = ("value",)

    def __init__(self, value):
        self.value = value

    def __repr__(self):
        return f"Converted({self.value!r})"


# --- origins ---------------------------------------------------------------

def hostname(host):
    """``host`` (a Host header) without its port; IPv6 keeps its brackets."""
    host = (host or "").strip()
    if host.startswith("["):
        end = host.find("]")
        return host[:end + 1] if end != -1 else host
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def _origin(host, port):
    name = hostname(host) or "localhost"
    return f"http://{name}" if int(port) == 80 else f"http://{name}:{int(port)}"


def hub_origin(host):
    return _origin(host, conf.hub_port())


def app_origin(port, host):
    return _origin(host, port)


# --- calling an app --------------------------------------------------------


def _upstream(install):
    if not install.upstream:
        raise RemoteError(f"{install.app_id} has no upstream")
    return install.upstream.rstrip("/")


# What the SDK runtime answers (403) when a request isn't signed with its token.
AUTH_REJECTED = "not signed by the hub"


def auth_rejected(status, text):
    """True if the app refused a call's signature (not one of its own 403s)."""
    return status == 403 and (text or "").lstrip().startswith(AUTH_REJECTED)


def _rejected(resp):
    return resp.status_code == 403 and auth_rejected(403, resp.text)


def send_signed(install, send):
    """``send(token)`` → Response, signed for ``install`` (#505).

    While a token change is pending the previous token signs first; after an
    auth refusal the new one is tried once, and only a successful answer to
    it (< 400) confirms the change (:func:`tokens.confirm_token`). No other
    retries.
    """
    from .tokens import confirm_token, signing_tokens

    tokens = signing_tokens(install)
    resp = send(tokens[0][0])
    if len(tokens) == 1 or not _rejected(resp):
        return resp
    resp.close()
    token, generation = tokens[1]
    resp = send(token)
    if resp.status_code < 400 and confirm_token(install, generation):
        log.info("%s runs its new token: change confirmed", install.app_id)
    return resp


def signed_request(install, method, path, payload=None, timeout=HOOK_TIMEOUT, identity=None, wake=True,
                   guard=None, image=None):
    """A signed call from the hub to the app's runtime; returns the Response.

    ``guard()`` (optional) is asked right before every send (after a wake, and on the token retry
    too) and again once the answer is in: when it says False nothing more is sent, the answer is
    dropped and :class:`Held` is raised. Appliance calls pass one that checks the image the work was
    admitted for still runs (``appliances.connector``).

    ``image`` (a build, by digest) pins every send to it at the app's end too: the supervisor
    forwards it only while that build runs, holding the lock every container swap takes until the
    answer is in (:func:`supervisor.dispatch`), so a swap can't slip in between the hub's check and
    the send. A supervisor that can't do that gets nothing (:class:`Held`), and so does a pinned call
    with no supervisor configured: a container app is never sent app-bound data directly, past the
    only component that can say which build runs."""
    from . import supervisor

    body = b"" if payload is None else json.dumps(payload, separators=(",", ":")).encode()
    url = _upstream(install) + path
    pinned = bool(image)
    if pinned and not supervisor.enabled():
        raise Held(f"{install.app_id}: no supervisor to pin the call to its admitted build")

    def check():
        if guard is not None and not guard():
            raise Held(f"{install.app_id}: the image it was admitted for no longer runs")

    def send(token):
        check()
        headers = signed_headers(token, method, path, identity=identity, body=body)
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if pinned:
            return _dispatch(install, image, method, path, headers, body, timeout)
        return requests.request(method, url, data=body or None, headers=headers, timeout=timeout)

    def accept(resp):
        try:
            check()
        except Held as exc:
            exc.sent = True  # the answer is in: the request reached the app
            resp.close()
            raise
        return resp

    _ready(install, wake)
    try:
        return accept(send_signed(install, send))
    except requests.ConnectionError:
        # An on-demand container app may be stopped: start it and try once more.
        if not wake or not _wake(install):
            raise
    return accept(send_signed(install, send))


#: The result push's whole send (connect, request, answer) ends by this many seconds, whatever the app does
#: (r1 M7): it runs under the install fence, which every identity change of the install waits for.
PUSH_DEADLINE = 3.0
#: At most this much of the app's answer to a push is read (it is only looked at for its status).
PUSH_ANSWER_MAX = 64 * 1024


class PinnedResponse:
    """What :func:`send_pinned_token` answers: the status and (at most :data:`PUSH_ANSWER_MAX` of) the body."""

    def __init__(self, status_code, content=b""):
        self.status_code, self.content = status_code, content

    def close(self):
        pass


def _cut(sock):
    """The deadline passed: shut the socket, so whatever read or write is in progress ends now."""
    import socket

    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def send_pinned_token(install, token, method, path, payload, deadline=PUSH_DEADLINE):
    """One call signed with exactly ``token`` (M3 PR2, the result push): no other generation is tried,
    the app is never woken and no token change is confirmed from here. A redirect is an answer, never
    followed (r1 M7); the whole send ends by ``deadline`` seconds (a watchdog shuts the socket: an app that
    drips its answer can't hold the caller's fence); one more try, with the same token, only when the first
    couldn't connect. Returns a :class:`PinnedResponse`; raises ``requests.Timeout`` past the deadline and
    ``requests.ConnectionError`` when it can't be sent."""
    import http.client
    from urllib.parse import urlsplit

    body = json.dumps(payload, separators=(",", ":")).encode()
    url = urlsplit(_upstream(install) + path)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise RemoteError(f"{install.app_id}: no http upstream to push to")
    target = url.path + (f"?{url.query}" if url.query else "")
    headers = signed_headers(token, method, path, body=body)
    headers["Content-Type"] = "application/json"
    end = time.monotonic() + deadline
    cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection

    def once():
        left = end - time.monotonic()
        if left <= 0:
            raise requests.Timeout(f"{install.app_id}: push deadline passed")
        conn = cls(url.hostname, url.port, timeout=left)
        fired, socks = [], []

        def cut():
            fired.append(True)
            for s in socks:  # the connected socket itself: http.client drops conn.sock once an answer will close
                _cut(s)

        watchdog = threading.Timer(left, cut)
        watchdog.daemon = True
        watchdog.start()
        connected = False
        try:
            conn.connect()
            socks.append(conn.sock)
            connected = True
            conn.request(method, target, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read(PUSH_ANSWER_MAX)
            if fired or time.monotonic() >= end:
                # Cut short at the deadline: a shut socket reads as an early end, not an error.
                raise requests.Timeout(f"{install.app_id}: push deadline passed")
            return PinnedResponse(resp.status, data)
        except (OSError, http.client.HTTPException) as exc:
            if fired or time.monotonic() >= end:
                raise requests.Timeout(f"{install.app_id}: push deadline passed") from exc
            err = requests.ConnectionError(f"{install.app_id}: {exc}")
            err.connected = connected
            raise err from exc
        finally:
            watchdog.cancel()
            conn.close()

    try:
        return once()
    except requests.ConnectionError as exc:
        if getattr(exc, "connected", True):
            raise  # it may have been taken: never sent twice
        return once()


def _dispatch(install, image, method, path, headers, body, timeout):
    """One send through :func:`supervisor.dispatch`, as a ``requests.Response``. A stopped app is a
    ConnectionError (the caller wakes it and tries once more, pinned again); another build is
    :class:`Held`; a supervisor that can't pin, or can't be asked, is a RemoteError (nothing sent)."""
    from broker.services import _same_build

    from . import supervisor

    if isinstance(timeout, tuple):
        timeout = max(t for t in timeout if t is not None)
    timeout = max(1.0, min(float(timeout or HOOK_TIMEOUT), 30.0))
    try:
        status, content_type, data, served, token_fp = supervisor.dispatch(
            install.app_id, image, method, path, headers, body, timeout)
    except supervisor.Conflict as exc:
        if exc.kind == "not_running":
            raise _NotRunning(f"{install.app_id} isn't running") from None
        raise Held(f"{install.app_id}: the supervisor runs another build than the one admitted") from None
    except supervisor.Unsupported as exc:
        log.warning("%s: not sent: %s", install.app_id, exc)
        raise Held(f"{install.app_id}: {exc}") from None
    except supervisor.SupervisorError as exc:
        if exc.status == 502:
            raise requests.ConnectionError(f"{install.app_id} didn't answer") from None
        err = RemoteError(f"{install.app_id}: the supervisor: {exc}")
        err.sent = True  # a lost or bad reply from the supervisor: it may have forwarded the call
        raise err from None
    if not _same_build(served, image):
        exc = Held(f"{install.app_id}: answered by another build than the one admitted")
        exc.sent = True  # a build answered it, so it was delivered
        raise exc
    resp = requests.Response()
    resp.status_code = status
    resp._content = data
    resp.raw = io.BytesIO(data)  # so close() works on every path, as on a real response
    resp.encoding = "utf-8"
    resp.url = path
    # Who answered, as the supervisor checked it under the app's lock: the build and the fingerprint of
    # the token its container runs. Appliance results are committed only if both are the approved ones
    # (``appliances.bindings.identity_ok``).
    resp.bdh_served = (served, token_fp)
    if content_type:
        resp.headers["Content-Type"] = content_type
    return resp


def post_form(app_id, path, data, identity=None, timeout=HOOK_TIMEOUT):
    """POST form ``data`` to one of ``app_id``'s pages as the hub; returns the Response.

    Signed like a proxied visitor request (pages don't sign the body), so the
    app sees ``identity`` as its ``request.user``. Raises RemoteError.
    """
    from django.core.exceptions import ObjectDoesNotExist

    try:
        install = _install(app_id)
    except ObjectDoesNotExist as exc:
        raise RemoteError(f"{app_id} isn't installed") from exc
    url = _upstream(install) + path
    try:
        _ready(install, True)
    except requests.ConnectionError as exc:
        raise RemoteError(f"{app_id} {path}: {exc}") from exc
    def send(token):
        headers = signed_headers(token, "POST", path, identity=identity)
        return requests.request("POST", url, data=data, headers=headers, timeout=timeout)

    for attempt in (0, 1):
        try:
            return send_signed(install, send)
        except requests.ConnectionError as exc:
            # An on-demand container app may be stopped: start it and try once more.
            if attempt or not _wake(install):
                raise RemoteError(f"{app_id} {path}: {exc}") from exc
        except requests.RequestException as exc:
            raise RemoteError(f"{app_id} {path}: {exc}") from exc


def _ready(install, wake):
    """Start a stopped on-demand app before calling it, or raise ConnectionError if it may not wake.

    A stopped container's address doesn't refuse connections, it goes unanswered
    until ARP gives up (up to the connect timeout, and twice when a tile then
    wakes it), so ask the supervisor first unless the hub saw the app up just now.
    """
    from . import lifecycle, supervisor

    if not can_sleep(install) or lifecycle.known_running(install.app_id):
        return
    try:
        running = supervisor.get_app(install.app_id).get("running")
    except supervisor.SupervisorError:
        return  # unknown: just try the connection
    if running is True:
        lifecycle.seen(install)
    elif running is False and (not wake or not _wake(install)):
        raise _NotRunning(f"{install.app_id} is stopped")


def _wake(install):
    from . import lifecycle, supervisor

    if not getattr(install, "is_container", False) or not supervisor.enabled():
        return False
    condition = getattr(_wake_state, "if_desired", None)
    try:
        if condition is None:
            view = supervisor.start(install.app_id, wait=True)
        else:
            view = supervisor.start(install.app_id, wait=True, if_desired=condition)
    except supervisor.SupervisorError as exc:
        log.info("%s: couldn't start it: %s", install.app_id, exc)
        return False
    if view.get("healthy") is False:
        return False
    lifecycle.seen(install)
    return True


def call_hook(app_id, hook, timeout=HOOK_TIMEOUT, *, wake=True, **args):
    """Run ``hook`` in ``app_id``'s container and return its JSON result.

    With ``wake=False`` a stopped on-demand app is left asleep (:class:`Asleep`).
    """
    install = _install(app_id)
    if not dispatchable(install):
        # Before any request or wake: the stored manifest isn't this image's.
        raise Held(f"{app_id} {hook}: held until its manifest is verified for the running build")
    sleepy = not wake and can_sleep(install)
    payload = {"hook": hook, **{k: v for k, v in args.items() if v is not None}}
    try:
        resp = signed_request(install, "POST", "/_bdh/hook", payload, timeout=timeout, wake=not sleepy)
    except requests.ConnectionError as exc:
        if sleepy:
            raise Asleep(app_id, wake_every(install)) from exc
        raise RemoteError(f"{app_id} {hook}: {exc}") from exc
    except requests.RequestException as exc:
        raise RemoteError(f"{app_id} {hook}: {exc}") from exc
    if resp.status_code == 422 and hook == "run_tool":
        # The tool reported a failure for the assistant (bdh_sdk.tools.ToolError).
        try:
            message = resp.json()["message"]
        except (ValueError, KeyError, TypeError):
            message = ""
        raise ToolError(str(message or "the tool failed")[:300])
    if resp.status_code == 422 and hook == "occupancy":
        try:
            message = resp.json()["message"]
        except (ValueError, KeyError, TypeError):
            message = ""
        raise Refused(str(message or "refused")[:300])
    if resp.status_code != 200:
        raise RemoteError(f"{app_id} {hook}: HTTP {resp.status_code}")
    try:
        return resp.json()["result"]
    except (ValueError, KeyError, TypeError) as exc:
        raise RemoteError(f"{app_id} {hook}: bad reply") from exc


def _requested(install, manifest):
    """The manifest's permissions, minus contract reads a catalog app's
    approved catalog entry doesn't ask for (logged; they'd grant nothing anyway)."""
    from . import contracts

    asked = sorted({p for p in manifest.get("permissions") or () if isinstance(p, str)})
    if not install.is_container:
        return asked
    catalog_asked = set(install.requested_permissions or ())
    extra = {p for p in asked if contracts.is_read(p) and p not in catalog_asked}
    extra |= {contracts.permission(c) for c in contracts.manifest_reads(manifest)} - catalog_asked
    if extra:
        log.warning("%s: ignoring reads its catalog entry doesn't ask for: %s", install.app_id,
                    ", ".join(sorted(extra)))
    return [p for p in asked if p not in extra]


def running_image(install, any_version=False):
    """The image the supervisor runs for ``install``'s version right now: "" for
    a genuinely external app (not a container the supervisor runs), None when
    it can't be told (installing, mid-upgrade, another version, supervisor
    down, or the supervisor off or half-configured for a catalog container:
    that fails closed rather than passing as unmanaged). ``any_version``: what
    runs whatever version the hub's row says (still None mid-upgrade): a token
    is re-paired with what runs, even when a crash left the row ahead of it."""
    from hub import guest_access

    from . import supervisor

    if not getattr(install, "is_container", False):
        return ""
    if not supervisor.enabled():
        log.info("%s: image not verified: the supervisor is not configured", install.app_id)
        return None
    try:
        view = supervisor.get_app(install.app_id)
    except supervisor.SupervisorError as exc:
        log.info("%s: image not verified: %s", install.app_id, exc)
        return None
    return guest_access.running_image(view, None if any_version else install.version)


def running_build(install):
    """``(image, version)`` the supervisor runs for ``install`` right now, whatever version the hub's row
    says, both read from one view (a re-pair puts the token and the row's version on what runs, hub M2);
    ``(None, None)`` when that can't be told (as :func:`running_image`), ``("", "")`` for an app the
    supervisor doesn't run."""
    from hub import guest_access

    from . import supervisor

    if not getattr(install, "is_container", False):
        return "", ""
    if not supervisor.enabled():
        return None, None
    try:
        view = supervisor.get_app(install.app_id)
    except supervisor.SupervisorError as exc:
        log.info("%s: build not verified: %s", install.app_id, exc)
        return None, None
    image = guest_access.running_image(view, None)
    version = view.get("installed_version") if image else None
    return (image, version) if image and version else (None, None)


def fetch_manifest(install, timeout=MANIFEST_TIMEOUT, wake=True, attempt=None):
    """Fetch and save ``install``'s manifest; returns it (raises RemoteError).

    The write is bound to ``attempt`` (by default the install attempt the row
    had when it was read) and to its version, and never replaces a fetch that
    started later, so a slow fetch for an older install or version writes
    nothing (:class:`Stale`). The image the supervisor ran just before and just
    after the fetch is stored with the manifest (``manifest_image``) when both
    agree. Otherwise the fetch is unverified and writes nothing at all
    (:class:`Unverified`, R-5): not the manifest, its time, the permissions or
    the runtime fields, and no guest opt-in or drop is applied from it.
    """
    from django.db import transaction
    from django.db.models import Q

    from hub import guest_access

    from .models import AppInstall

    attempt = attempt or install.install_attempt
    started = timezone.now()
    # The image the stored manifest was verified for, as it is now: the write
    # below only lands if no other fetch replaced it meanwhile (#505).
    seen = AppInstall.objects.filter(pk=install.pk).values_list("manifest_image", flat=True).first()
    before = running_image(install)
    try:
        resp = signed_request(install, "GET", "/_bdh/manifest", timeout=timeout, wake=wake)
    except _NotRunning as exc:
        raise Stopped(f"{install.app_id} manifest: {exc}") from exc
    except requests.RequestException as exc:
        raise RemoteError(f"{install.app_id} manifest: {exc}") from exc
    if resp.status_code != 200:
        raise RemoteError(f"{install.app_id} manifest: HTTP {resp.status_code}")
    try:
        manifest = resp.json()
    except ValueError as exc:
        raise RemoteError(f"{install.app_id} manifest: not JSON") from exc
    if not isinstance(manifest, dict) or manifest.get("id") != install.app_id:
        raise RemoteError(f"{install.app_id} manifest: wrong app id")
    after = running_image(install) if before else before
    # "" before and after: no supervisor runs it, so there's no image to check.
    unmanaged = before == ""
    if not (unmanaged or (before and before == after)):
        # R-5: nothing is written from a fetch that can't be tied to the image
        # running now (the supervisor couldn't say, or the image changed during
        # it): what was verified before stays as it was, and a later fetch tries again.
        log.info("%s: manifest not verified against the running image; nothing saved", install.app_id)
        raise Unverified(f"{install.app_id} manifest: not verified against the running image")
    now = timezone.now()
    fields = {
        "manifest": manifest,
        "manifest_fetched_at": now,
        "manifest_image": None if unmanaged else before,
        "requested_permissions": _requested(install, manifest),
    }
    for name in ("network", "lifecycle"):
        if isinstance(manifest.get(name), str):
            fields[name] = manifest[name]
    if isinstance(manifest.get("memory_mb"), int):
        fields["memory_mb"] = manifest["memory_mb"]
    # update() skips post_save, so the spec cache isn't thrown away mid-build.
    with transaction.atomic():
        # A new manifest_image changes the build approved for the app's appliance bindings: lock the
        # install, then its bindings, first (appliances.bindings.lock_identity), so no commit of an
        # answer checked against the old one is in flight.
        from appliances.bindings import lock_identity

        # The guest list before the install (plan §2, r5): on_manifest below may change it, and every
        # writer of it takes it before any install row.
        guest_access.lock_list(by="update")
        lock_identity(install.pk)
        written = (AppInstall.objects
                   .filter(pk=install.pk, install_attempt=attempt, version=install.version)
                   .filter(Q(manifest_fetched_at__isnull=True) | Q(manifest_fetched_at__lt=started))
                   .filter(Q(manifest_image__isnull=True) if seen is None else Q(manifest_image=seen))
                   .update(**fields))
        if not written:
            raise Stale(f"{install.app_id} manifest: the install changed while it was fetched")
        result = guest_access.on_manifest(install, manifest, attempt)
    for name, value in fields.items():
        setattr(install, name, value)
    install.guest_result = result
    return manifest


VERIFY_EVERY = 60.0
_verify_last = {}


def verify_later(app_id):
    """In the background, fetch ``app_id``'s manifest again if it isn't
    verified against the image it runs (``hub.guest_access.needs_verify``).
    Called when the hub sees the app up, so it never wakes the app; at most
    once a minute per app."""
    from . import supervisor

    if not supervisor.enabled():
        return
    now = time.monotonic()
    with _lock:
        if now - _verify_last.get(app_id, -VERIFY_EVERY) < VERIFY_EVERY:
            return
        _verify_last[app_id] = now
    threading.Thread(target=_verify, args=(app_id,), daemon=True, name=f"guest-verify-{app_id}").start()


def _verify(app_id):
    from django.db import connections

    from hub import guest_access

    from .models import AppInstall

    try:
        if app_id not in guest_access.needs_verify():
            return
        install = AppInstall.objects.filter(app_id=app_id, enabled=True).first()
        if install is not None:
            fetch_manifest(install, wake=False)
            installs_changed()
            from appliances import bindings

            from . import leases

            try:
                # A rebuild the supervisor made on its own: the hub admits it, or holds it, now.
                bindings.admit_running(install)
            except leases.Busy:
                pass  # the operation holding the app admits it
    except RemoteError as exc:
        log.info("%s: not verified yet: %s", app_id, exc)
    except Exception:
        log.exception("%s: verify failed", app_id)
    finally:
        connections.close_all()


# --- URL rewriting -----------------------------------------------------------

def page_url(app_id, path):
    """A page of the app, shown in the hub's shell (None for a bad path, see broker.paths)."""
    return app_url(app_id, path)


def raw_url(app_id, path):
    """Media from the app (an image, a sound), fetched through the hub."""
    if isinstance(path, str) and path.startswith(("http://", "https://")):
        return path
    return app_url(app_id, path, "/_raw") or ""


def static_url(app_id, icon):
    if isinstance(icon, str) and icon.startswith(("http://", "https://", "/")):
        return raw_url(app_id, icon)
    return raw_url(app_id, "/static/" + str(icon or "").lstrip("/"))


def _fix_status(app_id, value):
    from hub.status import clean_remote_status

    # Checked here as for in-process apps: an invalid action or row is left
    # out, an invalid stepper drops only itself (#542).
    value = clean_remote_status(value)
    if isinstance(value, dict):
        for row in value.get("rows") or ():
            if isinstance(row, dict):
                row["image"] = raw_url(app_id, row.get("image"))
    return value


def _fix_card(app_id, value):
    if isinstance(value, dict) and value.get("url"):
        value["url"] = page_url(app_id, value["url"])
    return value


def _fix_stay(_app_id, value):
    from hub.status import valid_stay_id

    if isinstance(value, dict):
        for key in ("arrival", "checkout"):
            if isinstance(value.get(key), str):
                value[key] = parse_datetime(value[key])
        if "id" in value and not valid_stay_id(value["id"]):
            del value["id"]
        value["admin"] = stay_is_admin(value)
    return value


def _fix_saver(app_id, value):
    # Only paths on the app's own origin: an absolute URL could point the screen anywhere.
    out = []
    for img in value if isinstance(value, list) else ():
        url = app_url(app_id, img.get("url"), "/_raw") if isinstance(img, dict) else None
        if not url:
            continue
        img["url"] = url
        for key in ("id", "label", "caption"):
            if isinstance(img.get(key), str):
                img[key] = img[key][:SAVER_TEXT_MAX]
        out.append(img)
    return out


_FIXES = {"status": _fix_status, "card": _fix_card, "stay": _fix_stay,
          "provide:saver": _fix_saver}


def parse_marker(path):
    """``(app_id, hook)`` from a ``remote:`` marker, else None."""
    if not isinstance(path, str) or not path.startswith(PREFIX):
        return None
    app_id, _, hook = path[len(PREFIX):].partition(":")
    return app_id, hook


def is_marker(path):
    return parse_marker(path) is not None


def hook(path):
    """The callable ``hub.status`` runs for the marker ``path``."""
    app_id, name = parse_marker(path)
    fix = _FIXES.get(name, lambda _id, v: v)

    if name == "run_shortcut":
        def run(shortcut_id, mode=None):
            return call_hook(app_id, "run_shortcut", shortcut_id=shortcut_id, mode=mode)
    elif name == "run_action":
        def run(row_id, action_id, mode=None):
            return call_hook(app_id, "run_action", row_id=row_id, action_id=action_id, mode=mode)
    elif name == "run_tool":
        def run(tool_id, args, mode=None, prefs=None):
            return call_hook(app_id, "run_tool", TOOL_TIMEOUT, tool_id=tool_id, args=args, mode=mode, prefs=prefs)
    elif name.startswith("provide:"):
        capability = name.split(":", 1)[1]

        def run(mode=None):
            return Converted(fix(app_id, call_hook(app_id, "provide", capability=capability,
                                                   wake=_may_wake())))
        run.keep_for = lambda: _keep_for(app_id)
    elif name == "status":
        # Polled all day, so it doesn't wake a sleeping app. Per role, with a status ticket for that role
        # when the app asks for one (M8 plan §2.10).
        def run(mode=None):
            return Converted(fix(app_id, call_hook(app_id, name, mode=mode, ticket=status_ticket(app_id, mode),
                                                   wake=_may_wake())))
        run.keep_for = lambda: _keep_for(app_id)
    else:
        # Tile hooks: polled all day, so they don't wake a sleeping app.
        def run(mode=None):
            return Converted(fix(app_id, call_hook(app_id, name, mode=mode, wake=_may_wake())))
        run.keep_for = lambda: _keep_for(app_id)
    run.__qualname__ = f"remote[{app_id}].{name}"
    return run


def status_ticket(app_id, mode):
    """A ``status`` ticket for ``mode`` (``broker.tickets``, kind status, 60 s), or None.

    Only for an app whose manifest says ``status_ticket: true`` (SDK 0.67+ sets it when the app's status
    hook takes a ``ticket``): an older runtime's hook would refuse the argument. The ticket lets the
    app's admin line read ``appliances.view`` uncapped (no detail); a guest one is capped. It travels only
    in this hook call; the answer is cached for ``mode`` only (hub.status)."""
    from hub.plugins import ALL_MODES

    from . import tickets

    if mode not in ALL_MODES:
        return None
    try:
        install = _install(app_id)
    except Exception:  # noqa: BLE001 - no install: no ticket (the call itself reports it)
        return None
    if (install.manifest or {}).get("status_ticket") is not True or not install.generation:
        return None
    return tickets.mint_status(app_id=app_id, install_pk=install.pk, generation=install.generation,
                               principal_class=mode)


def _may_wake():
    return getattr(_wake_state, "on", False)


def _keep_for(app_id):
    """How long the hub should keep this app's last good results: long enough
    to show while it sleeps."""
    try:
        install = _install(app_id)
    except Exception:
        return 0
    return wake_every(install) + 3600 if can_sleep(install) else 0


# --- specs -------------------------------------------------------------------

@dataclass(frozen=True)
class RemoteTile:
    title: str
    url_name: str
    url: str
    icon: str
    section: str
    subtitle: str = ""
    order: int = 100
    modes: frozenset = ALL_MODES
    icon_on: str = ""


@dataclass(frozen=True)
class RemotePage:
    title: str
    url: str
    subtitle: str = ""
    icon: str = "fas fa-sliders"
    url_name: str = ""


@dataclass(frozen=True)
class RemoteSetting(Setting):
    """A setting declared by a container app. Dynamic choices come from its
    ``setting_options`` hook."""

    app_id: str = ""

    @property
    def options(self):
        if self.choices_from:
            try:
                pairs = call_hook(self.app_id, "setting_options", key=self.key)
                return tuple((p[0], str(p[1])) for p in pairs or ())
            except Exception:
                log.warning("choices for %s setting %r failed", self.app_id, self.key, exc_info=True)
                return ()
        return Setting.options.fget(self)


@dataclass(frozen=True)
class RemoteSpec:
    """Quacks like ``bdh_sdk.plugins.PluginSpec`` for the parts the hub reads."""

    id: str
    port: int
    version: str = ""
    # Changes with every install, update and new manifest; the hub's hook
    # caches are keyed by it so nothing cached outlives the version it came from.
    revision: str = ""
    tiles: tuple = ()
    status: str | None = None
    shortcuts: str | None = None
    run_shortcut: str | None = None
    run_action: str | None = None
    stay: str | None = None
    card: str | None = None
    tools: str | None = None
    run_tool: str | None = None
    occupancy: str | None = None
    occupancy_status: str | None = None
    # bdh-sdk 0.68+: a connector's cloud sign-in on its Settings page (hub_settings.account).
    account: str | None = None
    account_accept: str | None = None
    account_settings: tuple = ()
    occupancy_label: str = ""
    assistant: bool = True
    settings: tuple = ()
    settings_pages: tuple = ()
    provides: dict = field(default_factory=dict, hash=False)
    stat_keys: tuple = ()
    saver_sources: tuple = ()
    permissions: tuple = ()
    # "connector" apps read vendor appliances for the hub (appliances/).
    kind: str = "app"
    appliance_types: tuple = ()
    app: None = None
    urls: None = None
    websocket_routes: None = None
    remote: bool = True

    @property
    def prefix(self):
        return f"apps/{self.id}/"


def _tiles(app_id, manifest):
    from hub.plugins import SECTIONS

    tiles = []
    for t in manifest.get("tiles") or ():
        url = page_url(app_id, t.get("url"))
        if not url or t.get("section") not in SECTIONS or not t.get("title"):
            continue
        # No modes: every role. Only unknown roles: nobody (a newer SDK's role this hub can't grant).
        modes = frozenset(m for m in t["modes"] if m in ALL_MODES) if t.get("modes") else ALL_MODES
        tiles.append(RemoteTile(
            title=str(t["title"]), url_name=str(t.get("url_name") or t["url"]), url=url,
            icon=static_url(app_id, t.get("icon")), section=t["section"],
            subtitle=str(t.get("subtitle") or ""), order=int(t.get("order") or 100), modes=modes,
            icon_on=static_url(app_id, t.get("icon_on")) if t.get("icon_on") else ""))
    return tuple(tiles)


def _settings(app_id, manifest):
    out = []
    for s in manifest.get("settings") or ():
        try:
            dynamic = bool(s.get("dynamic_choices"))
            choices = tuple(tuple(c) if isinstance(c, list) else c for c in s.get("choices") or ())
            if s.get("type") in (CHOICE, MULTI) and not dynamic and not choices:
                continue
            out.append(RemoteSetting(
                key=s["key"], label=s["label"], type=s.get("type") or "str", default=s.get("default"),
                help=s.get("help") or "", choices=choices,
                choices_from=f"{PREFIX}{app_id}" if dynamic else "",
                minimum=s.get("minimum"), maximum=s.get("maximum"), unit=s.get("unit") or "",
                # bdh-sdk 0.65.0b3+: "text" rows carry their bounds; Setting
                # rejects a text row whose bounds are missing or malformed (and
                # bounds on any other type), so it's dropped here, never shown
                # as an unbounded field.
                max_length=s.get("max_length"), placeholder=s.get("placeholder", ""),
                site_facts_note=s.get("site_facts_note", False),
                app_id=app_id))
        except (KeyError, TypeError, ValueError):
            log.warning("%s: skipping bad setting %r", app_id, s)
    return tuple(out)


def _pages(app_id, manifest):
    pages = []
    for p in manifest.get("settings_pages") or ():
        url = page_url(app_id, p.get("url"))
        if url and p.get("title"):
            pages.append(RemotePage(title=str(p["title"]), url=url, subtitle=str(p.get("subtitle") or ""),
                                    icon=str(p.get("icon") or "fas fa-sliders")))
    return tuple(pages)


def _saver_sources(app_id, manifest):
    # Checked entry by entry, so one bad source doesn't hide the app's others.
    out, keys = [], set()
    for s in manifest.get("saver_sources") or ():
        if len(out) >= MAX_SAVER_SOURCES:
            log.warning("%s: more than %d saver sources; ignoring the rest", app_id, MAX_SAVER_SOURCES)
            break
        try:
            src = SaverSource(key=s["key"], title=s["title"], description=s.get("description") or "",
                              kind=s.get("kind"))
        except (AttributeError, KeyError, TypeError, ValueError):
            log.warning("%s: skipping bad saver source %r", app_id, s)
            continue
        if src.key in keys:
            log.warning("%s: skipping duplicate saver source %r", app_id, src.key)
            continue
        keys.add(src.key)
        out.append(src)
    return tuple(out)


CAPABILITIES = ("ui", "tools", "connector")


def capabilities(manifest):
    """What an app's manifest says it does: a frozenset of ``ui``, ``tools`` and ``connector``.

    bdh-sdk 0.66+ manifests list ``capabilities``; older ones only say ``kind: "connector"`` (a
    headless connector) or nothing (an app with pages). Unknown capabilities are dropped. The only
    place that reads ``kind`` (a static test keeps it so).
    """
    if not isinstance(manifest, dict):
        return frozenset()
    caps = manifest.get("capabilities")
    if isinstance(caps, (list, tuple)):
        return frozenset(c for c in caps if c in CAPABILITIES)
    return frozenset({"connector"}) if manifest.get("kind") == "connector" else frozenset({"ui"})


def is_connector(manifest):
    """True when the app reads or controls appliances for the hub (with or without pages)."""
    return "connector" in capabilities(manifest)


def headless_connector(manifest):
    """A connector with no pages of its own: hidden from guests and from the app list's tiles."""
    caps = capabilities(manifest)
    return "connector" in caps and "ui" not in caps


def _kind(manifest):
    return "connector" if headless_connector(manifest) else "app"


def _appliance_types(manifest):
    if not is_connector(manifest):
        return ()
    return tuple(t for t in manifest.get("appliance_types") or () if isinstance(t, str))


#: At most this many keys in a manifest's ``account_settings`` (bdh-sdk caps it the same way).
MAX_ACCOUNT_SETTINGS = 8


def _account_settings(manifest):
    """The setting keys an account-enabled app's ``cred_rev`` covers; ``()`` if the list is missing or
    malformed or names a key that isn't one of its settings (then the account hooks are dropped: the hub
    can't fence a sign-in without it)."""
    keys = manifest.get("account_settings")
    if not isinstance(keys, list) or not 0 < len(keys) <= MAX_ACCOUNT_SETTINGS:
        return ()
    declared = {s.get("key") for s in manifest.get("settings") or () if isinstance(s, dict)}
    if not all(isinstance(k, str) and re.fullmatch(r"[a-z0-9_]{1,64}", k) and k in declared for k in keys) \
            or len(set(keys)) != len(keys):
        return ()
    return tuple(keys)


def spec_from_manifest(install, manifest):
    app_id = install.app_id
    hooks = set(manifest.get("hooks") or ())
    markers = {h: f"{PREFIX}{app_id}:{h}" if h in hooks else None for h in REMOTE_HOOKS}
    # Like PluginSpec, an app that opts out of the assistant has no tools.
    assistant = manifest.get("assistant", True) is not False
    if not assistant:
        markers.update(tools=None, run_tool=None)
    # Like PluginSpec, the occupancy hooks come as a pair.
    occupancy_label = ""
    if markers["occupancy"] and markers["occupancy_status"]:
        from .names import app_name

        occupancy_label = str(manifest.get("occupancy_label") or app_name(app_id, manifest=manifest))[:40]
    else:
        markers.update(occupancy=None, occupancy_status=None)
    # Like PluginSpec: account_accept needs account, and account needs the keys its cred_rev covers.
    account_settings = _account_settings(manifest) if markers["account"] else ()
    if not account_settings:
        markers.update(account=None, account_accept=None)
    provides = {cap: f"{PREFIX}{app_id}:provide:{cap}"
                for cap in manifest.get("provides") or () if isinstance(cap, str)}
    stat_keys = tuple((str(k), str(v)) for k, v in manifest.get("stat_keys") or ())
    return RemoteSpec(
        id=app_id, port=install.port, version=install.version or str(manifest.get("version") or ""),
        revision=f"{install.pk}:{install.version}:{manifest.get('version') or ''}{_digest12(install)}",
        tiles=_tiles(app_id, manifest), settings=_settings(app_id, manifest),
        settings_pages=_pages(app_id, manifest), provides=provides, stat_keys=stat_keys,
        saver_sources=_saver_sources(app_id, manifest),
        permissions=tuple(manifest.get("permissions") or ()), assistant=assistant,
        occupancy_label=occupancy_label, kind=_kind(manifest), account_settings=account_settings,
        appliance_types=_appliance_types(manifest), **markers)


def _digest12(install):
    """``:<12 hex>`` of the image the manifest was verified for ("" without
    one), so cached hook results never outlive the build they came from."""
    image = getattr(install, "manifest_image", None) or ""
    digest = image.rpartition("sha256:")[2] if "sha256:" in image else image.rpartition("@")[2]
    return f":{digest[:12]}" if digest else ""


# Emptied on a held spec: everything the hub would call or cache for the app.
_HELD = {**{h: None for h in REMOTE_HOOKS}, "provides": {}, "saver_sources": ()}


def _gate(specs, installs):
    """``specs`` with each held container app (:func:`dispatchable`) reduced
    to its tiles, pages and settings, checked per call: no hook, provider or
    action of it is listed, so nothing is called, read from a cache or woken."""
    out = []
    for spec in specs:
        install = installs.get(spec.id)
        if install is not None and not dispatchable(install):
            _tell_held(spec, install)
            spec = replace(spec, **_HELD)
        elif install is not None:
            _held_told.pop(spec.id, None)
        out.append(spec)
    return tuple(out)


# App id -> the verified image it was last held from, once that hold is logged.
_held_told = {}


def _tell_held(spec, install):
    """Log once per hold (an app and the image its manifest was verified for) that it takes the app's
    quick actions or tile status off the home screen; quiet after that until the app is served again."""
    if not (spec.shortcuts or spec.status):
        return
    image = install.manifest_image or ""
    if _held_told.get(spec.id) == image:
        return
    _held_told[spec.id] = image
    log.info("%s: held until the build it runs is verified; its quick actions and tile status are off "
             "the home screen until then", spec.id)


_lock = threading.Lock()
_specs = None
# Bumped whenever the cached specs are thrown away: a load that started before
# serves what it read but doesn't cache it.
_specs_gen = 0
_installs = {}
_signature = None
_gens = itertools.count(1)


@dataclass
class _Retry:
    """Per app, while its manifest isn't current: when to try again, and
    whether the last try found it stopped (told once at INFO, then retried
    quietly every STOPPED_RETRY until it runs, #525). ``gen`` is the newest
    claim or sighting: only the newest claim's outcome counts, so an older
    try still in flight never overrides it. Changed only under ``_lock``."""
    next_at: float = 0.0
    stopped: bool = False
    gen: int = 0


_retries = {}


def forget_retries():
    """Tests: start every app's retry afresh."""
    with _lock:
        _retries.clear()
    _held_told.clear()


def app_running(app_id):
    """The hub just saw ``app_id`` up: if its manifest waited for that, fetch
    it on the next load instead of after :data:`STOPPED_RETRY`."""
    global _specs, _specs_gen
    with _lock:
        state = _retries.get(app_id)
        if state is None:
            return
        state.gen = next(_gens)  # a "stopped" answer still in flight is out of date
        if state.stopped:
            state.stopped = False
            state.next_at = 0.0
            _specs = None  # reload now, not when the cached specs expire
            _specs_gen += 1


def _reserve(app_id, now):
    """Claim ``app_id``'s next manifest try if it's due: its gen, or None."""
    with _lock:
        state = _retries.setdefault(app_id, _Retry())
        if now < state.next_at:
            return None
        state.next_at = now + (STOPPED_RETRY if state.stopped else STALE_RETRY)
        state.gen = next(_gens)  # its own: any older try still in flight is out of date
        return state.gen


def _settle(app_id, gen, stopped, now):
    """Record the outcome of the try claimed at ``now`` unless a newer claim
    or sighting superseded it; True when this is the try that first found
    the app stopped (log it)."""
    with _lock:
        state = _retries.get(app_id)
        if state is None or state.gen != gen:
            return False
        if not stopped:
            state.stopped = False
            state.next_at = now + STALE_RETRY  # back to the normal retry
            return False
        if state.stopped:
            return False
        state.stopped = True
        state.next_at = max(state.next_at, now + STOPPED_RETRY)
        return True


def installs_changed(instance=None, signal=None, **_kwargs):
    from django.db.models.signals import post_delete

    from . import events_bridge

    from hub import guest_access

    global _specs, _specs_gen
    with _lock:
        _specs = None
        _specs_gen += 1
        _installs.clear()
        if instance is not None:
            _retries.pop(instance.app_id, None)  # that app changed: try (and tell) afresh
        else:
            # Not known which: retry running apps at once, but a stopped app
            # keeps its backoff (nothing says it changed).
            for app_id in [a for a, s in _retries.items() if not s.stopped]:
                del _retries[app_id]
    guest_access.invalidate()
    if instance is not None and signal is post_delete:
        events_bridge.forget(instance.app_id)
    elif instance is not None and not instance.enabled:
        # Keep the stored set: re-enabling the app restores it.
        events_bridge.drop(instance.app_id)


def _install(app_id):
    with _lock:
        install = _installs.get(app_id)
    if install is None:
        from .models import AppInstall

        install = AppInstall.objects.get(app_id=app_id, enabled=True)
    return install


def _load(local_ids):
    from .models import AppInstall

    specs, installs, missing = [], {}, False
    for install in AppInstall.objects.filter(enabled=True):
        if install.app_id in local_ids:
            log.warning("container app %s clashes with an in-process app; ignored", install.app_id)
            continue
        installs[install.app_id] = install
        if not install.manifest_current and install.upstream:
            now = time.monotonic()
            gen = _reserve(install.app_id, now)
            if gen is not None:
                try:
                    fetch_manifest(install, timeout=HOT_MANIFEST_TIMEOUT, wake=False)
                except Stale as exc:
                    # Another fetch won: build from what it wrote, not this copy.
                    log.info("%s", exc)
                    install.refresh_from_db()
                    _settle(install.app_id, gen, False, now)
                except Stopped as exc:
                    # Not woken for it: say so once, then retry quietly until it runs.
                    if _settle(install.app_id, gen, True, now):
                        log.info("%s: stopped; its manifest is fetched once it runs again", install.app_id)
                    else:
                        log.debug("%s", exc)
                except RemoteError as exc:
                    _settle(install.app_id, gen, False, now)
                    log.warning("%s", exc)
                else:
                    _settle(install.app_id, gen, False, now)
        manifest = install.manifest
        if not install.manifest_current:
            missing = True
        else:
            with _lock:
                _retries.pop(install.app_id, None)  # a later stale spell starts afresh
        if manifest is None:
            continue
        try:
            specs.append(spec_from_manifest(install, manifest))
        except Exception:
            log.exception("%s: bad manifest", install.app_id)
    return tuple(specs), installs, missing


def _installs_signature():
    """Changes whenever an install is added, saved or removed (by any process)."""
    from django.db.models import Count, Max

    from .models import AppInstall

    row = AppInstall.objects.aggregate(n=Count("id"), last=Max("updated"))
    return row["n"], row["last"]


def remote_specs(local_ids=()):
    """Specs for every enabled container app with a manifest (cached)."""
    global _specs, _signature
    with _lock:
        cached = _specs
        gen = _specs_gen
    # Re-read every minute too: `broker_refresh` runs in another process.
    # Sooner while an app waits for its manifest, so it shows up within seconds.
    if cached is not None and time.monotonic() - cached[3] < (STALE_RETRY if cached[2] else MANIFEST_RETRY):
        return _gate(cached[0], cached[1])
    try:
        signature = _installs_signature()
        specs, installs, missing = _load(set(local_ids))
    except Exception as exc:
        # Before migrations or from async code: keep whatever we had.
        log.debug("remote specs unavailable: %s", exc)
        return _gate(cached[0], cached[1]) if cached else ()
    with _lock:
        # Thrown away while this load ran: serve it, but don't cache it.
        if _specs_gen == gen:
            _specs = (specs, installs, missing, time.monotonic())
            _signature = signature
            _installs.clear()
            _installs.update(installs)
    return _gate(specs, installs)  # may ask the supervisor: never under the lock


def reload_if_changed():
    """Forget the cached specs if an install changed since they were read, e.g.
    an update or uninstall run by a management command in another process.
    One query; for callers that must not act on a stale app list (the assistant)."""
    with _lock:
        loaded = _signature if _specs is not None else None
    if loaded is None:
        return False
    try:
        changed = _installs_signature() != loaded
    except Exception as exc:
        log.debug("install check unavailable: %s", exc)
        return False
    if changed:
        installs_changed()
    return changed


def spec_for(app_id):
    from hub.modes import plugins

    return next((s for s in plugins() if s.id == app_id and getattr(s, "remote", False)), None)


def install_for_port(port):
    """The enabled install on public ``port`` (sync; DB)."""
    from .models import AppInstall

    return AppInstall.objects.filter(port=port, enabled=True).first()
