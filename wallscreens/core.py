"""Remote sign-in for wall screens (BDH Display kiosks).

**Enrolment.** An admin signed in at a wall screen opens Settings -> Wall
screens there and chooses "Set up remote sign-in". The page gets a one-use
code (:func:`start_enrolment`, bound to its session) and hands it to the kiosk
app, which makes a secret, keeps it natively and posts both to the hub
(:func:`enrol`). The hub keeps the secret's SHA-256 only. From then on the
kiosk app checks in (:func:`check_in`) on every hub page load: the hub marks
the WebView's session with the screen (:data:`SESSION_DEVICE`) and records
its address. The socket that page opens (``hub.alerts``) is then known to
belong to that screen.

**Sign-in.** Settings (or the admin-stay rule) makes a one-use grant
(:func:`sign_in`): a random token stored hashed, good for 60 s, bound to the
screen, its live socket's channel, address and pre-sign-in session and the
lease generation, and sent only on that socket. The page hands it to the
kiosk app; the app posts it natively with the screen's credential, the
WebView's own session cookie and its CSRF token (:func:`redeem`). The hub
checks all of it under a row lock on the lease and signs that session in
with ``django.contrib.auth.login`` (a fresh session key). No answer in 15 s
and the hub withdraws the grant, so Settings can say "Not signed in".

**Lease.** :class:`~wallscreens.models.ScreenLease` says which session a
screen is signed in with and until when. A session that names a screen is
signed in only while the lease says so (:func:`lease_allows`): the
middleware, the app proxy (``broker.visitor``) and the sockets check it, so
a stay's sign-in ends at checkout even if the hub was down. Sign-out
(:func:`sign_out`) deletes the session, bumps the generation and tells the
screen to reload.

**Admin stays.** :func:`reconcile` (boot, a screen connecting, a 30 s tick)
reads the Stays app's current stay strictly (:func:`stay_now`). A guest stay
starting signs every screen out. During an admin stay, signed-in screens are
held to its checkout, and with the switch on every online screen not signed
out by hand during this stay is signed in as the chosen admin. A stale or
failed lookup never signs anyone in or out.
"""
import hashlib
import hmac
import logging
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta
from importlib import import_module

from django.conf import settings
from django.contrib.auth import get_user, get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .models import EnrollCode, ScreenGrant, ScreenLease, WallScreen

log = logging.getLogger(__name__)

SESSION_DEVICE = "_bdh_wall_screen"
AUTH_SCHEME = "BDH-Screen"
GRANT_TTL = 60          # a grant is never good for longer
ANSWER_S = 15           # then the hub withdraws it: "Not signed in"
ENROL_TTL = 60
STAYS_APP = "stays"
STAY_MAX_AGE = 180      # a Stays answer older than this is stale
# The Stays app's setting that picks where stays come from. Only its "app"
# source (stays entered on the Stays page) gives each stay a stable id; the
# Home Assistant sensor source has none, so admin stays can't be followed.
STAYS_SOURCE_KEY = "stay_source"
STAYS_SOURCE_WITH_IDS = "app"
SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
NAME_MAX = 40
BACKEND = "django.contrib.auth.backends.ModelBackend"

RULE_KEY = "wall_stay_rule"     # AppSetting("hub", ...): {"on": bool, "user": id}
LAST_KEY = "wall_rule_last"     # AppSetting("hub", ...): {"kind", "key", "ends"}

ADMIN, GUEST, NONE, UNKNOWN = "admin", "guest", "none", "unknown"
# An admin stay in progress whose source gives no stable id: never followed.
NOID = "noid"


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _now():
    return timezone.now()


def _store(session_key=None):
    return import_module(settings.SESSION_ENGINE).SessionStore(session_key=session_key)


def display_name(user):
    if user is None:
        return ""
    return user.first_name or user.get_username()


def _is_staff(user):
    return bool(user is not None and user.is_authenticated and user.is_active and user.is_staff)


# ---- Audit --------------------------------------------------------------------

def audit(op, allowed, text, *, op_id="", screen=None, actor=None, principal=None, reason="", outcome=""):
    """One audit row; never a token or session key."""
    from broker.models import AuditEntry

    parts = [text]
    if op_id:
        parts.append(f"op={op_id}")
    if screen is not None:
        parts.append(f"screen={screen.public_id}")
    parts.append("actor=" + ("admin stay" if actor is None and reason == ScreenLease.STAY else
                             (actor.get_username() if actor is not None else "hub")))
    if principal is not None:
        parts.append(f"as={principal.get_username()}")
    if reason:
        parts.append(f"reason={reason}")
    if outcome:
        parts.append(f"outcome={outcome}")
    try:
        AuditEntry.record("hub", op, allowed, " ".join(parts))
    except Exception:
        log.exception("wall screen audit failed")


