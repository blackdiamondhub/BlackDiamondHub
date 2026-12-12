import json
from contextlib import contextmanager
from functools import lru_cache
from importlib.metadata import packages_distributions, version
from zoneinfo import available_timezones

import requests
from django.contrib.auth.decorators import user_passes_test
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.urls import NoReverseMatch, reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables

from hub import quick, status
from hub.modes import (
    MAX_GROUPS, MAX_TITLE, SIZES, plugins, tiles_for_mode,
)
from bdh_sdk import units
from bdh_sdk.location import location as hub_location
from bdh_sdk.plugins import BOOL, MULTI, SECRET, TEXT
from bdh_sdk.settings import clean_text

from . import assistant_switch, site_facts, store, vault
from .models import AppSetting


def _is_staff(user):
    return user.is_active and user.is_staff


staff_page = user_passes_test(_is_staff)


def saved_redirect(request, default):
    """After a successful save, go where "Save & leave" asked (a local path in
    POST _next) or back to `default`."""
    target = request.POST.get("_next", "")
    if (target.startswith("/") and not target.startswith(("//", "/\\"))
            and url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()})):
        return redirect(target)
    return redirect(default)


def wants_json(request):
    """A hold button posting with fetch asks for JSON so it can show the result
    on the button; a plain form post still gets a redirect."""
    return "application/json" in request.headers.get("Accept", "")


_label = quick.app_label


def _icon(spec):
    from broker.names import app_icon

    return app_icon(spec.id, spec=spec)


@lru_cache(maxsize=1)
def _distributions():
    return packages_distributions()


def _version(spec):
    if getattr(spec, "remote", False):
        return spec.version
    module = spec.app.split(".")[0]
    for dist in _distributions().get(module, ()):
        try:
            return version(dist)
        except Exception:
            pass
    return ""


# Built-in apps whose settings have their own page instead of the generic form.
CUSTOM_PAGES = {"display": ("Display", "fa-tv", "display_settings")}


def _custom_url(app_id):
    page = CUSTOM_PAGES.get(app_id)
    if page and any(s.id == app_id for s in plugins()):
        return reverse(page[2])
    return ""


def _has_settings(spec):
    return bool(spec.settings or spec.settings_pages)


def _settings_url(spec):
    if not _has_settings(spec):
        return ""
    return _custom_url(spec.id) or reverse("hub_settings_app", args=[spec.id])


def _connections_marked():
    """Whether any app has something to check in Talks to (the Apps nav's amber icon). Cached 30 s."""
    from django.core.cache import cache

    marked = cache.get("egress:marked")
    if marked is None:
        try:
            from egress import notices

            marked = bool(notices.marked_apps())
        except Exception:  # noqa: BLE001 - never break the Settings nav
            marked = False
        cache.set("egress:marked", marked, 30)
    return marked


