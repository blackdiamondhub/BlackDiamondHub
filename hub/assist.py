"""The assistant's pages on the screen it is talking at: ``show`` and ``open``.

A voice session (``hub.tools``) may be bound to a screen: a screen id the hub
issued (``hub.screens``) that the kiosk handed to the voice app, verified and
held by a live connection from the same address as the kiosk's voice socket.
Kiosks too old to pass one are bound by address, but only while exactly one
display-sized page is connected from it (re-checked for every page).

An app's tool returns ``ToolResult(answer, show=/open=path)``; :func:`page`
turns the path into a URL inside that app (``broker.paths``), makes a
single-use ticket good for :data:`TICKET_SECONDS` and pushes it to the bound
connection only. The page redeems it at ``/hub/api/assist/<ticket>/``
(:func:`redeem`), which checks it again and redirects; the app's page then
loads with the screen's own cookie, so its normal access checks apply.

One page per tool call, rate-limited per screen; none once the conversation
has ended (``tools.close``). Each one, shown or refused (and why), is
published as ``assistant/<sid>/show`` or ``assistant/<sid>/open``.
"""
import logging
import secrets
import threading
import time
from collections import deque

from bdh_sdk import events as bus

from . import screens

log = logging.getLogger(__name__)

TICKET_SECONDS = 30
TICKET_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")
MAX_TICKETS = 64
# Per screen: never two pages within MIN_GAP seconds, at most PER_MINUTE a minute.
MIN_GAP = 2.0
PER_MINUTE = 6
SHOW_TTL = 120
# Sessions remembered (closed or not) for at most this long: SESSION_SECONDS.
FORGET_AFTER = 15 * 60

_lock = threading.Lock()
_tickets = {}
_closed = {}
_recent = {}


# --- binding -------------------------------------------------------------------

def bind(screen_id, display):
    """``(binding, reason)`` for a new session: binding is ``{"screen": key}``,
    ``{"ip": address}`` or None (the reason says why).

    ``display`` is the address of the kiosk's voice socket, as the voice app
    saw it; a screen id from another address is refused.
    """
    if screen_id:
        screen = screens.verify(screen_id)
        if screen is None:
            return None, "unknown_screen"
        if display and display != screen.ip:
            return None, "screen_elsewhere"
        return {"screen": screen.key, "ip": screen.ip}, "screen"
    if display:
        if screens.only_display_at(display) is None:
            return None, "ambiguous_display"
        return {"ip": display}, "display"
    return None, "no_screen"


def bound_screen(binding):
    """The live connection ``binding`` names right now, or None."""
    if not isinstance(binding, dict):
        return None
    if binding.get("screen"):
        return screens.holder(binding["screen"], binding.get("ip"))
    if binding.get("ip"):
        return screens.only_display_at(binding["ip"])
    return None


def staff_screen(binding):
    """Whether ``binding`` is a verified screen with an admin signed in on it."""
    if not isinstance(binding, dict) or not binding.get("screen"):
        return False
    return screens.signed_in_staff(bound_screen(binding))


# --- sessions ------------------------------------------------------------------

def close(sid, binding=None):
    """End session ``sid``: no more pages, its screen hears the conversation is over."""
    now = time.monotonic()
    with _lock:
        first = sid not in _closed
        _closed[sid] = now
        for t in [t for t, v in _tickets.items() if v["sid"] == sid]:
            del _tickets[t]
        for k, v in list(_closed.items()):
            if now - v > FORGET_AFTER:
                del _closed[k]
    screen = bound_screen(binding)
    if first and screen is not None:
        _send(screen, {"type": "hub.assist_end", "sid": sid})
    return first


def is_closed(sid):
    with _lock:
        return sid in _closed


# --- pages ---------------------------------------------------------------------

def page(session, app_id, action, path, title=""):
    """Put ``app_id``'s ``path`` on ``session``'s screen; ``(shown, reason)``."""
    from broker.paths import app_url

    url = app_url(app_id, path, "/_bare" if action == "show" else "")
    if action not in ("show", "open") or url is None:
        return _done(session, app_id, action, path, False, "bad_path")
    return push(session, action, url, app_id, title)