# ---- The admin-stay switch ----------------------------------------------------

def _setting(key, default):
    from hub_settings.models import AppSetting

    row = AppSetting.objects.filter(app_id="hub", key=key).first()
    return row.value if row is not None and isinstance(row.value, dict) else default


def _save_setting(key, value, by=None):
    from hub_settings.models import AppSetting

    AppSetting.objects.update_or_create(app_id="hub", key=key, defaults={"value": value, "updated_by": by})


def rule():
    """``{"on": bool, "user": <User or None>}``; off unless an admin turned it on."""
    value = _setting(RULE_KEY, {})
    user = None
    if isinstance(value.get("user"), int):
        user = get_user_model().objects.filter(pk=value["user"]).first()
    return {"on": value.get("on") is True, "user": user}


def set_rule(on, user, by):
    """Save the switch. Turning it off or changing the account withdraws the
    admin-stay grants still waiting, under the lease locks a redemption takes,
    so none of them can sign a screen in after this returns."""
    before = rule()
    with transaction.atomic():
        list(ScreenLease.objects.select_for_update().order_by("pk").values_list("pk", flat=True))
        _save_setting(RULE_KEY, {"on": bool(on), "user": user.pk if user is not None else None}, by)
        before_user = before["user"].pk if before["user"] is not None else None
        if not on or (user.pk if user is not None else None) != before_user:
            ScreenGrant.objects.filter(state=ScreenGrant.PENDING, reason=ScreenLease.STAY).update(
                state=ScreenGrant.CANCELLED, detail="switch changed")
    audit("wall_rule", True, f"Admin stays switch {'on' if on else 'off'}", actor=by, principal=user)


def stay_ids_ok():
    """Whether the Stays app gives stays stable ids (its "app" source).
    Without them a stay can't be told from the next, so the switch stays off."""
    from hub_settings.models import AppSetting

    row = AppSetting.objects.filter(app_id=STAYS_APP, key=STAYS_SOURCE_KEY).first()
    return row is not None and row.value == STAYS_SOURCE_WITH_IDS


def admins():
    return list(get_user_model().objects.filter(is_active=True, is_staff=True).order_by("first_name", "username"))


def last_seen_stay():
    return _setting(LAST_KEY, {})


def admin_stay_ends(now=None):
    """``(key, checkout)`` of the admin stay last confirmed in progress, or
    ``("", None)``. A sign-in made during it ends with it."""
    last = last_seen_stay()
    if last.get("kind") != ADMIN or not last.get("key"):
        return "", None
    try:
        ends = datetime.fromisoformat(last.get("ends") or "")
    except (TypeError, ValueError):
        return "", None
    if ends.tzinfo is None or ends <= (now or _now()):
        return "", None
    return last["key"], ends


# ---- Device credential --------------------------------------------------------

def device_from_request(request):
    """The enrolled screen whose credential ``request`` carries, or None."""
    header = request.META.get("HTTP_AUTHORIZATION", "")
    scheme, _, value = header.partition(" ")
    if scheme != AUTH_SCHEME or ":" not in value:
        return None
    public_id, _, secret = value.strip().partition(":")
    if not public_id or not SECRET_RE.match(secret or ""):
        return None
    screen = WallScreen.objects.filter(public_id=public_id).first()
    if screen is None or not hmac.compare_digest(screen.secret_hash, _hash(secret)):
        return None
    return screen


def client_ip(request):
    # daphne runs without proxy headers: REMOTE_ADDR is the socket's peer.
    return request.META.get("REMOTE_ADDR", "")


# ---- The lease: who a screen's session may be ------------------------------------

def lease_allows(session, now=None):
    """Whether a signed-in ``session`` may stay signed in.

    Sessions that don't name a wall screen aren't this module's business. One
    that does is signed in only while it is its screen's lease session and the
    lease hasn't expired (checkout), so a stay's sign-in ends on time even if
    nothing ran at checkout.
    """
    try:
        public_id = session.get(SESSION_DEVICE)
    except Exception:
        return False  # can't tell: fail closed (the caller falls back to a guest)
    if not public_id:
        return True
    lease = ScreenLease.objects.filter(screen__public_id=public_id).only("session_key", "expires").first()
    if lease is None or not lease.session_key or lease.session_key != session.session_key:
        return False
    return lease.expires is None or lease.expires > (now or _now())


def end_expired_at_request(session, now=None):
    """LeaseMiddleware found ``session`` is its screen's lease session and the
    lease is past its end (the tick hasn't run yet): sign it out the way the
    tick would, so the screen is told and reloads. Returns whether it did."""
    try:
        public_id = session.get(SESSION_DEVICE)
    except Exception:
        return False
    key = session.session_key
    if not public_id or not key:
        return False
    lease = ScreenLease.objects.select_related("screen").filter(
        screen__public_id=public_id, session_key=key).first()
    if lease is None or lease.expires is None or lease.expires > (now or _now()):
        return False
    sign_out(lease.screen, why="expired", only_session=key)
    return True