def _lodge_sections():
    custom = [
        {"id": app_id, "label": label, "icon": icon, "url": _custom_url(app_id)}
        for app_id, (label, icon, _name) in CUSTOM_PAGES.items() if _custom_url(app_id)
    ]
    return [
        {"id": "location", "label": "General", "icon": "fa-gear", "url": reverse("hub_settings_location")},
    ] + custom + [
        {"id": "wallscreens", "label": "Wall screens", "icon": "fa-desktop",
         "url": reverse("hub_settings_wallscreens")},
        {"id": "home", "label": "Home layout", "icon": "fa-table-cells-large", "url": reverse("hub_settings_home")},
        {"id": "quick", "label": "Quick actions", "icon": "fa-bolt", "url": reverse("hub_settings_quick")},
        {"id": "ha", "label": "Home Assistant", "icon": "fa-home", "url": reverse("hub_settings_ha")},
        {"id": "speech", "label": "Speech", "icon": "fa-volume-up", "url": reverse("hub_settings_speech")},
        {"id": "phone", "label": "Phone notifications", "icon": "fa-mobile-screen-button",
         "url": reverse("hub_settings_phone")},
    ] + ([
        {"id": "assistant", "label": "Voice assistant", "icon": "fa-microphone",
         "url": reverse("hub_settings_assistant")},
    ] if assistant_switch.installed() else []) + [
        {"id": "prefs", "label": "Preferences", "icon": "fa-heart", "url": reverse("hub_settings_prefs")},
        {"id": "apps", "label": "Apps", "icon": "fa-puzzle-piece", "url": reverse("hub_settings_apps"),
         "count": len(plugins()), "warn": _connections_marked()},
        {"id": "guests", "label": "What guests see", "icon": "fa-eye", "url": reverse("hub_settings_guests")},
        {"id": "connectors", "label": "Connectors", "icon": "fa-plug", "url": reverse("appliances_connectors")},
        {"id": "occupancy", "label": "Away & home", "icon": "fa-suitcase-rolling",
         "url": reverse("hub_settings_occupancy")},
        {"id": "push", "label": "Push internals", "icon": "fa-broadcast-tower",
         "url": reverse("hub_settings_push")},
        {"id": "mcp", "label": "MCP access", "icon": "fa-key", "url": reverse("hub_settings_mcp")},
    ]


def _app_sections():
    return [
        {"id": spec.id, "label": _label(spec), "img": _icon(spec),
         "url": reverse("hub_settings_app", args=[spec.id])}
        for spec in plugins() if _has_settings(spec) and spec.id not in CUSTOM_PAGES
    ]


def _pages(spec):
    """Links to the app's own settings pages; ones that don't resolve are skipped."""
    pages = []
    for page in spec.settings_pages:
        url = getattr(page, "url", None)
        if not url:
            try:
                url = reverse(page.url_name)
            except NoReverseMatch:
                continue
        pages.append({"title": page.title, "subtitle": page.subtitle, "icon": page.icon, "url": url})
    return pages


def _render(request, template, active, **context):
    context.update(lodge_sections=_lodge_sections(), app_sections=_app_sections(), active=active)
    return render(request, template, context, status=context.pop("status", 200))


@staff_page
def index(request):
    # Apps has its own entry in the admin menu, so Settings opens on General.
    return redirect("hub_settings_location")


@staff_page
def push_stats(request):
    from broker import push

    if request.method == "POST":
        try:
            conn_id = int(request.POST.get("conn", ""))
        except ValueError:
            return JsonResponse({"ok": False}, status=400)
        action = request.POST.get("action")
        if action == "resync":
            ok = push.force_resync(conn_id)
        elif action == "disconnect":
            ok = push.disconnect(conn_id)
        else:
            return JsonResponse({"ok": False}, status=400)
        return JsonResponse({"ok": ok})
    if request.GET.get("live"):
        return JsonResponse(push.stats())
    return _render(request, "hub_settings/push.html", "push", stats=push.stats())


@staff_page
def occupancy_page(request):
    """Apps that take part in away/preparing/home, where each one is, and the
    requests the hub passed on to them."""
    from broker.models import AuditEntry
    from hub import occupancy

    rows = occupancy.status()
    if request.GET.get("live"):
        return JsonResponse({"participants": rows})
    recent = AuditEntry.objects.filter(op="occupancy.request").order_by("-id")[:20]
    return _render(request, "hub_settings/occupancy.html", "occupancy", participants=rows, recent=recent)


SHOWN_SALT = "hub_settings.home_layout.shown"


def _sign_shown(sections):
    """The signed ids of the tiles the Settings form shows (posted back as ``shown``)."""
    from django.core import signing

    return signing.dumps(sorted({t["id"] for _key, _title, tiles in sections for t in tiles}),
                         salt=SHOWN_SALT, compress=True)


def _load_shown(token):
    """The tile ids a posted ``shown`` names; None when the form sent none (an older page)."""
    from django.core import signing

    from hub.sections import SectionError

    if token is None:
        return None
    try:
        ids = signing.loads(token, salt=SHOWN_SALT)
    except signing.BadSignature:
        ids = None
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise SectionError("shape", "That layout couldn't be saved. Try again.")
    return set(ids)


