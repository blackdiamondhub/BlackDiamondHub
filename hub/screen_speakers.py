"""Wall screens as announcement speakers (#597): which page may play, and playing on it.

**Which page.** A kiosk's native check-in (``wallscreens.views.device_check_in``) returns a
speaker ticket for the session it just bound (:func:`ticket`). The kiosk app hands it to the
top-level page over its main-frame-only message port, and ``alerts.js`` sends it on its socket
(``{"type": "speaker", "ticket", "audio": 1}``) after every (re)connect. The socket becomes
the screen's speaker (:func:`mark`) only if the ticket is the hub's, names this socket's own
session, that session is still bound to the screen, and the socket's ``Origin`` is the hub's
web origin. The newest such socket per screen wins. A page, an iframe or another browser
can't claim a screen by saying so: the ticket is the proof, and only the kiosk app gets one.

**Playing.** The speakers' loop (``hub_settings.speakers.deliver``) hands each screen job to
the web loop the sockets live on (:func:`start`). :func:`screen_speak` re-reads the binding,
the screen's switch and its Pop-up sound volume, asks the shared quiet hours (the same
``quiet()`` every speaker takes, when the caller respects them), registers the request in
:data:`_pending` and only then sends ``speak``; the page answers ``spoke`` once
the speech itself has started (or ``busy``/``quiet``/``error``). No answer within the ack
wait is ``timeout``: the hub sends ``speak_cancel`` and the page never starts it late.

The registry is in memory in the web process, like ``hub.screens``: MCP and management
commands see every screen offline. Nothing here logs a clip path or a ticket.
"""
import asyncio
import hashlib
import hmac
import logging
import re
import threading
import time
import uuid

from django.core import signing

log = logging.getLogger(__name__)

SALT = "bdh.screen.speaker"
TICKET_MAX_AGE = 7 * 24 * 3600
MAX_TICKET = 512
MIN_KIOSK = (1, 24)
ACK_BASE = 4.0          # seconds for the page to load and start the speech, on top of the chime
MAX_PENDING = 64
CANCEL_TIMEOUT = 2.0
DEFAULT_VOLUME = 70

# Reasons (reported next to the status; Settings → Speech words each one).
OFFLINE = "offline"
OLD_KIOSK = "old_kiosk"
OLD_KIOSK_UNKNOWN = "old_kiosk_unknown"
QUIET = "quiet"
VOLUME_0 = "volume_0"
SWITCHED_OFF = "switched_off"
BUSY = "busy"
TIMEOUT = "timeout"
ERROR = "error"
GONE = "gone"
BUSY_HUB = "busy_hub"
APP_SPEAKS_ALERTS = "app_speaks_alerts"
UNKNOWN_KIND = "unknown_kind"

# What a page may answer.
STARTED = "started"
PAGE_RESULTS = frozenset({STARTED, BUSY, QUIET, ERROR})

_lock = threading.Lock()
_by_device = {}     # public_id -> (channel, session_key)
_by_channel = {}    # channel -> public_id
_pending = {}       # request id -> Pending (web loop only)


# --- tickets ----------------------------------------------------------------------------

def _session_hash(session_key):
    return hashlib.sha256(str(session_key).encode()).hexdigest()[:32]


def ticket(public_id, session_key):
    """The speaker ticket for wall screen ``public_id`` on session ``session_key`` ("" without one)."""
    if not public_id or not session_key:
        return ""
    return signing.dumps({"d": public_id, "s": _session_hash(session_key)}, salt=SALT)


def ticket_device(value, session_key, max_age=TICKET_MAX_AGE):
    """The screen ``value`` names if it is the hub's ticket for ``session_key``, else None."""
    if not isinstance(value, str) or not value or len(value) > MAX_TICKET or not session_key:
        return None
    try:
        data = signing.loads(value, salt=SALT, max_age=max_age)
    except signing.BadSignature:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("d"), str) or not isinstance(data.get("s"), str):
        return None
    if not hmac.compare_digest(data["s"], _session_hash(session_key)):
        return None
    return data["d"]


def bound(session_key, public_id):
    """Whether ``session_key`` is tied to wall screen ``public_id`` right now (re-read; database)."""
    from wallscreens.core import device_of_session

    return bool(session_key) and device_of_session(session_key) == public_id


# --- the registry -----------------------------------------------------------------------

def mark(channel, public_id, session_key):
    """``channel`` is now ``public_id``'s speaker (the newest wins)."""
    with _lock:
        _unmark(channel)
        old = _by_device.get(public_id)
        if old is not None:
            _by_channel.pop(old[0], None)
        _by_device[public_id] = (channel, session_key)
        _by_channel[channel] = public_id


