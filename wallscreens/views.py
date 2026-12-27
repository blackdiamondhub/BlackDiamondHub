"""Wall screen endpoints: the kiosk app's native calls, and Settings -> Wall screens."""
import json
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_GET, require_POST

from hub import screen_speakers

from . import core, render
from .models import ScreenGrant, ScreenLease, WallScreen

MAX_BODY = 4096


def _json_body(request):
    if len(request.body or b"") > MAX_BODY:
        return None
    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _no_store(resp):
    resp["Cache-Control"] = "no-store"
    return resp


# ---- The kiosk app (native) ------------------------------------------------------------

@csrf_exempt
@require_POST
@never_cache
@sensitive_variables("data", "speaker")
def device_check_in(request):
    """The kiosk app, on every hub page load: ``Authorization: BDH-Screen
    <id>:<secret>`` with the WebView's own cookie. Ties that session to the
    screen and returns the CSRF token the app's later posts need. A 401 means
    the screen was removed: the app forgets its credential."""
    screen = core.device_from_request(request)
    if screen is None:
        return _no_store(JsonResponse({"ok": False, "error": "unknown screen"}, status=401))
    data = _json_body(request) or {}
    token = core.check_in(request, screen, data.get("version", ""))
    # The speaker ticket for the session just bound (hub.screen_speakers); the app hands it to the top page.
    speaker = screen_speakers.ticket(screen.public_id, request.session.session_key)
    return _no_store(JsonResponse({"ok": True, "name": screen.name, "csrf": token, "speaker": speaker}))


@require_POST
@never_cache
@sensitive_variables("data", "token")
def device_redeem(request):
    """The kiosk app's native post of a grant the page was sent: the screen's
    credential, the WebView's session cookie and its CSRF token (checked by
    CsrfViewMiddleware). The rotated session cookie comes back in Set-Cookie."""
    screen = core.device_from_request(request)
    if screen is None:
        return _no_store(JsonResponse({"ok": False, "error": "unknown screen"}, status=401))
    data = _json_body(request)
    token = data.get("grant") if data else None
    try:
        grant = core.redeem(request, screen, token)
    except core.Refused as no:
        return _no_store(JsonResponse({"ok": False, "error": no.state}, status=409))
    return _no_store(JsonResponse({"ok": True, "name": core.display_name(grant.principal),
                                   "reason": grant.reason}))


@require_POST
@never_cache
@sensitive_post_parameters()
@sensitive_variables("data", "secret", "code")
def device_enrol(request):
    """The kiosk app's native post to set up remote sign-in: a one-use code
    the page got from Settings, the secret the app made, the WebView's session
    cookie and CSRF token. The hub keeps the secret's hash only."""
    data = _json_body(request)
    if data is None:
        return _no_store(JsonResponse({"ok": False, "error": "bad"}, status=400))
    try:
        screen = core.enrol(request, data.get("code"), data.get("secret"), data.get("version", ""))
    except core.Refused as no:
        return _no_store(JsonResponse({"ok": False, "error": no.state}, status=409))
    return _no_store(JsonResponse({"ok": True, "id": screen.public_id, "name": screen.name}))


@csrf_exempt
@require_POST
@never_cache
def device_render_key(request):
    """The kiosk app's one-time key agreement for render telemetry, with the
    screen credential: its P-256 public key in, the hub's ephemeral public key
    out. Only public keys cross the wire. The first key stays: a retry with the
    same kiosk public key (its reply was lost) gets the same hub public key;
    another gets 409 until the screen is removed and set up again (see
    :mod:`wallscreens.render`)."""
    screen = core.device_from_request(request)
    if screen is None:
        return _no_store(JsonResponse({"ok": False, "error": "unknown screen"}, status=401))
    data = _json_body(request)
    try:
        hub_pub = render.agree_key(screen, data.get("pub") if data else None)
    except render.Refused as no:
        return _no_store(JsonResponse({"ok": False, "error": no.reason}, status=no.status))
    return _no_store(JsonResponse({"ok": True, "pub": hub_pub}))