def user_for_store(store):
    """The user signed in with session ``store``, held to its screen lease."""
    try:
        user = get_user(_Holder(store))
    except Exception:
        return AnonymousUser()
    if user.is_authenticated and not lease_allows(store):
        return AnonymousUser()
    return user


def user_for_session(session_key):
    if not session_key:
        return AnonymousUser()
    return user_for_store(_store(session_key))


class _Holder:
    def __init__(self, session):
        self.session = session


def _session_alive(session_key):
    return bool(session_key) and _store().exists(session_key)


def _lease_live(lease, now=None):
    """Signed in for real: a session that still exists and a lease not past its end."""
    if not lease.session_key:
        return False
    if lease.expires is not None and lease.expires <= (now or _now()):
        return False
    return _session_alive(lease.session_key)


# ---- Live connections ----------------------------------------------------------

def live(screen):
    """The screen's newest live page socket, or None."""
    from hub import screens

    return screens.for_device(screen.public_id)


def _usable(screen, conn):
    """A socket a grant may go to: a kiosk page, a pre-sign-in session, the
    address the screen checked in from."""
    return (conn is not None and conn.kiosk and bool(conn.session_key)
            and bool(screen.last_ip) and conn.ip == screen.last_ip)


# ---- Sign-in -------------------------------------------------------------------

def sign_in(screen, principal, actor, reason=ScreenLease.MANUAL, stay=None, now=None):
    """Issue a grant to ``screen``'s live page. Returns the grant; its ``state``
    is already final when it couldn't be sent (offline, already signed in)."""
    from hub import alerts

    now = now or _now()
    token = secrets.token_urlsafe(32)
    with transaction.atomic():
        lease, _ = ScreenLease.objects.select_for_update().get_or_create(screen=screen)
        ScreenGrant.objects.filter(screen=screen, state=ScreenGrant.PENDING).update(
            state=ScreenGrant.CANCELLED, detail="replaced")
        conn = live(screen)
        grant = ScreenGrant(
            op=uuid.uuid4().hex, token_hash=_hash(token), screen=screen,
            channel=conn.channel if conn else "", session_key=(conn.session_key or "") if conn else "",
            ip=conn.ip if conn else "", generation=lease.generation, principal=principal, actor=actor,
            reason=reason, stay_id=(stay or {}).get("key", ""), stay_ends=(stay or {}).get("checkout"),
            created=now, expires=now + timedelta(seconds=GRANT_TTL), answer_by=now + timedelta(seconds=ANSWER_S),
        )
        if _lease_live(lease, now):
            grant.state = ScreenGrant.ALREADY
            grant.detail = display_name(lease.principal)
        elif not _is_staff(principal) or (reason == ScreenLease.MANUAL and not _is_staff(actor)):
            grant.state, grant.detail = ScreenGrant.FAILED, "not an admin"
        elif conn is None:
            grant.state = ScreenGrant.OFFLINE
        elif not _usable(screen, conn):
            grant.state, grant.detail = ScreenGrant.FAILED, "not ready"
        grant.save()
    if grant.state == ScreenGrant.PENDING:
        sent = alerts.send_to(grant.channel, {"type": "hub.wall_signin", "grant": token})
        if not sent:
            ScreenGrant.objects.filter(pk=grant.pk, state=ScreenGrant.PENDING).update(state=ScreenGrant.OFFLINE)
            grant.state = ScreenGrant.OFFLINE
    if grant.state != ScreenGrant.PENDING:
        _audit_grant(grant)
    return grant


def grant_status(op, now=None):
    """The grant ``op`` (None if unknown), settling it first: withdrawn after
    15 s without an answer, or as soon as its page has gone."""
    from hub import screens

    now = now or _now()
    grant = ScreenGrant.objects.select_related("screen", "principal", "actor").filter(op=op).first()
    if grant is None or grant.state != ScreenGrant.PENDING:
        return grant
    if now >= grant.answer_by:
        final = ScreenGrant.NO_REPLY
    elif screens.channel_screen(grant.channel) is None:
        final = ScreenGrant.OFFLINE
    else:
        return grant
    if ScreenGrant.objects.filter(pk=grant.pk, state=ScreenGrant.PENDING).update(state=final):
        grant.state = final
        _audit_grant(grant)
    else:
        grant.refresh_from_db()
    return grant


def settle_pending(now=None):
    """Settle every grant that is due (the tick)."""
    now = now or _now()
    for op in ScreenGrant.objects.filter(state=ScreenGrant.PENDING).values_list("op", flat=True):
        grant_status(op, now)
    ScreenGrant.objects.filter(created__lt=now - timedelta(days=2)).delete()
    EnrollCode.objects.filter(expires__lt=now - timedelta(hours=1)).delete()