def unmark(channel):
    with _lock:
        _unmark(channel)


def _unmark(channel):
    device = _by_channel.pop(channel, None)
    if device is not None and _by_device.get(device, (None,))[0] == channel:
        del _by_device[device]


def speaker_of(public_id):
    """``(channel, session_key)`` of ``public_id``'s speaker socket, or None."""
    with _lock:
        return _by_device.get(public_id)


def online(public_id):
    return speaker_of(public_id) is not None


def reset():
    """Forget every speaker socket and request (tests)."""
    with _lock:
        _by_device.clear()
        _by_channel.clear()
    _pending.clear()


def parse_version(text):
    """``"1.24"`` -> ``(1, 24)``; None when it isn't a version."""
    m = re.match(r"^\s*(\d+)\.(\d+)", str(text or ""))
    return (int(m.group(1)), int(m.group(2))) if m else None


def offline_reason(public_id, app_version):
    """Why a screen without a speaker socket can't play: a page of it is connected but its kiosk app is too
    old to hand over a ticket (``old_kiosk``, or ``old_kiosk_unknown`` without a version), else ``offline``."""
    from . import screens

    if screens.for_device(public_id) is None:
        return OFFLINE
    version = parse_version(app_version)
    if version is None:
        return OLD_KIOSK_UNKNOWN
    return OLD_KIOSK if version < MIN_KIOSK else OFFLINE


# --- volume (read fresh every time) -----------------------------------------------------
# Quiet hours aren't a screen's own: the caller's quiet() (hub.quiet_hours, the one every speaker takes) is
# asked in screen_speak() right before sending. Dark overnight only darkens the display.

def volume():
    """The screens' Pop-up sound volume (0-100), which is also their announcement volume."""
    from display.options import value

    try:
        return max(0, min(100, int(value("chime_volume"))))
    except (TypeError, ValueError):
        return DEFAULT_VOLUME


def ack_wait(speech_offset):
    """How long the hub waits for ``started``: :data:`ACK_BASE` plus the time before the speech."""
    return ACK_BASE + max(0.0, float(speech_offset or 0))


def _enabled(public_id):
    from hub_settings.models import ScreenSpeakerSetting

    row = ScreenSpeakerSetting.objects.filter(public_id=public_id).first()
    return row is None or row.enabled


def _send_state(public_id, session_key, cap=None):
    """Everything :func:`screen_speak` re-reads right before sending (database; off the web loop). ``cap`` is
    the volume a ``speakers.play`` call passed: the screen plays at the lower of it and its own volume."""
    from django.db import close_old_connections

    close_old_connections()
    try:
        if not bound(session_key, public_id):
            return {"go": False, "status": "offline", "reason": OFFLINE}
        if not _enabled(public_id):
            return {"go": False, "status": "unsupported", "reason": SWITCHED_OFF}
        vol = volume()
        if cap is not None:
            vol = min(vol, max(0, min(100, int(cap))))
        if vol <= 0:
            return {"go": False, "status": "unsupported", "reason": VOLUME_0}
        return {"go": True, "volume": vol}
    finally:
        close_old_connections()


def _still_bound(session_key, public_id):
    from django.db import close_old_connections

    close_old_connections()
    try:
        return bound(session_key, public_id)
    finally:
        close_old_connections()


# --- playing (on the web loop) ----------------------------------------------------------

class Pending:
    __slots__ = ("channel", "device", "session_key", "future")

    def __init__(self, channel, device, session_key, future):
        self.channel, self.device, self.session_key, self.future = channel, device, session_key, future


def web_loop():
    """The loop the alert sockets run on, or None before any page connected."""
    from . import alerts

    loop = alerts._loop
    return None if loop is None or loop.is_closed() else loop


