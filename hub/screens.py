"""Screens: the hub pages connected on ``ws/hub/alerts/``, each with a signed id.

A page says ``hello`` when its socket opens and gets back a screen id, signed
by the hub with the page's address in it. The page keeps it for the tab
(``sessionStorage``) and hands it back on the next hello, so a screen keeps
its id across page loads; a second tab or another browser (even on the same
address) gets its own. The kiosk app passes the id on to the voice app, which
binds its assistant sessions to it (``hub.tools``), so only that one socket
ever receives what the assistant shows.

An id is only good while a live connection holds it and only from the
address it was issued to: :func:`verify` checks both. The registry is in
memory, like the channel layer: one daphne process serves every page.

Nothing here trusts a client's claim about its address: the address is the
socket's own peer (daphne runs without ``--proxy-headers``).
"""
import secrets
import threading
import time
from dataclasses import dataclass

from django.core import signing

SALT = "bdh.screen"
# An id a page hands back after this long is replaced (a tab left for a month).
MAX_AGE = 30 * 24 * 3600
MAX_ID = 200
# A screen the assistant may show things on without a signed id (kiosks too
# old to pass one): at least this big on its short side, or a kiosk.
MIN_DISPLAY = 600


@dataclass
class Screen:
    key: str
    channel: str
    ip: str
    session_key: str | None
    kiosk: bool
    width: int
    height: int
    # The enrolled wall screen whose kiosk app tied this page's session to it (wallscreens).
    device: str | None = None
    since: float = 0.0

    @property
    def display_sized(self):
        return self.kiosk or min(self.width, self.height) >= MIN_DISPLAY


_lock = threading.Lock()
_by_key = {}
_by_channel = {}
# Connections that haven't said hello yet: counted for the old-kiosk rule.
_anonymous = {}


def connected(channel, ip):
    """A socket opened; it has no id until it says hello."""
    with _lock:
        _anonymous[channel] = ip


def hello(channel, ip, session_key, previous=None, kiosk=False, width=0, height=0, device=None):
    """Register ``channel``'s page and return its signed screen id.

    ``previous`` (the id the tab had) is kept when it is ours, was issued to
    this address and no other live connection holds it; otherwise a new key.
    """
    key = _key_of(previous, ip)
    with _lock:
        _drop(channel)
        if key is None or key in _by_key:
            key = secrets.token_urlsafe(12)
        screen = Screen(key, channel, ip, session_key or None, bool(kiosk), _int(width), _int(height),
                        device or None, time.monotonic())
        _by_key[key] = _by_channel[channel] = screen
    return signing.dumps({"k": key, "ip": ip}, salt=SALT)


def gone(channel):
    with _lock:
        _drop(channel)


def _drop(channel):
    _anonymous.pop(channel, None)
    screen = _by_channel.pop(channel, None)
    if screen is not None and _by_key.get(screen.key) is screen:
        del _by_key[screen.key]


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 100000 else 0


def _key_of(screen_id, ip=None):
    if not isinstance(screen_id, str) or not screen_id or len(screen_id) > MAX_ID:
        return None
    try:
        data = signing.loads(screen_id, salt=SALT, max_age=MAX_AGE)
    except signing.BadSignature:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("k"), str) or not isinstance(data.get("ip"), str):
        return None
    if ip is not None and data["ip"] != ip:
        return None
    return data["k"]


def verify(screen_id):
    """The live :class:`Screen` ``screen_id`` names, or None.

    It must be signed by the hub, and held right now by a connection from
    the address it was issued to.
    """
    try:
        data = signing.loads(screen_id, salt=SALT, max_age=MAX_AGE) \
            if isinstance(screen_id, str) and 0 < len(screen_id) <= MAX_ID else None
    except signing.BadSignature:
        data = None
    if not isinstance(data, dict):
        return None
    return holder(data.get("k"), data.get("ip"))


def holder(key, ip=None):
    """The live screen holding ``key`` (from ``ip``, if given), or None."""
    with _lock:
        screen = _by_key.get(key) if isinstance(key, str) else None
    if screen is None or (ip is not None and screen.ip != ip):
        return None
    return screen


def only_display_at(ip):
    """The one screen at ``ip``, if exactly one page is connected from there
    and it is display-sized; otherwise None (the rule for old kiosks)."""
    with _lock:
        named = [s for s in _by_channel.values() if s.ip == ip]
        unnamed = [c for c, a in _anonymous.items() if a == ip]
    if len(named) != 1 or unnamed or not named[0].display_sized:
        return None
    return named[0]


def signed_in_staff(screen):
    """Whether an active admin is signed in on ``screen`` right now.

    The session is re-read, so a screen that signed out (or whose session
    expired) since its page connected counts as signed out.
    """
    return staff_user(screen) is not None


def staff_user(screen):
    """The active admin signed in on ``screen`` right now, or None (a wall
    screen's sign-in only while its lease holds, ``wallscreens``)."""
    from wallscreens.core import user_for_session

    if screen is None or not screen.session_key:
        return None
    user = user_for_session(screen.session_key)
    return user if user.is_authenticated and user.is_active and user.is_staff else None


def for_device(device):
    """The newest live page of enrolled wall screen ``device``, or None."""
    found = all_for_device(device)
    return found[-1] if found else None


def all_for_device(device):
    if not device:
        return []
    with _lock:
        found = [s for s in _by_channel.values() if s.device == device]
    return sorted(found, key=lambda s: s.since)


def channel_screen(channel):
    """The live page on ``channel``, or None."""
    with _lock:
        return _by_channel.get(channel) if channel else None


def bind_device(session_key, device):
    """The kiosk app tied ``session_key`` to ``device``: its open pages are that screen's."""
    if not session_key or not device:
        return
    with _lock:
        for screen in _by_channel.values():
            if screen.session_key == session_key:
                screen.device = device


def reset():
    """Forget every screen (tests)."""
    with _lock:
        _by_key.clear()
        _by_channel.clear()
        _anonymous.clear()
