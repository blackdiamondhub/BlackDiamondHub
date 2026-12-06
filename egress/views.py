"""The Talks to card's two actions: Looks fine and its Undo (admin only).

Both answer JSON to the page's fetch and redirect a plain form post back to
the card, so they work without JavaScript.
"""
from django.contrib import messages
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import require_POST

from broker.models import AppInstall
from hub_settings.views import staff_page, wants_json

from . import notices, report

NOT_SAVED = "Not saved. {domain} still needs a look; try again."
UNDO_EXPIRED = "Too late to undo. Marked fine stays; it shows on the card."


def _back(app_id):
    return redirect(reverse("hub_settings_app_manage", args=[app_id]) + "?show=talks-to#talks-to")


def _json(ok, status=200, **fields):
    from django.http import JsonResponse

    return JsonResponse({"ok": ok, **fields}, status=status)


def _check(app_id):
    """The top-of-page note after a change, so the page updates it in place."""
    from hub_settings.apps_views import _app_name

    record = AppInstall.objects.filter(app_id=app_id).first()
    name = _app_name(record) if record is not None else app_id
    return report.check_summary(app_id, name)


def _known(app_id):
    return AppInstall.objects.filter(app_id=app_id, runtime=AppInstall.CONTAINER).exists()


@staff_page
@require_POST
def fine(request, app_id):
    """Looks fine for a domain row, or (``local=1`` with ``host``) for a name
    that pointed to the local network: that acknowledges only its own notice."""
    local = request.POST.get("local") == "1"
    domain = request.POST.get("host" if local else "domain", "")[:253]
    if not _known(app_id) or not domain:
        if wants_json(request):
            return _json(False, 404, message=NOT_SAVED.format(domain=domain or "This name"))
        messages.error(request, NOT_SAVED.format(domain=domain or "This name"))
        return _back(app_id)
    if local:
        token = notices.looks_fine_local(app_id, domain, request.user)
    else:
        token = notices.looks_fine(app_id, domain, request.user)
    if wants_json(request):
        if token is None:
            return _json(False, 409, message=NOT_SAVED.format(domain=domain))
        return _json(True, undo=token, message=f"{domain} marked as fine.", **_check(app_id))
    if token is None:
        messages.error(request, NOT_SAVED.format(domain=domain))
    else:
        messages.success(request, f"{domain} marked as fine.")
    return _back(app_id)


@staff_page
@require_POST
def undo(request, app_id):
    ok = _known(app_id) and notices.undo(app_id, request.POST.get("undo", "")[:4096])
    if wants_json(request):
        extra = _check(app_id) if ok else {}
        return _json(bool(ok), 200 if ok else 409, message="" if ok else UNDO_EXPIRED, **extra)
    if not ok:
        messages.error(request, UNDO_EXPIRED)
    return _back(app_id)


REPORTS_ON = "Connection reports are on."
REPORTS_OFF = "Connection reports are off. What's already listed stays for 90 days."


@staff_page
@require_POST
def reporting(request):
    """The hub-wide on/off switch (Settings > Apps, admin only; no MCP tool).

    It takes the same row lock as ingest, so a switch never lands half-way
    through a report, and clears the Apps-list marks at once."""
    from django.core.cache import cache
    from django.db import transaction
    from django.utils import timezone

    from .models import EgressState

    on = request.POST.get("on") == "1"
    with transaction.atomic():
        st = EgressState.locked()
        if st.reporting != on:
            st.reporting, st.reporting_changed = on, timezone.now()
            st.reporting_by = (request.user.get_username() or "")[:150]
            st.save(update_fields=["reporting", "reporting_changed", "reporting_by"])
    cache.delete("egress:marked")
    text = REPORTS_ON if on else REPORTS_OFF
    if wants_json(request):
        return _json(True, on=on, message=text)
    messages.success(request, text, extra_tags="reports")
    return redirect(reverse("hub_settings_apps") + "#connection-reports")