@csrf_exempt
@require_POST
@never_cache
@sensitive_variables("key")
def device_render(request):
    """One signed render sample from the kiosk app. The reply carries the
    "Restart frozen screens" setting and a fresh ``hub_nonce`` for the next
    sample to echo (freshness), signed the same way."""
    from display.options import value

    try:
        _screen, sample, key, hub_nonce = render.accept(request)
    except render.Refused as no:
        render.note_refused(no)
        return _no_store(JsonResponse({"ok": False, "error": no.reason}, status=no.status))
    resp = JsonResponse({"restart_frozen": bool(value("restart_frozen")), "hub_nonce": hub_nonce})
    resp["X-BDH-Sig"] = render.response_mac(key, sample.boot_id, sample.seq, resp.content)
    return _no_store(resp)


# ---- Settings -> Wall screens --------------------------------------------------------------

def _staff(user):
    return user.is_authenticated and user.is_active and user.is_staff


def staff_json(view):
    """Staff only; anyone else gets a 403 (these are fetched, never visited)."""
    def wrapped(request, *args, **kwargs):
        if not _staff(request.user):
            # signed_in: a page whose session ended says "Sign in again." (hub/reply.js), not "try again".
            return JsonResponse({"ok": False, "error": "forbidden", "signed_in": request.user.is_authenticated},
                                status=403)
        return view(request, *args, **kwargs)
    wrapped.__name__ = view.__name__
    wrapped.__doc__ = view.__doc__
    return wrapped


def _tz():
    from zoneinfo import ZoneInfo

    from bdh_sdk.location import location

    try:
        return ZoneInfo(location().timezone)
    except Exception:
        return timezone.get_current_timezone()


def _clock(dt, tz):
    return dt.astimezone(tz).strftime("%-I:%M %p")


def _abbr(local):
    """The zone's letter abbreviation, or "" (zones without one show as "-03")."""
    name = local.strftime("%Z")
    return name if name.isalpha() else ""


def _offset(local):
    total = int((local.utcoffset() or timedelta(0)).total_seconds()) // 60
    if total == 0:
        return "UTC"
    hours, mins = divmod(abs(total), 60)
    return f"UTC{'+' if total > 0 else '-'}{hours}" + (f":{mins:02d}" if mins else "")


def when(dt, now=None, tz=None):
    """"just now", "4:12 PM", "Yesterday, 9:42 PM", "Fri 2:00 PM", "Dec 7, 2:00 PM";
    with the abbreviation when it differs from the page note's (rule 16)."""
    if dt is None:
        return ""
    tz = tz or _tz()
    now = now or timezone.now()
    if timedelta(0) <= now - dt < timedelta(minutes=1):
        return "just now"
    local, here = dt.astimezone(tz), now.astimezone(tz)
    days = (here.date() - local.date()).days
    if days == 0:
        text = _clock(dt, tz)
    elif days == 1:
        text = "Yesterday, " + _clock(dt, tz)
    elif 1 < days < 7:
        text = local.strftime("%a ") + _clock(dt, tz)
    else:
        text = local.strftime("%b %-d, ") + _clock(dt, tz)
    if local.utcoffset() != here.utcoffset():
        text += " " + (_abbr(local) or _offset(local))
    return text


def tz_note(tz=None, now=None):
    """"Times are MST (UTC-7)." (UI rule 16)."""
    local = (now or timezone.now()).astimezone(tz or _tz())
    offset, abbr = _offset(local), _abbr(local)
    if offset == "UTC":
        return "Times are UTC."
    return f"Times are {abbr} ({offset})." if abbr else f"Times are {offset}."


def _by(user, viewer):
    if user is None:
        return ""
    return "you" if viewer is not None and user.pk == viewer.pk else core.display_name(user)