def _parse_layout(raw, sections, stored=None, shown=None):
    """Validate a posted ``{"groups": [...]}`` layout and return the value to save.

    Raises :class:`hub.sections.SectionError`: the sections must keep the
    rules in :mod:`hub.sections` (shared with the home screen editor), and
    every tile entry needs an id and a size that are strings (anything else
    is malformed, never a 500). Tiles that don't exist (or appear twice) and
    unknown sizes are dropped.

    ``shown`` is the set of tiles the form showed (None if it didn't say).
    A tile it showed and posted goes where it was posted, at the posted size,
    whatever sections were removed; one it showed but didn't post is refused,
    as the home screen refuses a drawn tile left out (``missing_tile``): the
    form moves a removed section's tiles to its neighbour before it posts.
    Only known tiles the form didn't show (installed since it was drawn) keep
    their place and size in ``stored``, or go to their default section if
    that section was removed (:func:`hub.sections.keep_unposted`, as on the
    home screen).
    """
    from hub import sections as rules
    from hub.modes import layout_groups

    malformed = rules.SectionError("shape", "That layout couldn't be saved. Try again.")
    try:
        posted = json.loads(raw)
    except ValueError:
        raise malformed from None
    groups = posted.get("groups") if isinstance(posted, dict) else None
    if not isinstance(groups, list):
        raise malformed
    stored_groups = layout_groups(stored or {})
    try:
        titles = rules.check(groups, stored_keys={g["key"] for g in stored_groups})
    except rules.SectionError as exc:
        raise malformed if exc.code == "shape" else exc from None
    known = {t["id"] for _key, _title, tiles in sections for t in tiles}
    layout, seen = [], set()
    for group, title in zip(groups, titles):
        tiles = group.get("tiles")
        if not isinstance(tiles, list):
            raise malformed
        entries = []
        for entry in tiles:
            if not isinstance(entry, dict):
                raise malformed
            tile_id, size = entry.get("id"), entry.get("size")
            if not isinstance(tile_id, str) or not isinstance(size, str):
                raise malformed
            if tile_id in known and tile_id not in seen and size in SIZES:
                entries.append({"id": tile_id, "size": size})
                seen.add(tile_id)
        layout.append({"key": group["key"], "title": title, "tiles": entries})
    if shown is not None and (known & shown) - seen:
        raise malformed
    return {"groups": rules.keep_unposted(layout, stored_groups, known - seen)}


def _layout_page(request, sections, rev, customised, **extra):
    from hub.sections import BUILTIN

    return _render(request, "hub_settings/home_layout.html", "home", sections=sections, rev=rev,
                   shown=_sign_shown(sections), customised=customised, builtin=BUILTIN,
                   max_title=MAX_TITLE, max_groups=MAX_GROUPS, **extra)


@staff_page
def home_layout(request):
    from hub import layout_store
    from hub.sections import SectionError

    value, rev = layout_store.read()
    sections = tiles_for_mode(None, include_empty=True, layout=value or {})
    if request.method == "POST":
        base = request.POST.get("rev", "")
        reset = bool(request.POST.get("_use_default"))
        if reset:
            new = layout_store.RESET
        else:
            try:
                new = _parse_layout(request.POST.get("layout", ""), sections, value,
                                    _load_shown(request.POST.get("shown")))
            except SectionError as exc:
                return _layout_page(request, sections, rev, value is not None, has_errors=True,
                                    error=exc.message, status=400)
        try:
            layout_store.write(base, new, request.user)
        except layout_store.Conflict as exc:
            # Someone saved meanwhile (here or on the home screen): show theirs, keep nothing of ours.
            return _layout_page(request, tiles_for_mode(None, include_empty=True, layout=exc.value or {}),
                                exc.rev, exc.value is not None, conflict="reset" if reset else "save", status=409)
        if reset:
            return redirect(f"{request.path}?saved=1")
        return saved_redirect(request, f"{request.path}?saved=1")
    return _layout_page(request, sections, rev, value is not None, just_saved=request.GET.get("saved") == "1")


