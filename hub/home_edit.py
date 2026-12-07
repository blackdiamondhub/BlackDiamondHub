"""Editing the home screen in place: press and hold a tile (admins only).

The layout is the one hub-wide ``AppSetting hub/home_layout`` that Settings →
Home layout also edits; both write through :mod:`hub.layout_store` against a
revision, so neither silently overwrites the other.

A save posts the tiles the editor's page showed, section by section:
``{"rev", "known", "groups": [{"key", "title", "tiles": [{"id", "size"}]}]}``.
``known`` is the signed set of tile ids the page was rendered with. The server
checks it in this order:

1. shape: types, sizes, no repeats, size limits (else 400 ``bad_shape``);
2. every posted id was on the page (else 400 ``unknown_tile``);
3. posted ids that are no longer installed are dropped (listed in ``removed``);
4. every tile on the page that is still installed is posted exactly once (else
   400 ``missing_tile``); a known tile the page lists in ``undrawn`` (it
   didn't draw it, like the lodge card with nothing to show) may be left out:
   it keeps its stored place, or goes back to its default section if that
   section is gone;
5. tiles installed since the page was rendered aren't posted; they keep their
   default place (listed in ``added``);
6. the sections keep the rules in :mod:`hub.sections`, which Settings → Home
   layout checks too: built-ins all there, at most 12 (an older layout past
   that keeps its sections but can't add one), names non-blank, short
   and unique (else 400 ``sections`` with the rule broken as ``reason`` and a
   message as ``detail``). Sections may be renamed, added and removed; the
   page moves a removed section's tiles out first (step 4), and tiles it
   couldn't see go back to their default section.

Tiles the editor can't see (another mode's) keep their stored place in the
section with the same key. Success and 409 both answer with the new ``rev``, a
fresh ``known`` and the canonical ``layout`` the page should show.
"""
import json
import logging

from django.core import signing
from django.http import JsonResponse
from django.urls import NoReverseMatch, reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import layout_store, sections
from .modes import SIZES, _catalog, layout_groups, plugins, tiles_for_mode
from .plugins import ADMIN

log = logging.getLogger(__name__)

MAX_BODY = 64 * 1024
MAX_TILES = 300
MAX_ID = 200
MAX_POSTED_GROUPS = 50  # a shape limit; hub.sections allows far fewer
KNOWN_SALT = "hub.home_edit.known"


class Invalid(Exception):
    def __init__(self, code, detail="", **extra):
        self.code, self.detail, self.extra = code, detail, extra
        super().__init__(f"{code}: {detail}")


def can_edit(user):
    return bool(user.is_authenticated and user.is_active and user.is_staff)


def _not_staff(request):
    # signed_in: a page whose session ended says "Sign in again." (hub/reply.js), not "try again".
    return JsonResponse({"code": "not_staff", "signed_in": request.user.is_authenticated}, status=403)


def visible_ids():
    """Tile ids the home screen shows an admin right now."""
    return {t["id"] for items in _catalog(ADMIN).values() for t in items}


def _all_ids():
    return {t["id"] for items in _catalog(None).values() for t in items}


def model(value):
    """The layout as the editor's page shows it: every group, the admin's tiles."""
    return {"groups": [
        {"key": key, "title": title, "tiles": [{"id": t["id"], "size": t["size"]} for t in tiles]}
        for key, title, tiles in tiles_for_mode(ADMIN, include_empty=True, layout=value or {})
    ]}


def sign_known(ids):
    return signing.dumps(sorted(ids), salt=KNOWN_SALT, compress=True)


def _load_known(token):
    try:
        ids = signing.loads(token, salt=KNOWN_SALT)
    except (signing.BadSignature, TypeError):
        raise Invalid("bad_known") from None
    if not isinstance(ids, list):
        raise Invalid("bad_known")
    return set(ids)


def _state(value, rev, **extra):
    return {"rev": rev, "known": sign_known(visible_ids()), "layout": model(value), **extra}