def _audit_grant(grant):
    name, who = grant.screen.name, display_name(grant.principal)
    by = "admin stay" if grant.reason == ScreenLease.STAY else f"by {display_name(grant.actor)}"
    texts = {
        ScreenGrant.REDEEMED: f"Signed in {name} as {who} ({by})",
        ScreenGrant.NO_REPLY: f"Not signed in: {name} didn't answer",
        ScreenGrant.OFFLINE: f"Not signed in: {name} is offline",
        ScreenGrant.ALREADY: f"Not signed in: {name} is already signed in",
    }
    audit("wall_signin", grant.state == ScreenGrant.REDEEMED,
          texts.get(grant.state, f"Not signed in: {name} ({grant.detail or grant.state})"),
          op_id=grant.op, screen=grant.screen, actor=grant.actor, principal=grant.principal,
          reason=grant.reason, outcome=grant.state)


class Refused(Exception):
    def __init__(self, state, detail=""):
        super().__init__(state)
        self.state, self.detail = state, detail
        self.grant = None


def redeem(request, screen, token, now=None):
    """Sign ``request``'s session in with grant ``token`` (the kiosk app's
    native post). Raises :class:`Refused`; on success returns the grant."""
    now = now or _now()
    if not isinstance(token, str) or not 20 <= len(token) <= 100:
        raise Refused("unknown")
    # A refusal is returned, not raised, so the grant's new state commits.
    with transaction.atomic():
        outcome = _redeem_locked(request, request.session, screen, token, now)
    if isinstance(outcome, Refused):
        if outcome.grant is not None:
            _audit_grant(outcome.grant)
        raise outcome
    grant = outcome
    _audit_grant(grant)
    from broker import visitor

    visitor.clear()
    return grant


def _redeem_locked(request, session, screen, token, now):
    from django.contrib.auth import login

    lease, _ = ScreenLease.objects.select_for_update().get_or_create(screen=screen)
    grant = ScreenGrant.objects.select_for_update(of=("self",)).select_related("principal", "actor").filter(
        token_hash=_hash(token)).first()
    if grant is None or grant.screen_id != screen.pk:
        return Refused("unknown")
    if grant.state != ScreenGrant.PENDING:
        return Refused(grant.state)

    def refuse(state, detail=""):
        grant.state, grant.detail = state, detail
        grant.save(update_fields=["state", "detail"])
        refused = Refused(state, detail)
        refused.grant = grant
        return refused

    if now >= grant.answer_by or now >= grant.expires:
        return refuse(ScreenGrant.NO_REPLY)
    if grant.generation != lease.generation:
        return refuse(ScreenGrant.FAILED, "signed out meanwhile")
    # Still the page it was sent to: the same live socket, on this screen, with the same session.
    from hub import screens

    conn = screens.channel_screen(grant.channel)
    if conn is None or conn.device != screen.public_id or not conn.session_key \
            or not hmac.compare_digest(conn.session_key, grant.session_key):
        return refuse(ScreenGrant.FAILED, "connection changed")
    if grant.reason == ScreenLease.STAY:
        # The switch, its account and the stay are what they were when it was sent.
        # set_rule and a guest arrival change them under the same lease lock.
        current = rule()
        if not current["on"] or current["user"] is None or current["user"].pk != grant.principal_id:
            return refuse(ScreenGrant.CANCELLED, "switch changed")
        if not stay_ids_ok():
            # Stays was switched to a source without stay ids since it was sent.
            return refuse(ScreenGrant.CANCELLED, "stays source changed")
        last = last_seen_stay()
        if last.get("kind") != ADMIN or last.get("key") != grant.stay_id:
            return refuse(ScreenGrant.CANCELLED, "stay changed")
        if lease.vetoed_stay_id and lease.vetoed_stay_id == grant.stay_id:
            return refuse(ScreenGrant.CANCELLED, "signed out by hand")
    if not session.session_key or not hmac.compare_digest(session.session_key, grant.session_key):
        return refuse(ScreenGrant.FAILED, "wrong session")
    if session.get(SESSION_DEVICE) != screen.public_id:
        return refuse(ScreenGrant.FAILED, "wrong session")
    if client_ip(request) != grant.ip:
        return refuse(ScreenGrant.FAILED, "wrong address")
    if _lease_live(lease, now) or request.user.is_authenticated:
        return refuse(ScreenGrant.ALREADY, display_name(lease.principal) if lease.principal else "")
    if not _is_staff(grant.principal) or (grant.reason == ScreenLease.MANUAL and not _is_staff(grant.actor)):
        return refuse(ScreenGrant.FAILED, "not an admin")
    if grant.reason == ScreenLease.STAY and (grant.stay_ends is None or grant.stay_ends <= now):
        return refuse(ScreenGrant.FAILED, "stay over")
    request._wall_redeem = True
    login(request, grant.principal, backend=BACKEND)
    session[SESSION_DEVICE] = screen.public_id
    session.save()
    lease.session_key = session.session_key
    lease.principal, lease.actor, lease.reason = grant.principal, grant.actor, grant.reason
    # During an admin stay every sign-in ends with it, by hand or not.
    key, ends = admin_stay_ends(now)
    if grant.reason == ScreenLease.STAY and key != grant.stay_id:
        key, ends = grant.stay_id, grant.stay_ends
    lease.stay_id = key
    lease.since = now
    lease.expires = ends
    lease.save()
    grant.state = ScreenGrant.REDEEMED
    grant.save(update_fields=["state"])
    return grant