def _quick_apps(prefs):
    """Apps with quick actions, in bar order, with their buttons and allowed modes."""
    found = status.all_shortcuts()
    specs = {s.id: s for s in plugins() if s.id in found}
    labels = {app_id: _label(spec) for app_id, spec in specs.items()}
    pinned = set(prefs["pinned"])
    from hub import guest_access

    # Guests never get an app's buttons while the app is hidden from them; its
    # Guest box keeps its saved value but can't be changed here (#469).
    for_guests = set(guest_access.saved()[0]) | guest_access.local_ids()
    apps = []
    for app_id in sorted(specs, key=quick.app_rank(prefs, labels)):
        buttons = sorted(found[app_id], key=lambda sc: (sc["order"], sc["title"]))
        offered = {m for sc in buttons for m in sc["modes"]}
        hidden = app_id not in for_guests
        apps.append({
            "id": app_id, "label": labels[app_id], "img": _icon(specs[app_id]),
            # "shown": the modes that get each button now (no Guest while hidden).
            "buttons": [{**sc, "key": f"{app_id}/{sc['id']}", "pinned": f"{app_id}/{sc['id']}" in pinned,
                         "shown": [m for m in sc["modes"] if not (hidden and m == quick.GUEST)]}
                        for sc in buttons],
            # A hidden app's Guest box shows what guests get (nothing): unchecked
            # and locked, with the saved choice kept for when it's shared again.
            "modes": [{"id": m, "label": label, "offered": m in offered,
                       "on": m in offered and quick.app_allows(prefs, app_id, m)
                       and not (hidden and m == quick.GUEST),
                       "kept": hidden and m == quick.GUEST and m in offered and quick.app_allows(prefs, app_id, m),
                       "hidden": hidden and m == quick.GUEST}
                      for m, label in quick.MODES],
            "hidden": hidden and any(m == quick.GUEST for m in offered),
        })
    return apps


def _parse_quick(raw, apps):
    """Validate posted quick-action preferences against ``apps``; None if malformed."""
    try:
        posted = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(posted, dict) or not isinstance(posted.get("grouped"), bool):
        return None
    pinned, order, modes = posted.get("pinned"), posted.get("order"), posted.get("modes")
    if not isinstance(pinned, list) or not isinstance(order, list) or not isinstance(modes, dict):
        return None
    known = {a["id"] for a in apps}
    buttons = {b["key"] for a in apps for b in a["buttons"]}
    mode_ids = [m for m, _label in quick.MODES]
    saved_modes = {}
    for app_id, allowed in modes.items():
        if app_id not in known or not isinstance(allowed, list):
            continue
        allowed = [m for m in mode_ids if m in allowed]
        offered = {m["id"] for a in apps if a["id"] == app_id for m in a["modes"] if m["offered"]}
        # Only narrowing is saved: an app allowed everywhere it offers buttons keeps defaults.
        if not offered <= set(allowed):
            saved_modes[app_id] = allowed
    return {
        "grouped": posted["grouped"],
        "pinned": list(dict.fromkeys(p for p in pinned if p in buttons)),
        "order": list(dict.fromkeys(a for a in order if a in known)),
        "modes": saved_modes,
    }