def push(session, action, url, app_id, title=""):
    """Send ``url`` (already checked) to ``session``'s screen; ``(shown, reason)``.

    Nothing about an app the session can't use (``hub.guest_access``) reaches
    the screen: no message, no wake.
    """
    from .guest_access import allowed
    from .tools import VOICE, session_mode

    reason = None
    screen = None
    if session.get("kind") != VOICE:
        reason = "not_voice"
    elif is_closed(session["sid"]):
        reason = "ended"
    elif not allowed(app_id, session_mode(session)):
        reason = "not_available"
    else:
        screen = bound_screen(session.get("bind"))
        if not session.get("bind"):
            reason = "no_screen"
        elif screen is None:
            reason = "screen_gone"
        elif not _allow(screen):
            reason = "rate_limited"
    if reason is None:
        ticket = _ticket(session["sid"], url, screen)
        message = {"type": "hub.assist", "action": action, "ticket": ticket, "sid": session["sid"],
                   "app": app_id, "title": str(title or "")[:80], "ttl": SHOW_TTL}
        if not _send(screen, message):
            reason = "no_socket"
        elif action == "show":
            _wake_connect(screen.ip)
    return _done(session, app_id, action, url, reason is None, reason)


def _done(session, app_id, action, target, ok, reason):
    data = {"sid": session.get("sid"), "app": app_id, "kind": session.get("kind"),
            "bind": _describe(session.get("bind")), "target": target if isinstance(target, str) else None,
            "accepted": ok, "reason": reason, "time": time.time()}
    try:
        bus.publish(f"assistant/{session.get('sid')}/{action if action in ('show', 'open') else 'show'}", data)
    except Exception:
        log.exception("couldn't publish assistant %s", action)
    if not ok:
        log.info("assistant %s for %s refused: %s", action, app_id, reason)
    return ok, reason


def _describe(binding):
    if not isinstance(binding, dict):
        return None
    return "screen" if binding.get("screen") else ("display" if binding.get("ip") else None)


def _allow(screen):
    now = time.monotonic()
    key = screen.key
    with _lock:
        recent = _recent.setdefault(key, deque())
        while recent and now - recent[0] > 60:
            recent.popleft()
        if (recent and now - recent[-1] < MIN_GAP) or len(recent) >= PER_MINUTE:
            return False
        recent.append(now)
        for k in [k for k, v in _recent.items() if not v or now - v[-1] > 60]:
            del _recent[k]
    return True


def _ticket(sid, url, screen):
    ticket = secrets.token_urlsafe(24)
    now = time.monotonic()
    with _lock:
        for t in [t for t, v in _tickets.items() if v["expires"] < now]:
            del _tickets[t]
        while len(_tickets) >= MAX_TICKETS:
            del _tickets[next(iter(_tickets))]
        _tickets[ticket] = {"sid": sid, "url": url, "ip": screen.ip, "session_key": screen.session_key,
                            "expires": now + TICKET_SECONDS}
    return ticket


def _send(screen, message):
    from .alerts import send_to

    try:
        return send_to(screen.channel, message)
    except Exception:
        log.exception("couldn't reach screen")
        return False


def _wake_connect(ip):
    """A show wakes a UniFi Connect screen that's off for the night."""
    from django.conf import settings

    if "display" not in settings.INSTALLED_APPS:
        return

    def run():
        from django.db import close_old_connections

        try:
            from display import connect

            connect.wake(ip)
        except Exception:
            log.exception("couldn't wake Connect screen %s", ip)
        finally:
            close_old_connections()

    threading.Thread(target=run, name="assist-wake", daemon=True).start()


def redeem(ticket, ip, session_key):
    """The URL ``ticket`` is for, once, from the screen it went to; else None
    (and why: ``unknown``, ``expired``, ``elsewhere`` or ``ended``)."""
    if not isinstance(ticket, str) or not 16 <= len(ticket) <= 64 or not set(ticket) <= TICKET_CHARS:
        return None, "unknown"
    with _lock:
        entry = _tickets.pop(ticket, None)
        closed = entry is not None and entry["sid"] in _closed
    if entry is None:
        return None, "unknown"
    if entry["expires"] < time.monotonic():
        return None, "expired"
    if entry["ip"] != ip or (entry["session_key"] or None) != (session_key or None):
        return None, "elsewhere"
    if closed:
        return None, "ended"
    return entry["url"], None


def reset():
    """Forget tickets, closed sessions and rate limits (tests)."""
    with _lock:
        _tickets.clear()
        _closed.clear()
        _recent.clear()