# ---- Sign-out ------------------------------------------------------------------

def sign_out(screen, actor=None, why="manual", veto_stay=None, notify=True, only_session=None):
    """End ``screen``'s sign-in now, online or not. Returns whether it was signed in.

    ``veto_stay``: a manual sign-out during that admin stay sticks until it ends.
    ``only_session``: do nothing unless that is still the lease's session.
    """
    from hub import alerts

    now = _now()
    with transaction.atomic():
        lease, _ = ScreenLease.objects.select_for_update().get_or_create(screen=screen)
        key = lease.session_key
        if only_session is not None and (not key or key != only_session):
            return False
        was_in = _lease_live(lease, now)
        # Its page still shows the signed-in view (an expired lease too): it reloads.
        showing = bool(key) and _session_alive(key)
        lease.generation += 1
        lease.session_key = ""
        lease.principal = None
        lease.actor = None
        lease.reason = ""
        lease.stay_id = ""
        lease.since = None
        lease.expires = None
        if was_in or why == "manual":
            lease.out_at, lease.out_by = now, actor
        if veto_stay:
            lease.vetoed_stay_id = veto_stay
        lease.save()
        ScreenGrant.objects.filter(screen=screen, state=ScreenGrant.PENDING).update(
            state=ScreenGrant.CANCELLED, detail="signed out")
        if key:
            _store(key).delete(key)
    if key:
        alerts.signed_out(key)
    if notify and (showing or why == "removed"):
        _tell_screen(screen, {"type": "hub.wall_signout", "why": why})
    from broker import visitor

    visitor.clear()
    if was_in or showing or why == "manual":
        texts = {"manual": f"Signed out {screen.name} (by {display_name(actor)})",
                 "expired": f"Signed out {screen.name} (admin stay ended)",
                 "guest_stay": f"Signed out {screen.name} (guest stay started)",
                 "rollover": f"Signed out {screen.name} (another admin stay started)",
                 "removed": f"Signed out {screen.name} (removed)",
                 "dropped": f"Signed out {screen.name} (the screen didn't keep the sign-in)",
                 "at_screen": f"Signed out {screen.name} (at the screen)"}
        audit("wall_signout", True, texts.get(why, f"Signed out {screen.name} ({why})"),
              screen=screen, actor=actor, reason=why, outcome="signed_out" if was_in else "was_out")
    return was_in


def _tell_screen(screen, message):
    from hub import alerts, screens

    for conn in screens.all_for_device(screen.public_id):
        alerts.send_to(conn.channel, message)


def signed_in_locally(sender, request=None, user=None, **kwargs):
    """``user_logged_in``: someone signed in with a password at an enrolled
    screen. The lease follows, so Settings shows it and can sign it out."""
    if request is None or getattr(request, "_wall_redeem", False):
        return
    session = getattr(request, "session", None)
    public_id = session.get(SESSION_DEVICE) if session is not None else None
    if not public_id:
        return
    _adopt_session(public_id, session.session_key, user)


def _adopt_session(public_id, session_key, user):
    now = _now()
    with transaction.atomic():
        lease = ScreenLease.objects.select_for_update().select_related("screen").filter(
            screen__public_id=public_id).first()
        if lease is None:
            return False
        if lease.session_key and lease.session_key != session_key:
            _store(lease.session_key).delete(lease.session_key)
        lease.session_key = session_key
        lease.principal = lease.actor = user
        lease.reason = ScreenLease.LOCAL
        # Signed in at the screen during an admin stay: it ends with the stay too.
        lease.stay_id, lease.expires = admin_stay_ends(now)
        lease.since = now
        lease.save()
    audit("wall_signin", True, f"Signed in {lease.screen.name} as {display_name(user)} (at the screen)",
          screen=lease.screen, actor=user, principal=user, reason=ScreenLease.LOCAL, outcome="redeemed")
    kick()
    return True