@staff_page
def quick_actions(request):
    prefs = quick.prefs()
    apps = _quick_apps(prefs)
    if request.method == "POST":
        if request.POST.get("_use_default"):
            AppSetting.objects.filter(app_id=quick.QUICK_APP, key=quick.QUICK_KEY).delete()
            return redirect(f"{request.path}?saved=1")
        value = _parse_quick(request.POST.get("quick", ""), apps)
        if value is None:
            return _render(request, "hub_settings/quick_actions.html", "quick", apps=apps, prefs=prefs,
                           has_errors=True, status=400)
        AppSetting.objects.update_or_create(
            app_id=quick.QUICK_APP, key=quick.QUICK_KEY, defaults={"value": value, "updated_by": request.user})
        return saved_redirect(request, f"{request.path}?saved=1")
    customised = AppSetting.objects.filter(app_id=quick.QUICK_APP, key=quick.QUICK_KEY).exists()
    return _render(request, "hub_settings/quick_actions.html", "quick", apps=apps, prefs=prefs,
                   customised=customised, just_saved=request.GET.get("saved") == "1")


def _spec(app_id):
    spec = next((s for s in plugins() if s.id == app_id and _has_settings(s)), None)
    if spec is None:
        raise Http404("No settings for that app")
    return spec


def _is_secret(spec, setting):
    """Declared ``type=SECRET``, or a plain setting that moved to the secret store."""
    return setting.type == SECRET or vault.is_legacy(spec.id, setting.key)


def _rows(spec, saved, posted=None, errors=None):
    rows = []
    stored = None
    facts = _ASK
    texts = 0
    for setting in spec.settings:
        if _is_secret(spec, setting):
            # Write-only: whether it's set, never the value (not even the posted one).
            # A legacy plain value not yet moved by migrate_plain_secrets counts as set.
            if stored is None:
                stored = vault.names(spec.id)
            rows.append({"s": setting, "secret": True, "value": None, "default": None, "saved": False,
                         "is_set": setting.key in stored or bool(saved.get(setting.key)),
                         "error": (errors or {}).get(setting.key, "")})
        else:
            default = store.fallback(spec.id, setting)
            if posted is not None and setting.key in posted:
                value = posted[setting.key]
            else:
                value = saved.get(setting.key, default)
            rows.append({
                "s": setting, "value": value, "default": default, "saved": setting.key in saved,
                "error": (errors or {}).get(setting.key, ""),
            })
            if setting.type == MULTI:
                rows[-1]["picks"] = _picks(setting, value)
            if setting.type == TEXT:
                # sdk/bdh/textsetting.js finds a field's counter and notes by its id in a CSS
                # selector, and a setting key may hold any character (a quote broke the page's
                # later rows), so the id is a counter, never the key. The name stays the key.
                # "hst-" can't collide with the other rows' "hs-<key>" ids.
                texts += 1
                rows[-1]["dom_id"] = f"hst-text-{texts}"
                # The counter as the page's JS will show it (cleaned, code points), also without JS.
                shown = clean_text(value if isinstance(value, str) else "")
                rows[-1]["count"] = len(shown if shown is not None else value)
        # The note goes on any row that asks, secret rows included (bdh-sdk allows the flag on every type).
        if getattr(setting, "site_facts_note", False) is True:
            if facts is _ASK:
                facts = site_facts.facts()
            rows[-1]["facts"] = facts
    return rows


_ASK = object()


def _picks(setting, value):
    """Checkbox ``(value, label, checked)`` rows, keeping picked values no longer offered."""
    picked = [str(v) for v in value or ()]
    options = [(str(v), label) for v, label in setting.options]
    offered = {v for v, _label in options}
    return [(v, label, v in picked) for v, label in options] + [
        (v, v, True) for v in picked if v not in offered
    ]


@sensitive_variables("values", "value")
def _save(request, spec, saved, values):
    for setting in spec.settings:
        key, value = setting.key, values[setting.key]
        if _is_secret(spec, setting):
            if value:  # blank = keep the current secret
                vault.set_secret(spec.id, key, value, user=request.user)
                AppSetting.objects.filter(app_id=spec.id, key=key).delete()
            continue
        if key in saved:
            if saved[key] != value:
                row = AppSetting.objects.get(app_id=spec.id, key=key)
                row.value, row.updated_by = value, request.user
                row.save()
        elif value != store.fallback(spec.id, setting):
            AppSetting.objects.create(app_id=spec.id, key=key, value=value, updated_by=request.user)


