"""Who a visitor of an app's port is, as the hub tells the app."""
import threading
import time
from types import SimpleNamespace

from django.contrib.auth.models import AnonymousUser

from .remote import hub_origin

CACHE_TTL = 5.0
_cache = {}
_lock = threading.Lock()


VID_INFO = "bdh-visitor-v1:"
VID_LEN = 22


def vid(session_key):
    """The visitor id of the hub session ``session_key`` (plan §2.1, H1): not secret, and the session key
    can't be got back from it. It changes when Django rotates the key (sign-in, sign-out). "" with no
    session."""
    import base64
    import hashlib
    import hmac

    from django.conf import settings

    if not session_key:
        return ""
    mac = hmac.new(settings.SECRET_KEY.encode(), (VID_INFO + session_key).encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode().rstrip("=")[:VID_LEN]


def identity(user, mode, stay, host, session_key=""):
    """The ``X-BDH-Identity`` dict for ``user`` seen through ``host`` (with the session's ``vid``)."""
    ident = {"mode": mode, "stay": stay or "", "o": hub_origin(host)}
    if session_key:
        ident["vid"] = vid(session_key)
    if user is not None and user.is_authenticated:
        # uid (bdh-sdk 0.68+, HubUser.uid): the stable id the account hooks audit by.
        ident.update(u=user.get_username(), n=user.first_name or "", staff=bool(user.is_staff), uid=user.pk)
    return ident


def for_request(request):
    """Identity for a Django request on the hub (``request.user`` set)."""
    from hub.context_processors import stay_key
    from hub.modes import resolve_mode

    session = getattr(request, "session", None)
    return identity(request.user, resolve_mode(request), stay_key(request)["hub_stay_key"](),
                    request.get_host(), getattr(session, "session_key", "") or "")


def user_for_session(session_key):
    """The hub user signed in with ``session_key`` (the hub's session cookie),
    held to its wall screen's lease (``wallscreens``)."""
    from wallscreens.core import user_for_session as held

    return held(session_key)


def principal(session_key, host, *, native=False):
    """Who a visitor of an app's port is, resolved now (no cache): a
    :class:`hub.guest_access.Principal` whose ``ident`` is the identity the
    app is sent. The proxy admits with it and signs with it, so the two can't
    disagree (#469). ``native`` clients are anonymous guests."""
    from hub.context_processors import stay_key
    from hub.guest_access import principal_for
    from hub.modes import resolve_mode

    user = AnonymousUser() if native else user_for_session(session_key)
    req = SimpleNamespace(user=user)
    ident = identity(user, resolve_mode(req), stay_key(req)["hub_stay_key"](), host,
                     "" if native else session_key)
    return principal_for(user, "" if native else session_key, native=native, ident=ident)


def for_session(session_key, host):
    """Identity for a visitor with the hub session cookie ``session_key`` (sync;
    cached a few seconds, since every asset an app page loads asks)."""
    from hub.context_processors import stay_key
    from hub.modes import resolve_mode

    key = (session_key or "", host or "")
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL:
            return dict(hit[1])
    user = user_for_session(session_key)
    req = SimpleNamespace(user=user)
    ident = identity(user, resolve_mode(req), stay_key(req)["hub_stay_key"](), host, session_key)
    with _lock:
        if len(_cache) > 512:
            _cache.clear()
        _cache[key] = (now, ident)
    return dict(ident)


def clear():
    with _lock:
        _cache.clear()
