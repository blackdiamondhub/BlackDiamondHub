"""Homepage JSON API: status lines and quick-action shortcuts."""
import hmac
import json
import logging
import os

from bdh_sdk import units
from bdh_sdk.grants import HUB_TOPICS
from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from hub_settings.models import AppSetting

from . import status
from .context_processors import stay_key
from .modes import resolve_mode
from .plugins import ADMIN

logger = logging.getLogger(__name__)


# The homepage itself only waits this long for hooks with nothing cached yet;
# its first poll fills in the rest.
PAGE_TIMEOUT = 1.0


def home_data(mode, timeout=status.TIMEOUT):
    """``status.home_data`` plus each shortcut's URL."""
    data = status.home_data(mode, timeout=timeout)
    for sc in data["shortcuts"]:
        sc["url"] = reverse("hub_shortcut", args=[sc["plugin"], sc["id"]])
    for plugin_id, st in data["status"].items():
        if st.get("rows") or st.get("actions"):
            st["action_url"] = reverse("hub_action", args=[plugin_id])
    return data


@never_cache
@require_GET
def clock(request):
    from .clock import build_id, utc_offset_minutes

    return JsonResponse({"offset": utc_offset_minutes(), "build": build_id()})


@never_cache
@require_GET
def home_status(request):
    from hub_settings import assistant_switch

    from .guest_access import view_signature

    mode = resolve_mode(request)
    user = request.user
    return JsonResponse({"mode": mode, "stay": stay_key(request)["hub_stay_key"](),
                         "card": status.lodge_card(mode), **home_data(mode),
                         "assistant": assistant_switch.for_page(), "view": view_signature(mode),
                         # Home screen editing stops (and the page reloads) when this turns false.
                         "can_edit": bool(user.is_authenticated and user.is_active and user.is_staff)})


@require_GET
def view(request):
    """What this viewer can see: ``{sig, apps}``, the ids of the apps they may
    use and a signature that changes when that set does
    (``hub.guest_access``). Pages poll it to drop hidden apps."""
    from .guest_access import view_signature, visible_ids

    mode = resolve_mode(request)
    response = JsonResponse({"sig": view_signature(mode), "apps": visible_ids(mode)})
    response["Cache-Control"] = "private, no-store"
    return response


def _url_allowed(request, url):
    return status._url_allowed(url, resolve_mode(request))


@never_cache
@require_POST
def run_shortcut(request, plugin, shortcut):
    mode = resolve_mode(request)
    try:
        message = status.run_shortcut(plugin, shortcut, mode)
    except status.ShortcutNotFound:
        return JsonResponse({"ok": False, "error": "Shortcut not available"}, status=404)
    except Exception:
        logger.exception("Shortcut %s/%s failed", plugin, shortcut)
        return JsonResponse({"ok": False, "error": "That didn't work, please try again"}, status=502)
    return JsonResponse({"ok": True, "message": message or ""})


@never_cache
@require_POST
def run_action(request, plugin):
    """Runs a status button: form fields ``row`` ("" for tile-wide) and ``action``."""
    mode = resolve_mode(request)
    row, action = request.POST.get("row", ""), request.POST.get("action", "")
    result = status.run_tile_action(plugin, row, action, mode)
    # Every outcome carries the revision the page waits for (#542).
    body = {"ok": result.ok, "rev": status.rev_value(result.rev)}
    if result.ok:
        body["message"] = result.message
    else:
        body["error"] = result.error
    return JsonResponse(body, status=result.http_status)


@never_cache
@require_POST
def set_units(request):
    """The title-bar °C/°F toggle: saves the hub-wide units every app follows.

    Anyone at the hub can flip it, guests included.
    """
    system = request.POST.get("units", "")
    if system not in (units.METRIC, units.IMPERIAL):
        return JsonResponse({"ok": False, "error": "units must be metric or imperial"}, status=400)
    if units.system() != system:
        user = request.user if request.user.is_authenticated else None
        AppSetting.objects.update_or_create(
            app_id="hub", key="units", defaults={"value": system, "updated_by": user})
        status.forget_units()
    return JsonResponse({"ok": True, "units": system})


@never_cache
@require_POST
def set_assistant(request):
    """The title-bar voice assistant switch (``hub_settings.assistant_switch``).

    Anyone at the hub can flip it, guests included. Recorded as the screen's
    address, or the admin's account when signed in; never a guest's name.
    """
    from hub_settings import assistant_switch

    on = request.POST.get("enabled", "")
    if on not in ("true", "false"):
        return JsonResponse({"ok": False, "error": "enabled must be true or false"}, status=400)
    if request.user.is_authenticated and request.user.is_staff:
        source, actor = "admin", request.user.get_username()
    else:
        source, actor = "screen", request.META.get("REMOTE_ADDR") or ""
    state = assistant_switch.set_enabled(on == "true", source, actor)
    return JsonResponse({"ok": True, "enabled": state["enabled"]})