def _secret_keys(spec):
    return {s.key for s in spec.settings if _is_secret(spec, s)}


def _install_pk(app_id):
    from broker.models import AppInstall

    return AppInstall.objects.filter(app_id=app_id).values_list("pk", flat=True).first()


@contextmanager
def _still_installed(spec, install_pk):
    """The page's writes, in one transaction holding the install row it was opened for (the row lock an
    uninstall takes first): refused once that install is gone, so a save can't put an app's settings or
    secrets back after a purged uninstall (or onto a reinstall it wasn't for). An installed app's spec with no
    install row (a stale one) is refused too."""
    from django.db import transaction

    from broker.models import AppInstall

    with transaction.atomic():
        if install_pk is None:
            if getattr(spec, "remote", False):
                raise Http404(f"{spec.id} isn't installed")
        elif not list(AppInstall.objects.select_for_update().filter(pk=install_pk).values_list("pk", flat=True)):
            raise Http404(f"{spec.id} isn't installed")
        yield


@staff_page
@sensitive_post_parameters()
@sensitive_variables("values", "raw")
def app_settings(request, app_id):
    if _custom_url(app_id):
        return redirect(_custom_url(app_id))
    install_pk = _install_pk(app_id)  # the install this page is for (None: an app the hub runs itself)
    spec = _spec(app_id)
    saved = store.saved(spec.id)
    from .guests_views import card as guest_card, save_app_switch

    guests = guest_card(spec.id)

    if request.method == "POST":
        reset = request.POST.get("_use_default")
        if reset:
            with _still_installed(spec, install_pk):
                AppSetting.objects.filter(app_id=spec.id, key=reset).delete()
            return redirect(f"{request.path}?saved=1")
        clear = request.POST.get("clear_secret")
        if clear:
            if clear in _secret_keys(spec):
                with _still_installed(spec, install_pk):
                    vault.delete_secret(spec.id, clear)
                    AppSetting.objects.filter(app_id=spec.id, key=clear).delete()
            return redirect(f"{request.path}?saved=1")
        values, errors, raw = {}, {}, {}
        store_ok = None
        for setting in spec.settings:
            secret = _is_secret(spec, setting)
            if secret:
                raw[setting.key] = None
                posted = request.POST.get(setting.key, "")
                if not posted:
                    values[setting.key] = ""
                    continue
                if store_ok is None:
                    store_ok = vault.available()
                if not store_ok:
                    values[setting.key] = ""
                    errors[setting.key] = "The secret store has no key on this hub; see the README."
                    continue
            if setting.type == BOOL:
                raw[setting.key] = setting.key in request.POST
            elif setting.type == MULTI:
                raw[setting.key] = request.POST.getlist(setting.key)
                if not raw[setting.key] and request.POST.get(f"{setting.key}__unset"):
                    # Never picked and still nothing ticked: saving other settings
                    # mustn't turn "not chosen yet" into "none".
                    raw[setting.key] = store.fallback(spec.id, setting)
                    values[setting.key] = raw[setting.key]
                    continue
            elif not secret:
                raw[setting.key] = request.POST.get(setting.key, "")
            try:
                values[setting.key] = setting.parse(
                    request.POST.get(setting.key, "") if secret else raw[setting.key])
            except ValueError as exc:
                errors[setting.key] = str(exc)
        if not errors:
            with _still_installed(spec, install_pk):
                _save(request, spec, saved, values)
            if guests is not None and guests["eligible"]:
                # The GUESTS card's switch saves with the rest of the page.
                save_app_switch(request, spec.id)
            return saved_redirect(request, f"{request.path}?saved=1")
        if guests is not None and request.POST.get("guests_card") == "1":
            guests["shared"] = request.POST.get("guests") == "on"
        return _render(request, "hub_settings/app.html", spec.id, spec=spec, label=_label(spec),
                       rows=_rows(spec, saved, raw, errors), pages=_pages(spec), has_errors=True,
                       guests=guests, has_text=_has_text(spec), status=400)

    pages = _pages(spec)
    if not spec.settings and len(pages) == 1 and guests is None:
        # Nothing to show here but one link: skip straight to the page.
        return redirect(pages[0]["url"])
    return _render(request, "hub_settings/app.html", spec.id, spec=spec, label=_label(spec),
                   rows=_rows(spec, saved), pages=pages, guests=guests, has_text=_has_text(spec),
                   just_saved=request.GET.get("saved") == "1")


