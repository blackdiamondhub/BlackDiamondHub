"""Settings -> What guests see (#469): which apps guests can use.

The list itself lives in ``hub.guest_access``; this page, the install
screen's switch and each app's settings card only edit it through there.
"""
from django.http import HttpResponseBadRequest
from django.urls import reverse

from hub import guest_access
from hub.modes import tiles_for_mode
from hub.plugins import GUEST

from .assistant_switch import VOICE_APP
from .views import _render, saved_redirect, staff_page

CONFLICT = "Changed somewhere else. Reload to see the latest."
NOT_ELIGIBLE = "{name} has nothing for guests, so it can't be shared."


def _hooks(manifest):
    hooks = manifest.get("hooks") or ()
    return {h for h in hooks if isinstance(h, str)} if isinstance(hooks, list) else set()


def describe(install):
    """What the Settings pages show for one install: its name, icon, whether
    it can be shared and what guests get from it."""
    from broker import remote

    app_id, manifest = install.app_id, install.manifest if isinstance(install.manifest, dict) else {}
    try:
        tiles = remote._tiles(app_id, manifest) if manifest else ()
    except Exception:
        tiles = ()
    label = tiles[0].title if tiles else str(manifest.get("name") or app_id.replace("_", " ").title())
    icon = tiles[0].icon if tiles else ""
    hooks = _hooks(manifest)
    parts = []
    if any(GUEST in t.modes for t in tiles):
        parts.append("Tile")
    if "shortcuts" in hooks:
        parts.append("Quick actions")
    if "tools" in hooks and manifest.get("assistant", True) is not False:
        parts.append("Voice")
    if manifest.get("saver_sources"):
        parts.append("Screensaver")
    if "alerts" in (install.granted_permissions or ()):
        parts.append("Pop-ups")
    return {
        "id": app_id, "label": label, "img": icon, "enabled": install.enabled,
        "eligible": install.is_container and guest_access.eligible_manifest(app_id, manifest),
        "parts": parts, "stay": "stay" in hooks, "popups": "Pop-ups" in parts,
        "connector": manifest.get("kind") == "connector",
    }


def _layout_order():
    """App ids in Home layout order (the order of their first tile)."""
    order = {}
    for _key, _title, tiles in tiles_for_mode(None, include_empty=True):
        for tile in tiles:
            app_id = str(tile.get("id") or "").split(":", 1)[0]
            order.setdefault(app_id, len(order))
    return order


def rows(shared=None):
    """``(shareable, locked)``: the catalog apps that can be shown to guests, in
    Home layout order (apps it doesn't place last, by name), and the ones that
    always need sign-in. Connectors and the voice app aren't listed at all."""
    from broker.models import AppInstall

    shared = set(guest_access.saved()[0] if shared is None else shared)
    order = _layout_order()
    shareable, locked = [], []
    for install in AppInstall.objects.filter(runtime=AppInstall.CONTAINER):
        row = describe(install)
        if row["connector"] or row["id"] == VOICE_APP:
            continue
        row["shared"] = row["id"] in shared
        (shareable if row["eligible"] else locked).append(row)
    last = len(order)
    shareable.sort(key=lambda r: (order.get(r["id"], last), r["label"].lower()))
    locked.sort(key=lambda r: r["label"].lower())
    return shareable, locked


def _page(request, *, error="", status=200, posted=None):
    apps, revision, row = guest_access.saved()
    shareable, locked = rows(apps)
    if posted is not None:
        for r in shareable:
            r["shared"] = r["id"] in posted
    # What guests see now: a disabled app counts as neither (UX 3).
    shown = sum(1 for r in shareable if r["shared"] and r["enabled"])
    disabled = sum(1 for r in shareable if not r["enabled"])
    return _render(request, "hub_settings/guests.html", "guests", apps=shareable, locked=locked,
                   revision=revision, shown=shown, hidden=len(shareable) - shown - disabled, disabled=disabled,
                   only=guests_only_get(),
                   upgraded=bool(row and row.updated_by == "migration"), error=error,
                   just_saved=request.GET.get("saved") == "1", status=status)


def guests_only_get():
    """What a guest's home shows with nothing shared: the lodge card when an
    app provides one, else the welcome message (UX 9)."""
    from hub.modes import plugins

    return "the lodge card" if any(s.card for s in plugins()) else "a welcome message"


@staff_page
def guests(request):
    if request.method != "POST":
        return _page(request)
    try:
        expected = int(request.POST.get("revision", ""))
    except ValueError:
        return HttpResponseBadRequest("bad revision")
    wanted = set(request.POST.getlist("show"))
    by = request.user.get_username()
    try:
        guest_access.save_all(wanted, expected_revision=expected, by=by)
    except guest_access.Conflict:
        return _page(request, error=CONFLICT, status=409, posted=wanted)
    except guest_access.NotEligible as exc:
        return _page(request, error=NOT_ELIGIBLE.format(name=exc.args[0]), status=400, posted=wanted)
    return saved_redirect(request, f"{reverse('hub_settings_guests')}?saved=1")


def save_app_switch(request, app_id):
    """The app settings card's switch (posted with that page's own Save):
    True when it changed something. Raises NotEligible."""
    if request.POST.get("guests_card") != "1":
        return False
    return guest_access.share(app_id, request.POST.get("guests") == "on",
                              by=request.user.get_username(), why="from the app's settings")


def card(app_id):
    """The GUESTS card for ``app_id``'s settings page, or None for apps the hub
    runs itself (always available) and the voice app."""
    from broker.models import AppInstall

    install = AppInstall.objects.filter(app_id=app_id, runtime=AppInstall.CONTAINER).first()
    if install is None or app_id == VOICE_APP:
        return None
    row = describe(install)
    if row["connector"]:
        return None
    row["shared"] = app_id in guest_access.saved()[0]
    return row