SAMPLE_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Test alert</title><style>
html{height:100%;background:linear-gradient(160deg,#1b2b4d,#5a6f9a)}body{margin:0;height:100%;color:#fff;
font:600 28px/1.3 system-ui,sans-serif;display:flex;align-items:center;justify-content:center;text-align:center}
</style></head><body><div>This is a test alert.<br><small style="font-weight:400;opacity:.7">
Apps show live video or other content here.</small></div></body></html>"""


@never_cache
@require_GET
@staff_member_required
def tools_list(request):
    """The assistant tools an admin session would get (for testing; an MCP server later)."""
    from . import tools

    return JsonResponse({"mode": ADMIN, "tools": tools.listing(ADMIN)})


@never_cache
@require_GET
def assist_page(request, ticket):
    """Redeem an assistant show/open ticket (``hub.assist``): once, from the
    screen it was pushed to, while the conversation is on. Redirects to the
    page, which then loads with this screen's own sign-in.

    A refused ticket answers the popup frame (``show``) with a bare 410/404,
    but a whole-page ``open`` (``?nav=1``) is sent back to the page it came
    from, so a screen is never left on a blank error page. A redeemed ``open``
    lands with a ``#bdh-assist`` fragment (unless the page has its own): the
    BDH Display kiosk's sign that a voice "open" succeeded."""
    from django.http import HttpResponseRedirect
    from django.utils.http import url_has_allowed_host_and_scheme

    from . import assist

    url, why = assist.redeem(ticket, request.META.get("REMOTE_ADDR"), request.session.session_key)
    if url is not None and not _url_allowed(request, url):
        url, why = None, "unknown"
    if url is None:
        if request.GET.get("nav") != "1":
            return HttpResponse(status=410 if why in ("ended", "expired") else 404)
        back = request.META.get("HTTP_REFERER", "")
        safe = url_has_allowed_host_and_scheme(back, {request.get_host()}, request.is_secure())
        if not safe or "/hub/api/assist/" in back:
            back = "/"
        return HttpResponseRedirect(back)
    if request.GET.get("nav") == "1" and "#" not in url:
        url += "#bdh-assist"  # bdh-display 1.23: the kiosk yields its overlay to this page
    response = HttpResponseRedirect(url)
    response["Referrer-Policy"] = "no-referrer"
    return response


@never_cache
@staff_member_required
def alert_test(request):
    """Pushes a sample alert to every screen. ``?embed=/path/`` shows that page instead; ``?sound=`` picks the chime
    and ``?speak=`` has the screens say something."""
    from bdh_sdk.alerts import Alert, push

    try:
        alert = Alert(app="hub", key="hub:test", title="Test alert", body="Sent from the hub",
                      embed_url=request.GET.get("embed") or reverse("hub_alert_sample"),
                      ttl=int(request.GET.get("ttl", 30)), sound=request.GET.get("sound") or None,
                      speak=request.GET.get("speak", ""))
    except ValueError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
    push(alert)
    return JsonResponse({"ok": True})


@require_GET
def tts(request):
    """``?text=`` spoken, for alerts that speak (``Alert.speak``) on the screens. ``?chime=<id>`` puts that
    built-in chime in front, as one MP3 like the speakers play; with no text it's the chime alone."""
    from bdh_sdk import ha, speakers
    from bdh_sdk.alerts import CHIMES, SILENT

    from hub_settings import speakers as hub_speakers

    text, chime = request.GET.get("text", ""), request.GET.get("chime", "")
    if chime in ("", SILENT, "silent"):
        chime = None
    elif chime not in CHIMES:
        return JsonResponse({"ok": False, "error": f"unknown chime {chime!r}"}, status=400)
    try:
        if chime and not text.strip():
            audio, content_type = hub_speakers.chime_bytes(chime), "audio/mpeg"
        else:
            audio, content_type = speakers.tts_audio(text, voice=request.GET.get("voice") or None)
            if chime:
                audio, content_type = hub_speakers.screen_audio(text, chime, audio, content_type)
    except ValueError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
    except ha.HAError:
        logger.warning("text-to-speech failed", exc_info=True)
        return JsonResponse({"ok": False, "error": "text-to-speech unavailable"}, status=502)
    response = HttpResponse(audio, content_type=content_type)
    response["Cache-Control"] = "public, max-age=86400"
    return response


@require_GET
def alert_sample(request):
    return HttpResponse(SAMPLE_PAGE)


@require_GET
def og_image(request):
    """The site's link-preview card, for og:image (UniFi Connect thumbnails, chat apps)."""
    from .context_processors import og_image_path

    path = og_image_path()
    if not path:
        raise Http404
    response = FileResponse(open(path, "rb"), content_type="image/png")
    response["Cache-Control"] = "public, max-age=86400"
    return response



@csrf_exempt
@require_POST
def event_hook(request, source, topic):
    """Publish ``<source>/<topic>`` from a ``webhook`` event source (see hub/events.py)."""
    from bdh_sdk import events

    conf = settings.HUB_EVENT_SOURCES.get(source)
    if not conf or conf["type"] != "webhook" or source in HUB_TOPICS:
        raise Http404
    secret = os.environ.get(conf["secret_env"], "")
    given = request.headers.get("X-Hub-Secret", "")
    if not secret or not hmac.compare_digest(given.encode(), secret.encode()):
        return JsonResponse({"error": "forbidden"}, status=403)
    try:
        data = json.loads(request.body) if request.body else None
    except ValueError:
        return JsonResponse({"error": "body must be JSON"}, status=400)
    try:
        events.publish(f"{source}/{topic}", data)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    return JsonResponse({"ok": True})