def _has_text(spec):
    return any(s.type == TEXT for s in spec.settings)


LOCATION_APP, LOCATION_KEY = "hub", "location"
GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"


@lru_cache(maxsize=1)
def _zones():
    return frozenset(z for z in available_timezones() if "/" in z and not z.startswith(("Etc/", "SystemV/")))


def _place(row):
    """An Open-Meteo geocoding result as the fields the Location page saves."""
    place = {
        "name": str(row.get("name") or ""),
        "region": str(row.get("admin1") or ""),
        "country": str(row.get("country") or ""),
        "country_code": str(row.get("country_code") or ""),
        "latitude": row.get("latitude"),
        "longitude": row.get("longitude"),
        "timezone": row.get("timezone") if row.get("timezone") in available_timezones() else "",
    }
    place["label"] = ", ".join(p for p in (place["name"], place["region"], place["country"]) if p)
    return place


@staff_page
def location_search(request):
    """City search for the Location page. "Sun Peaks, Canada": the part after
    a comma narrows the results by region or country."""
    name, _sep, rest = request.GET.get("q", "").strip().partition(",")
    name, narrow = name.strip(), [w.strip().lower() for w in rest.split(",") if w.strip()]
    if len(name) < 2:
        return JsonResponse({"results": []})
    try:
        response = requests.get(GEOCODE_URL, timeout=8, params={
            "name": name, "count": 20 if narrow else 8, "language": "en", "format": "json"})
        response.raise_for_status()
        rows = response.json().get("results") or []
    except (requests.RequestException, ValueError, AttributeError):
        return JsonResponse({"error": "City search isn't available right now."}, status=502)
    places = [_place(r) for r in rows if isinstance(r, dict) and r.get("latitude") is not None
              and r.get("longitude") is not None]
    if narrow:
        def matches(p):
            haystack = " ".join((p["region"], p["country"], p["country_code"])).lower()
            return all(word in haystack for word in narrow)
        places = [p for p in places if matches(p)]
    return JsonResponse({"results": places[:8]})


def _number(raw, limit):
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return round(value, 4) if -limit <= value <= limit else None


def _parse_location(post):
    """The posted Location form as the value to save, or ``(None, error)``."""
    lat, lon = _number(post.get("latitude"), 90), _number(post.get("longitude"), 180)
    name = post.get("place_name", "").strip()[:100]
    if not name or lat is None or lon is None:
        return None, "Pick a city from the search."
    geo_tz = post.get("geo_timezone", "").strip()
    geo_tz = geo_tz if geo_tz in available_timezones() else ""
    tz_auto = bool(post.get("tz_auto"))
    tz = geo_tz if tz_auto else post.get("timezone", "").strip()
    if tz_auto and not geo_tz:
        return None, "That city has no time zone; turn off automatic and pick one."
    if tz not in available_timezones():
        return None, "Pick a time zone."
    return {
        "name": name,
        "region": post.get("region", "").strip()[:100],
        "country": post.get("country", "").strip()[:100],
        "country_code": post.get("country_code", "").strip()[:2].upper(),
        "latitude": lat, "longitude": lon,
        "geo_timezone": geo_tz, "tz_auto": tz_auto, "timezone": tz,
    }, ""


UNIT_CHOICES = (("metric", "Metric", "°C, km, m"), ("imperial", "Imperial", "°F, miles, ft"))


