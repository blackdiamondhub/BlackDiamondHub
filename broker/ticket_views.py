"""``POST /_bdh/tickets/page``: a page ticket for one exact command (seam S5; plan §4).

Called only by the hub shell's ``embed-host.js`` (same origin, the session's CSRF token) when an app's page
asks ``bdh.ticket``. A refusal is ``{ok: false, error: <code>}``, checked in the seam's order:
``method_not_allowed``, ``csrf_failed``, ``bad_origin``, ``not_signed_in``, ``bad_request``,
``unknown_app``, ``not_granted``, ``unknown_control``, ``invalid_value``, ``needs_screen`` (409),
``rate_limited`` (429, with ``retry_after``).

These checks only spare the app a doomed command: the command's accept re-checks the session, the
grants and guest sharing under row locks (``appliances.control.consumer``). ``not_signed_in`` is a page
whose session has ended (its cookie names a session that's gone); an anonymous guest with no session
yet gets a saved one, so the ticket names a real session.
"""
import json

from django.conf import settings
from django.http import JsonResponse
from django.middleware.csrf import CsrfViewMiddleware
from django.views.decorators.csrf import csrf_exempt

from bdh_sdk import appliance_contracts as contracts
from bdh_sdk import appliances as ap

from . import tickets
from .ratelimit import Limiter

OP = "tickets.page"
MAX_BODY = 8 * 1024

limiter = Limiter()


def _no(code, status, **extra):
    resp = JsonResponse({"ok": False, "error": code, **extra}, status=status)
    resp["Cache-Control"] = "no-store"
    return resp


def _csrf_ok(request):
    return CsrfViewMiddleware(lambda r: None).process_view(request, None, (), {}) is None


def _same_origin(request):
    origin = request.META.get("HTTP_ORIGIN") or ""
    site = request.META.get("HTTP_SEC_FETCH_SITE")
    return origin == f"{request.scheme}://{request.get_host()}" and site in (None, "same-origin")


def _session(request):
    """The session key, or None when the page's session has ended."""
    s = request.session
    if s.session_key and s.exists(s.session_key):
        return s.session_key
    if request.COOKIES.get(settings.SESSION_COOKIE_NAME) or request.user.is_authenticated:
        return None  # a session this page had is gone: signed out
    s.save()
    return s.session_key


def _body(request):
    if len(request.body) > MAX_BODY:
        raise ValueError("too large")
    body = json.loads(request.body or b"{}")
    if not isinstance(body, dict) or "value" not in body:
        raise ValueError("not a ticket request")
    app_id = body.get("app_id")
    if not isinstance(app_id, str) or not app_id or len(app_id) > 64:
        raise ValueError("app_id")
    return (app_id, ap._name("appliance key", body.get("key"), ap._KEY_RE),
            ap._name("control", body.get("control")), body["value"], ap._id("request_id", body.get("request_id")))


@csrf_exempt  # checked below, so that a failure answers in the seam's words
def page(request):
    from appliances.control import access
    from appliances.control.common import contract_of
    from appliances.models import Appliance
    from hub import guest_access

    from .models import AppInstall

    if request.method != "POST":
        return _no("method_not_allowed", 405)
    if not _csrf_ok(request):
        return _no("csrf_failed", 403)
    if not _same_origin(request):
        return _no("bad_origin", 403)
    sk = _session(request)
    if not sk:
        return _no("not_signed_in", 401)
    who = guest_access.principal_for(request.user, sk)
    try:
        app_id, key, control, value, request_id = _body(request)
    except (ValueError, TypeError):
        return _no("bad_request", 400)
    install = AppInstall.objects.filter(app_id=app_id, enabled=True).first()
    if install is None or not guest_access.allowed(app_id, who):
        return _no("unknown_app", 404)
    appliance = Appliance.objects.filter(key=key, remove_requested_at__isnull=True).first()
    shares = access.shared_list()
    if (appliance is None or not access.visible(install, access.CONTROL, appliance, shares=shares, control=control)
            or (not who.admin and not access.guest_target(appliance, shares))):
        return _no("not_granted", 403)
    contract = contract_of(appliance)
    if contract is None:
        return _no("not_granted", 403)  # a type this hub doesn't know can't be commanded
    ctl = (contract.controls or {}).get(control)
    if ctl is None:
        return _no("unknown_control", 404)
    try:
        value = contracts.check_command(contract, control, value)
    except contracts.CommandError:
        return _no("invalid_value", 400)
    if ctl.confirm == "screen":
        return _no("needs_screen", 409)
    if not limiter.allow(f"session:{sk}", OP):
        return _no("rate_limited", 429, retry_after=limiter.retry_after(f"session:{sk}", OP))
    ticket = tickets.mint_page(app_id=install.app_id, install_pk=install.pk, generation=install.generation,
                               session_key=sk, user_id=who.user_id if who.admin else None,
                               principal_class="admin" if who.admin else "guest", key=key, control=control,
                               value=value, request_id=request_id)
    resp = JsonResponse({"ok": True, "ticket": ticket, "expires_in": tickets.TTL})
    resp["Cache-Control"] = "no-store"
    return resp