def _parse(body):
    """Step 1: the shape of a posted save."""
    if not isinstance(body, dict):
        raise Invalid("bad_shape", "not an object")
    rev, known, groups = body.get("rev"), body.get("known"), body.get("groups")
    if not isinstance(rev, str) or not isinstance(known, str):
        raise Invalid("bad_shape", "rev and known are required")
    if not isinstance(groups, list) or not 0 < len(groups) <= MAX_POSTED_GROUPS:
        raise Invalid("bad_shape", "groups")
    out, seen, total = [], set(), 0
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("key"), str):
            raise Invalid("bad_shape", "group")
        title = group.get("title")
        if title is not None and not isinstance(title, str):
            raise Invalid("bad_shape", "title")
        tiles = group.get("tiles")
        if not isinstance(tiles, list):
            raise Invalid("bad_shape", "tiles")
        total += len(tiles)
        if total > MAX_TILES:
            raise Invalid("bad_shape", "too many tiles")
        entries = []
        for tile in tiles:
            if not isinstance(tile, dict):
                raise Invalid("bad_shape", "tile")
            tile_id, size = tile.get("id"), tile.get("size")
            if not isinstance(tile_id, str) or not tile_id or len(tile_id) > MAX_ID:
                raise Invalid("bad_shape", "tile id")
            if size not in SIZES:
                raise Invalid("bad_shape", f"size {size!r}")
            if tile_id in seen:
                raise Invalid("bad_shape", f"{tile_id} twice")
            seen.add(tile_id)
            entries.append({"id": tile_id, "size": size})
        out.append({"key": group["key"], "title": title, "tiles": entries})
    undrawn = body.get("undrawn", [])
    if not isinstance(undrawn, list) or len(undrawn) > MAX_TILES or not all(
            isinstance(i, str) and 0 < len(i) <= MAX_ID for i in undrawn):
        raise Invalid("bad_shape", "undrawn")
    return rev, known, out, set(undrawn)


def build(groups, known, stored, undrawn=()):
    """Steps 2-6: the layout value to save from posted ``groups``, given ``stored``.

    ``undrawn`` are the known tiles the page didn't draw (the lodge card
    without a card to show): one it didn't post isn't missing, it keeps its
    stored place or goes back to its default section.

    Returns ``(value, removed, added)``; raises :class:`Invalid`.
    """
    posted = [t["id"] for g in groups for t in g["tiles"]]
    unknown = sorted(set(posted) - known)
    if unknown:
        raise Invalid("unknown_tile", ", ".join(unknown))
    installed = visible_ids()
    removed = sorted(p for p in posted if p not in installed)
    missing = sorted((known & installed) - set(posted) - set(undrawn))
    if missing:
        raise Invalid("missing_tile", ", ".join(missing))
    added = sorted(installed - known)
    stored_groups = layout_groups(stored or {})
    by_key = {g["key"]: g for g in stored_groups}
    # A section posted without a name (an older page) keeps the stored one.
    named = [{"key": g["key"], "title": g["title"] if g["title"] is not None
              else by_key.get(g["key"], {}).get("title")} for g in groups]
    try:
        titles = sections.check(named, stored_keys=by_key)
    except sections.SectionError as exc:
        if exc.code == "shape":
            raise Invalid("bad_shape", "section key") from None
        raise Invalid("sections", exc.message, reason=exc.code) from None
    out = [{"key": mine["key"], "title": title, "tiles": [t for t in mine["tiles"] if t["id"] in installed]}
           for mine, title in zip(groups, titles)]
    # Tiles this page didn't post (another mode's, one it didn't draw, or saved
    # elsewhere since) keep their stored place in the section with the same key.
    sections.keep_unposted(out, stored_groups, _all_ids() - (set(posted) - set(removed)))
    return {"groups": out}, removed, added


def _body(request):
    if len(request.body or b"") > MAX_BODY:
        raise Invalid("too_big")
    try:
        return json.loads(request.body or b"null")
    except ValueError:
        raise Invalid("bad_json") from None