def signed_out_locally(sender, request=None, user=None, **kwargs):
    """``user_logged_out`` at an enrolled screen (its user menu, or an expired lease)."""
    session = getattr(request, "session", None)
    public_id = session.get(SESSION_DEVICE) if session is not None else None
    if not public_id:
        return
    key = session.session_key
    now = _now()
    veto = current_admin_stay_key()
    with transaction.atomic():
        lease = ScreenLease.objects.select_for_update().filter(screen__public_id=public_id).first()
        if lease is None or not lease.session_key or lease.session_key != key:
            return
        was_in = lease.expires is None or lease.expires > now
        lease.generation += 1
        lease.session_key = ""
        lease.principal = lease.actor = None
        lease.reason = lease.stay_id = ""
        lease.since = lease.expires = None
        if was_in:
            # Signed out at the screen: like Sign out in Settings, it stays out for this admin stay.
            lease.out_at = now
            lease.out_by = user if getattr(user, "is_authenticated", False) else None
            if veto:
                lease.vetoed_stay_id = veto
        lease.save()
        ScreenGrant.objects.filter(screen_id=lease.screen_id, state=ScreenGrant.PENDING).update(
            state=ScreenGrant.CANCELLED, detail="signed out")


# ---- Enrolment -----------------------------------------------------------------

def clean_name(value):
    name = " ".join(str(value or "").split())[:NAME_MAX]
    return name


def start_enrolment(request, name):
    """A one-use code for the kiosk app to enrol the screen ``request`` comes from."""
    if not request.session.session_key:
        request.session.save()
    code = secrets.token_urlsafe(24)
    EnrollCode.objects.create(code_hash=_hash(code), session_key=request.session.session_key,
                              user=request.user, name=name, expires=_now() + timedelta(seconds=ENROL_TTL))
    return code


def enrol(request, code, secret, version="", now=None):
    """The kiosk app's native post: create the screen. Raises :class:`Refused`."""
    now = now or _now()
    if not isinstance(code, str) or not 20 <= len(code) <= 100 or not isinstance(secret, str) \
            or not SECRET_RE.match(secret):
        raise Refused("bad")
    session = request.session
    refused = None
    with transaction.atomic():
        row = EnrollCode.objects.select_for_update().filter(code_hash=_hash(code)).first()
        if row is None or row.used:
            raise Refused("unknown")
        # Spent on any attempt; a refusal below must not roll that back.
        row.used = True
        row.save(update_fields=["used"])
        user = request.user
        if row.expires <= now:
            refused = Refused("expired")
        elif not session.session_key or not hmac.compare_digest(session.session_key, row.session_key):
            refused = Refused("wrong session")
        elif not _is_staff(user) or user.pk != row.user_id:
            refused = Refused("not an admin")
        else:
            old = session.get(SESSION_DEVICE)
            if old:
                # Set up again (after Remove): the old screen's row is gone or stays as it was.
                ScreenLease.objects.filter(screen__public_id=old, session_key=session.session_key).update(
                    session_key="", generation=F("generation") + 1)
            screen = WallScreen.objects.create(name=row.name, secret_hash=_hash(secret), created_by=user,
                                               last_ip=client_ip(request), last_seen=now,
                                               app_version=str(version or "")[:32])
            ScreenLease.objects.create(screen=screen, session_key=session.session_key, principal=user,
                                       actor=user, reason=ScreenLease.LOCAL, since=now)
            session[SESSION_DEVICE] = screen.public_id
            session.save()
    if refused is not None:
        raise refused
    from hub import screens

    screens.bind_device(session.session_key, screen.public_id)
    audit("wall_enrol", True, f"Set up {screen.name} for remote sign-in", screen=screen, actor=user)
    return screen


def remove(screen, actor):
    """Forget ``screen`` (it signs out too). Returns whether it was signed in."""
    was_in = sign_out(screen, actor=actor, why="removed")
    name = screen.name
    screen.delete()
    audit("wall_remove", True, f"Removed {name}", actor=actor)
    return was_in


def check_in(request, screen, version=""):
    """The kiosk app's native check-in on a hub page load: tie the WebView's
    session to ``screen`` and note its address. Returns the CSRF token."""
    from django.middleware.csrf import get_token

    from hub import screens

    session = request.session
    if session.get(SESSION_DEVICE) not in (None, screen.public_id):
        session.flush()
    if session.get(SESSION_DEVICE) != screen.public_id:
        session[SESSION_DEVICE] = screen.public_id
    token = get_token(request)
    session.save()
    user = getattr(request, "user", None)
    lease = ScreenLease.objects.filter(screen=screen).first()
    if user is not None and user.is_authenticated:
        if lease is None or lease.session_key != session.session_key:
            # Signed in at the screen before it was marked (an older app or a set-up again).
            _adopt_session(screen.public_id, session.session_key, user)
    elif lease is not None and lease.session_key and lease.session_key != session.session_key:
        # The screen's own cookie isn't the lease's session: the app dropped a sign-in
        # it redeemed for a page that had gone (or lost its cookies). Nobody holds it.
        sign_out(screen, why="dropped", notify=False, only_session=lease.session_key)
    now = _now()
    WallScreen.objects.filter(pk=screen.pk).update(last_ip=client_ip(request), last_seen=now,
                                                  app_version=str(version or "")[:32])
    screen.last_ip, screen.last_seen = client_ip(request), now
    screens.bind_device(session.session_key, screen.public_id)
    kick()
    return token