def row(screen, viewer, this_device, now=None, tz=None):
    """One screen as the Settings list shows it."""
    now = now or timezone.now()
    tz = tz or _tz()
    lease = getattr(screen, "lease", None)
    conn = core.live(screen)
    online = conn is not None
    signed_in = lease is not None and core._lease_live(lease, now)
    who = core.display_name(lease.principal) if signed_in else ""
    pending = ScreenGrant.objects.filter(screen=screen, state=ScreenGrant.PENDING).exists()
    if signed_in and online:
        state, text = "in", f"Signed in as {who}"
    elif signed_in:
        state, text = "off", f"Offline, signed in as {who}"
    elif online:
        state, text = "guest", "Guest view"
    else:
        state, text = "off", "Offline"
    if signed_in and lease.reason == ScreenLease.STAY:
        meta = f"For the admin stay, since {when(lease.since, now, tz)}"
    elif signed_in and lease.reason == ScreenLease.LOCAL:
        meta = f"At this screen, {when(lease.since, now, tz)}"
    elif signed_in:
        meta = f"By {_by(lease.actor, viewer)}, {when(lease.since, now, tz)}"
    elif lease is not None and lease.out_at and lease.vetoed_stay_id \
            and lease.vetoed_stay_id == core.current_admin_stay_key():
        meta = (f"Signed out by {_by(lease.out_by, viewer)}, {when(lease.out_at, now, tz)}. "
                "Stays signed out until the admin stay ends.")
    elif online:
        meta = "Online"
    else:
        meta = f"Last seen {when(screen.last_seen, now, tz)}. Guest view then." if screen.last_seen else ""
    if signed_in and not online and screen.last_seen:
        meta = f"Last seen {when(screen.last_seen, now, tz)}"
    return {
        "id": screen.public_id, "name": screen.name, "state": state, "text": text, "meta": meta,
        "online": online, "signed_in": signed_in, "pending": pending,
        "this": bool(this_device) and this_device == screen.public_id,
    }


def rows(viewer, this_device):
    tz, now = _tz(), timezone.now()
    screens = WallScreen.objects.select_related("lease", "lease__principal", "lease__actor", "lease__out_by")
    return [row(s, viewer, this_device, now, tz) for s in screens.order_by("name", "id")]


def _now_line(kind, stay, tz):
    if kind == core.ADMIN:
        ends = stay["checkout"].astimezone(tz).strftime("%a, %b %-d")
        return f"Admin stay until {ends}. The wall screens sign out when it ends."
    if kind == core.UNKNOWN:
        return ("Can't reach Stays right now, so it isn't known if an admin stay is on. "
                "Signing in by hand still works.")
    if kind == core.NOID:
        return ("Stays can't tell one stay from the next yet, so wall screens can't follow admin stays. "
                "Signing in by hand still works.")
    return "No admin stay now."


def page(request):
    from bdh_sdk.branding import brand as site_brand
    from hub_settings.views import _render

    tz = _tz()
    current = core.rule()
    installed = core.stays_installed()
    ids_ok = installed and core.stay_ids_ok()
    kind, stay = core.stay_now() if installed else (core.UNKNOWN, None)
    this_device = request.session.get(core.SESSION_DEVICE) or ""
    if this_device and not WallScreen.objects.filter(public_id=this_device).exists():
        this_device = ""
    saved = request.session.pop("wallscreens_saved", "")
    return _render(
        request, "wallscreens/settings.html", "wallscreens",
        brand=site_brand()["name"], rows=rows(request.user, this_device), this_device=this_device,
        rule=current, admins=core.admins(), stays_installed=installed, ids_ok=ids_ok,
        now_line=_now_line(kind, stay, tz) if installed else "", tz_note=tz_note(tz),
        saved_text=saved, me=core.display_name(request.user),
    )


@require_GET
@staff_json
def rows_json(request):
    this_device = request.session.get(core.SESSION_DEVICE) or ""
    return _no_store(JsonResponse({"rows": rows(request.user, this_device)}))


def _screen(public_id):
    return get_object_or_404(WallScreen, public_id=public_id)