async def screen_speak(public_id, parts, wait, request_id=None, quiet=None, volume=None):
    """Play ``parts`` (``[{"clip": signed path, "speech_from": s or None}]``) on ``public_id``'s speaker
    socket; ``(status, reason)`` with status one of played, failed, offline, quiet, unsupported. ``volume``
    (a ``speakers.play`` call's, or None) caps the screen's own Pop-up sound volume. ``quiet()``
    is the shared quiet-hours check every speaker takes (None: the caller doesn't respect quiet hours),
    asked right before ``speak`` is sent; a :class:`hub.quiet_hours.Checker`'s ``state()`` gives that answer and the
    page's start deadline from one clock sample."""
    from channels.db import database_sync_to_async
    from channels.layers import get_channel_layer

    found = speaker_of(public_id)
    layer = get_channel_layer()
    if found is None or layer is None:
        return "offline", OFFLINE
    channel, session_key = found
    # thread_sensitive=False: the shared sync thread may be the one waiting for this announcement.
    state = await database_sync_to_async(_send_state, thread_sensitive=False)(public_id, session_key, volume)
    if not state["go"]:
        return state["status"], state["reason"]
    if speaker_of(public_id) != found:  # replaced or gone while we read
        return "offline", OFFLINE
    if len(_pending) >= MAX_PENDING:
        return "failed", BUSY_HUB
    quiet_in = None
    if quiet is not None:
        # The last check before anything is sent, as for every other speaker. A Checker answers "quiet now?"
        # and "how long until quiet?" from one clock sample; two reads could straddle the start.
        sample = getattr(quiet, "state", None)
        is_quiet, quiet_in = sample() if sample is not None else (quiet(), None)
        if is_quiet:
            return "quiet", QUIET
    request_id = request_id or uuid.uuid4().hex
    future = asyncio.get_running_loop().create_future()
    _pending[request_id] = Pending(channel, public_id, session_key, future)  # before the send: a fast reply finds it
    speak = {"id": request_id, "volume": state["volume"], "start_within": max(0, int((wait - 1.0) * 1000)),
             "parts": [{"clip": p["clip"], "speech_from": p.get("speech_from")} for p in parts]}
    if quiet_in is not None and quiet_in < wait:
        speak["quiet_in_ms"] = max(0, round(quiet_in * 1000))
    sent = time.monotonic()
    try:
        await layer.send(channel, {"type": "hub.speak", "speak": speak})
        result = await asyncio.wait_for(future, wait)
    except TimeoutError:
        await _cancel(layer, channel, request_id)
        log.info("screen speaker %s: request %s not confirmed in %.1fs", public_id[:8], request_id[:8], wait)
        return "failed", TIMEOUT
    except asyncio.CancelledError:
        asyncio.get_running_loop().create_task(_cancel(layer, channel, request_id))
        raise
    finally:
        _pending.pop(request_id, None)
    log.info("screen speaker %s: request %s %s after %.2fs", public_id[:8], request_id[:8], result,
             time.monotonic() - sent)
    return {STARTED: ("played", ""), QUIET: ("quiet", QUIET), BUSY: ("failed", BUSY),
            GONE: ("failed", GONE)}.get(result, ("failed", ERROR))


async def _cancel(layer, channel, request_id):
    try:
        await asyncio.wait_for(layer.send(channel, {"type": "hub.speak_cancel", "id": request_id}), CANCEL_TIMEOUT)
    except Exception:  # noqa: BLE001 - the socket may be gone already
        log.debug("screen speaker: couldn't cancel %s", request_id[:8], exc_info=True)


async def reply(channel, request_id, result):
    """A page's ``spoke``: resolves the request only if this socket is the one it went to and that socket is
    still bound to the screen. Anything else (another socket, a request no longer waited for) is ignored."""
    from channels.db import database_sync_to_async

    entry = _pending.get(request_id) if isinstance(request_id, str) else None
    if entry is None or entry.channel != channel:
        log.debug("screen speaker: ignored a reply for %s", str(request_id)[:8])
        return False
    if not isinstance(result, str) or result not in PAGE_RESULTS:  # JSON may carry a list or an object
        result = ERROR
    if result == STARTED and not await database_sync_to_async(_still_bound, thread_sensitive=False)(
            entry.session_key, entry.device):
        result = GONE
    if not entry.future.done():
        entry.future.set_result(result)
    return True


def channel_gone(channel):
    """``channel`` closed: it is no screen's speaker, and what it was asked to play is ``gone``."""
    unmark(channel)
    for entry in list(_pending.values()):
        if entry.channel == channel and not entry.future.done():
            entry.future.set_result(GONE)


async def claim(channel, session_key, value, origin, host):
    """A socket's ``speaker`` message: mark it as its screen's speaker if the ticket and origin hold.
    Returns the screen's public id, or None (and the socket is no screen's speaker)."""
    from channels.db import database_sync_to_async

    from broker.remote import hub_origin

    device = ticket_device(value, session_key)
    ok = device is not None and origin == hub_origin(host) and await database_sync_to_async(
        _still_bound, thread_sensitive=False)(session_key, device)
    if not ok:
        unmark(channel)
        return None
    mark(channel, device, session_key)
    return device


def start(public_id, parts, wait, quiet=None, volume=None):
    """From the speakers' loop: run :func:`screen_speak` on the web loop; a ``concurrent.futures.Future``,
    or None when no page has ever connected (the screen is offline)."""
    loop = web_loop()
    if loop is None:
        return None
    return asyncio.run_coroutine_threadsafe(screen_speak(public_id, parts, wait, quiet=quiet, volume=volume), loop)