def connected(device):
    """A page of enrolled screen ``device`` said hello: note it, then reconcile."""
    if device:
        seen(device)
        kick()


def seen(device):
    WallScreen.objects.filter(public_id=device).update(last_seen=_now())


def device_of_session(session_key):
    if not session_key:
        return None
    try:
        public_id = _store(session_key).get(SESSION_DEVICE)
    except Exception:
        return None
    if public_id and WallScreen.objects.filter(public_id=public_id).exists():
        return public_id
    return None


# ---- Stays ----------------------------------------------------------------------

def stays_installed():
    from hub.modes import plugins

    return any(s.id == STAYS_APP and s.stay for s in plugins())


def stay_now(now=None):
    """``(kind, stay)`` from the Stays app only, strictly.

    ``kind`` is ADMIN or GUEST for a stay in progress (``arrival <= now <
    checkout``, both tz-aware), NONE when Stays answered fresh with no stay
    now, NOID for an admin stay without a stable id (never followed), UNKNOWN
    when it is missing, stale, failed or malformed. A guest stay without an id
    gets one from its arrival: it only ever signs screens out.
    ``stay`` is ``{"key", "arrival", "checkout", "guest"}``.
    """
    from hub import status
    from hub.modes import plugins

    now = now or _now()
    specs = [s for s in plugins() if s.id == STAYS_APP and s.stay]
    if not specs:
        return UNKNOWN, None
    spec = specs[0]
    try:
        results = status._gather([("stay", spec.id, spec.stay, status._stay_value, status.STAY_TTL)],
                                 status.STAY_TIMEOUT)
    except Exception:
        log.exception("stay lookup failed")
        return UNKNOWN, None
    entry = results.get(("stay", spec.id))
    if not entry or entry.get("stale") or not isinstance(entry.get("updated"), (int, float)) \
            or time.time() - entry["updated"] > STAY_MAX_AGE:
        return UNKNOWN, None
    value = entry.get("value")
    if value is None:
        return NONE, None
    if not isinstance(value, dict):
        return UNKNOWN, None
    arrival, checkout = value.get("arrival"), value.get("checkout")
    if not all(isinstance(t, datetime) and t.tzinfo is not None and t.utcoffset() is not None
               for t in (arrival, checkout)) or checkout <= arrival:
        return UNKNOWN, None
    if not (arrival <= now < checkout):
        return NONE, None
    stay_id = value.get("id")
    admin = value.get("admin") is True
    stay = {"key": stay_id, "arrival": arrival, "checkout": checkout, "guest": value.get("guest") or ""}
    if not status.valid_stay_id(stay_id):
        if admin:
            # An admin stay that can't be told from the next one is never followed.
            return NOID, {**stay, "key": ""}
        # A guest stay only ever signs screens out, which needs no stable id.
        stay["key"] = "guest-at:" + arrival.isoformat()
    return (ADMIN if admin else GUEST), stay


# ---- Reconcile -----------------------------------------------------------------

_reconcile_lock = threading.Lock()
_kick_lock = threading.Lock()
_kick_pending = False
_pushed = set()


def kick():
    """Reconcile soon, in the background (a screen connected or checked in)."""
    global _kick_pending
    if getattr(settings, "WALLSCREENS_SYNC_RECONCILE", False):
        reconcile()
        return
    with _kick_lock:
        if _kick_pending:
            return
        _kick_pending = True

    def run():
        global _kick_pending
        from django.db import close_old_connections

        time.sleep(0.5)
        with _kick_lock:
            _kick_pending = False
        try:
            reconcile()
        except Exception:
            log.exception("wall screen reconcile failed")
        finally:
            close_old_connections()

    threading.Thread(target=run, name="wallscreens-kick", daemon=True).start()


def reconcile(now=None):
    """Bring every screen in line with its lease and the current stay."""
    with _reconcile_lock:
        return _reconcile(now or _now())