@never_cache
@require_http_methods(["GET", "POST"])
def layout_api(request):
    """GET: the current layout. POST: save a layout made on the home screen."""
    if not can_edit(request.user):
        return _not_staff(request)
    if request.method == "GET":
        value, rev = layout_store.read()
        return JsonResponse(_state(value, rev))
    try:
        rev, known_token, groups, undrawn = _parse(_body(request))
        known = _load_known(known_token)
        result = {}

        def value(current):
            # Under the layout lock: build from what is stored now.
            out, result["removed"], result["added"] = build(groups, known, current, known & undrawn)
            result["value"] = out
            return out

        new_rev = layout_store.write(rev, value, request.user)
    except Invalid as exc:
        return JsonResponse({"code": exc.code, "detail": exc.detail, **exc.extra}, status=400)
    except layout_store.Conflict as exc:
        return JsonResponse({"code": "conflict", **_state(exc.value, exc.rev, removed=[], added=[])}, status=409)
    return JsonResponse(_state(result["value"], new_rev, removed=result["removed"], added=result["added"]))


@never_cache
@require_http_methods(["GET", "POST"])
def uninstall_api(request, app_id):
    """GET: whether the app is busy. POST: uninstall it with its data, like Settings → Apps."""
    if not can_edit(request.user):
        return _not_staff(request)
    from broker import jobs, leases, services, supervisor
    from broker.models import AppInstall
    from hub_settings.apps_views import uninstall_app

    if not AppInstall.objects.filter(app_id=app_id, runtime=AppInstall.CONTAINER).exists():
        return JsonResponse({"code": "not_installed"}, status=404)
    if request.method == "GET":
        return JsonResponse({"busy": bool(jobs.running(app_id)) or leases.busy(app_id)})
    try:
        # The hold menu keeps a connector's appliances (they show "No connector"): removing them is a
        # separate choice on Settings → Apps → Manage, which sends the list it showed.
        result = uninstall_app(app_id, purge=True)
    except services.Busy:
        return JsonResponse({"code": "busy"}, status=409)
    except services.NotEligible:  # removed or changed while we waited for its lease
        return JsonResponse({"code": "not_installed"}, status=404)
    except (services.ServiceError, supervisor.SupervisorError) as exc:
        log.warning("home: couldn't uninstall %s: %s", app_id, exc)
        return JsonResponse({"code": "failed", "detail": str(exc)[:300]}, status=502)
    purged = bool(result.get("purged_data"))
    reply = {"ok": True, "purged_data": purged}
    # Data that stayed is pointed at Settings → Apps → Leftover data only when that card lists it now.
    if not purged and services.leftover_row(app_id) is not None:
        reply["leftover_url"] = reverse("hub_settings_apps") + "#leftover-data"
    return JsonResponse(reply)


def page_context(request, value, rev):
    """What the home page needs to offer editing, or None for anyone but an admin."""
    if not can_edit(request.user):
        return None
    from broker.models import AppInstall
    from hub.quick import app_label

    containers = {r.app_id: r for r in AppInstall.objects.filter(runtime=AppInstall.CONTAINER)}
    apps = {}
    for spec in plugins():
        if not spec.tiles:
            continue
        settings_url = _settings_url(spec)
        record = containers.get(spec.id)
        apps[spec.id] = {
            "name": app_label(spec),
            "settings_url": settings_url,
            "quick_url": reverse("hub_settings_quick") if spec.shortcuts else "",
            "uninstall": record is not None,
            "manage_url": _manage_url(spec.id) if record is not None else "",
            "read_by": _read_by(record) if record is not None else [],
        }
    return {"rev": rev, "known": sign_known(visible_ids()), "layout": model(value), "apps": apps,
            "builtin": list(sections.BUILTIN), "max_sections": sections.MAX_SECTIONS,
            "max_name": sections.MAX_NAME,
            "save_url": reverse("hub_home_layout"),
            "uninstall_url": reverse("hub_home_uninstall", args=["__app__"]),
            "status_url": reverse("hub_status")}


def _settings_url(spec):
    from hub_settings.views import _settings_url as url

    try:
        return url(spec)
    except NoReverseMatch:
        return ""


def _manage_url(app_id):
    return reverse("hub_settings_app_manage", args=[app_id])


def _read_by(record):
    from hub_settings.apps_views import _read_by as read_by

    try:
        return [line["text"] for line in read_by(record)]
    except Exception:  # noqa: BLE001 - the panel still works without these lines
        log.exception("home: couldn't list who reads %s", record.app_id)
        return []
