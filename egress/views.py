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

from . import notices

NOT_SAVED = "Not saved. {domain} still needs a look; try again."
UNDO_EXPIRED = "Too late to undo. Marked fine stays; it shows on the card."


def _back(app_id):
    return redirect(reverse("hub_settings_app_manage", args=[app_id]) + "?show=talks-to#talks-to")


def _json(ok, status=200, **fields):
    from django.http import JsonResponse

    return JsonResponse({"ok": ok, **fields}, status=status)


def _known(app_id):
    return AppInstall.objects.filter(app_id=app_id, runtime=AppInstall.CONTAINER).exists()


@staff_page
@require_POST
def fine(request, app_id):
    domain = request.POST.get("domain", "")[:253]
    if not _known(app_id) or not domain:
        if wants_json(request):
            return _json(False, 404, message=NOT_SAVED.format(domain=domain or "This name"))
        messages.error(request, NOT_SAVED.format(domain=domain or "This name"))
        return _back(app_id)
    token = notices.looks_fine(app_id, domain, request.user)
    if wants_json(request):
        if token is None:
            return _json(False, 409, message=NOT_SAVED.format(domain=domain))
        return _json(True, undo=token, message=f"{domain} marked as fine.")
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
        return _json(bool(ok), 200 if ok else 409, message="" if ok else UNDO_EXPIRED)
    if not ok:
        messages.error(request, UNDO_EXPIRED)
    return _back(app_id)