def _cancel_pending(why, reason=None):
    """Withdraw grants still waiting, each under its screen's lease lock (the
    lock a redemption holds), so none can be redeemed after this."""
    for screen_id in ScreenGrant.objects.filter(state=ScreenGrant.PENDING).values_list(
            "screen_id", flat=True).distinct():
        with transaction.atomic():
            ScreenLease.objects.select_for_update().filter(screen_id=screen_id).first()
            pending = ScreenGrant.objects.filter(screen_id=screen_id, state=ScreenGrant.PENDING)
            if reason:
                pending = pending.filter(reason=reason)
            pending.update(state=ScreenGrant.CANCELLED, detail=why)


def _reconcile(now):
    done = {"expired": 0, "signed_out": 0, "adopted": 0, "granted": 0}
    settle_pending(now)
    # 1. Leases past their end (checkout), even if the hub was down then.
    for lease in ScreenLease.objects.select_related("screen").exclude(session_key="").filter(expires__lte=now):
        sign_out(lease.screen, why="expired")
        done["expired"] += 1
    kind, stay = stay_now(now)
    last = last_seen_stay()
    key = (stay or {}).get("key", "")
    ends = stay["checkout"].isoformat() if stay and stay.get("checkout") else ""
    changed = (last.get("kind"), last.get("key", "")) != (kind, key)
    if kind in (ADMIN, GUEST, NONE, NOID) and (changed or last.get("ends", "") != ends):
        # Saved first: a redemption checks it under the lease lock taken below.
        _save_setting(LAST_KEY, {"kind": kind, "key": key, "ends": ends})
    if kind in (GUEST, NONE):
        # A confirmed answer that no admin stay is on: its grants go, and so does
        # every sign-in that was held to an admin stay. (Stays not answering, or an
        # admin stay without an id, keeps the stored deadline.) A guest arrival
        # withdraws every grant, by hand too.
        _cancel_pending("stay ended", None if kind == GUEST and changed else ScreenLease.STAY)
        for lease in ScreenLease.objects.select_related("screen").exclude(session_key="").exclude(stay_id=""):
            if kind == GUEST and changed:
                continue   # signed out just below, as a guest arrival
            sign_out(lease.screen, why="expired")
            done["signed_out"] += 1
    if kind == GUEST and changed:
        # A guest stay starting signs every wall screen out, the switch on or off.
        for lease in ScreenLease.objects.select_related("screen").exclude(session_key=""):
            sign_out(lease.screen, why="guest_stay")
            done["signed_out"] += 1
    if kind == ADMIN:
        if changed:
            _cancel_pending("stay changed", ScreenLease.STAY)
            # Every sign-in held to the earlier stay ends with it: sent for it, by hand,
            # or a password at the screen that was adopted into it.
            for lease in ScreenLease.objects.select_related("screen").exclude(session_key="") \
                    .exclude(stay_id="").exclude(stay_id=key):
                sign_out(lease.screen, why="rollover")
                done["signed_out"] += 1
        # Everyone signed in now ends with this stay (adopted), and follows a changed checkout.
        for lease in ScreenLease.objects.select_related("screen").exclude(session_key=""):
            if lease.stay_id != key or lease.expires != stay["checkout"]:
                with transaction.atomic():
                    locked = ScreenLease.objects.select_for_update().get(pk=lease.pk)
                    if locked.session_key == lease.session_key and locked.session_key:
                        locked.stay_id, locked.expires = key, stay["checkout"]
                        locked.save(update_fields=["stay_id", "expires"])
                        done["adopted"] += 1
        done["granted"] = _rule_sign_ins(stay, now)
    return done


def _rule_sign_ins(stay, now):
    current = rule()
    user = current["user"]
    if not current["on"] or not _is_staff(user) or not stay_ids_ok():
        return 0
    sent = 0
    for screen in WallScreen.objects.select_related("lease"):
        lease = getattr(screen, "lease", None)
        if lease is None or lease.vetoed_stay_id == stay["key"] or _lease_live(lease, now):
            continue
        if ScreenGrant.objects.filter(screen=screen, state=ScreenGrant.PENDING).exists():
            continue
        conn = live(screen)
        if conn is None:
            _push_offline(screen, stay)
            continue
        if not _usable(screen, conn):
            continue
        grant = sign_in(screen, user, None, ScreenLease.STAY, stay, now)
        if grant.state == ScreenGrant.PENDING:
            sent += 1
    return sent


def _push_offline(screen, stay):
    mark = (screen.public_id, stay["key"])
    if mark in _pushed:
        return
    _pushed.add(mark)

    def run():
        try:
            from hub_settings import phone

            phone.deliver("Wall screens", f"Couldn't sign {screen.name} in for the admin stay. It's offline. "
                                          "It signs in when it's back on.", who="wallscreens")
        except Exception:
            log.exception("wall screen push failed")

    threading.Thread(target=run, daemon=True).start()


def current_admin_stay_key():
    last = last_seen_stay()
    return last.get("key", "") if last.get("kind") == ADMIN else ""