@require_POST
@staff_json
def sign_in(request, public_id):
    """Sign ``public_id`` in as the admin asking. Returns the grant's ``op`` to poll."""
    screen = _screen(public_id)
    grant = core.sign_in(screen, request.user, request.user, ScreenLease.MANUAL)
    return JsonResponse(_grant_json(grant))


def _grant_json(grant):
    # "ok": the hub handled it (hubReply); "state" says how it went.
    return {"ok": True, "op": grant.op, "state": grant.state, "name": grant.screen.name,
            "as": core.display_name(grant.principal),
            "already": grant.detail if grant.state == ScreenGrant.ALREADY else "",
            "detail": "" if grant.state == ScreenGrant.ALREADY else grant.detail}


@require_GET
@staff_json
def op_status(request, op):
    grant = core.grant_status(op)
    if grant is None:
        return JsonResponse({"ok": False}, status=404)
    return _no_store(JsonResponse(_grant_json(grant)))


@require_POST
@staff_json
def sign_out(request, public_id):
    screen = _screen(public_id)
    online = core.live(screen) is not None
    was_in = core.sign_out(screen, actor=request.user, why="manual",
                           veto_stay=core.current_admin_stay_key() or None)
    return JsonResponse({"ok": True, "was_in": was_in, "online": online, "name": screen.name})


@require_POST
@staff_json
def rename(request, public_id):
    screen = _screen(public_id)
    name = core.clean_name(request.POST.get("name"))
    if not name:
        return JsonResponse({"ok": False, "error": "Give it a name."}, status=400)
    if name != screen.name:
        old, screen.name = screen.name, name
        screen.save(update_fields=["name"])
        core.audit("wall_rename", True, f"Renamed {old} to {name}", screen=screen, actor=request.user)
    return JsonResponse({"ok": True, "name": screen.name})


@require_POST
@staff_json
def remove(request, public_id):
    screen = _screen(public_id)
    name = screen.name
    was_in = core.remove(screen, request.user)
    return JsonResponse({"ok": True, "was_in": was_in, "name": name})


@require_POST
@staff_json
def enrol_start(request):
    """A one-use code for the screen this page is on to set itself up."""
    name = core.clean_name(request.POST.get("name"))
    if not name:
        return JsonResponse({"ok": False, "error": "Give it a name."}, status=400)
    return _no_store(JsonResponse({"ok": True, "code": core.start_enrolment(request, name), "name": name}))


@require_POST
def admin_stays(request):
    """Save the admin-stays switch (a normal form post, then the saved toast)."""
    from hub_settings.views import staff_page

    return staff_page(_admin_stays)(request)


def _admin_stays(request):
    on = request.POST.get("on") == "1"
    user = None
    raw = request.POST.get("user", "")
    if raw.isdigit():
        user = get_user_model().objects.filter(pk=int(raw), is_active=True, is_staff=True).first()
    if (on and user is None):
        user = request.user
    before = core.rule()
    if not on and user is None:
        user = before["user"]   # a switched-off select isn't posted: keep the choice
    if not core.stays_installed() or not core.stay_ids_ok():
        on = False   # fail closed: without stable stay ids the hub can't tell stays apart
    core.set_rule(on, user, request.user)
    if on:
        kind, stay = core.stay_now()
        count = 0
        if kind == core.ADMIN:
            for screen in WallScreen.objects.select_related("lease"):
                lease = getattr(screen, "lease", None)
                if lease is None or (lease.vetoed_stay_id != stay["key"] and not core._lease_live(lease)):
                    count += 1
        if count:
            text = f"Saved. Signing in {count} wall screen{'s' if count != 1 else ''} now."
        else:
            text = "Saved."
        core.kick()
    elif before["on"]:
        text = "Saved. The wall screens stay as they are until you sign them out."
    else:
        text = "Saved."
    request.session["wallscreens_saved"] = text
    return redirect(reverse("hub_settings_wallscreens") + "?saved=1")