def _save_units(request):
    """The hub-wide units; the same value as the home screen's °C/°F switch."""
    system = request.POST.get("units")
    if system in (units.METRIC, units.IMPERIAL) and system != units.system():
        AppSetting.objects.update_or_create(
            app_id="hub", key="units", defaults={"value": system, "updated_by": request.user})
        from hub import status
        status.forget_units()


def _save_assistant(request):
    """The assistant's between-stays control and allowed apps (``hub.tools``)."""
    from hub.tools import ASSISTANT_APPS, BETWEEN_STAYS_CONTROL

    if not request.POST.get("assistant_form"):
        return
    on = bool(request.POST.get(BETWEEN_STAYS_CONTROL))
    if on != _assistant_control():
        AppSetting.objects.update_or_create(
            app_id="hub", key=BETWEEN_STAYS_CONTROL, defaults={"value": on, "updated_by": request.user})
    pickable = {a["id"] for a in _assistant_apps() if not a["out"]}
    chosen = sorted(set(request.POST.getlist(ASSISTANT_APPS)) & pickable)
    # Untouched, the default (scenes and fireplace) stays the default.
    if chosen != sorted(a["id"] for a in _assistant_apps() if a["on"]):
        AppSetting.objects.update_or_create(
            app_id="hub", key=ASSISTANT_APPS, defaults={"value": chosen, "updated_by": request.user})
        from hub import tools

        tools.warm_soon()


def _assistant_control():
    from hub import tools

    return tools.between_stays_control()


def _assistant_apps():
    from hub import quick, tools
    from hub.modes import plugins

    chosen = tools.chosen_apps()
    return sorted(({"id": s.id, "label": quick.app_label(s), "out": not tools.opted_in(s),
                    "on": s.id in chosen and tools.opted_in(s)} for s in plugins()),
                  key=lambda a: a["label"].lower())


@staff_page
def location_settings(request):
    saved = AppSetting.objects.filter(app_id=LOCATION_APP, key=LOCATION_KEY).first()
    error = ""
    if request.method == "POST":
        _save_units(request)
        _save_assistant(request)
        value, error = _parse_location(request.POST)
        if value is not None:
            AppSetting.objects.update_or_create(
                app_id=LOCATION_APP, key=LOCATION_KEY, defaults={"value": value, "updated_by": request.user})
            from hub import status
            status.forget_units()
            return saved_redirect(request, f"{request.path}?saved=1")
        current = {k: request.POST.get(k, "") for k in (
            "name", "region", "country", "country_code", "latitude", "longitude", "geo_timezone", "timezone")}
        current["tz_auto"] = bool(request.POST.get("tz_auto"))
    elif saved and isinstance(saved.value, dict):
        current = dict(saved.value)
    else:
        where = hub_location()
        current = {"name": where.name if where else "", "region": where.region if where else "",
                   "country": where.country if where else "", "country_code": "",
                   "latitude": where.latitude if where else "", "longitude": where.longitude if where else "",
                   "geo_timezone": "", "timezone": where.timezone if where else "", "tz_auto": True}
    current["label"] = ", ".join(str(current.get(k) or "") for k in ("name", "region", "country")
                                 if current.get(k))
    lat, lon = _number(current.get("latitude"), 90), _number(current.get("longitude"), 180)
    coords = f"{lat:.2f}, {lon:.2f}" if lat is not None and lon is not None else ""
    return _render(request, "hub_settings/location.html", "location", loc=current, error=error, coords=coords,
                   from_site=saved is None and request.method != "POST" and bool(current["timezone"]),
                   zones=sorted(_zones() | ({current["timezone"]} if current.get("timezone") else set())),
                   just_saved=request.GET.get("saved") == "1", status=400 if error else 200,
                   unit_choices=UNIT_CHOICES, hub_units=request.POST.get("units") or units.system(),
                   assistant_control=_assistant_control(), assistant_apps=_assistant_apps())
