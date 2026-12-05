"""Homepage mode resolution and tile lookup."""
from django.conf import settings
from django.urls import NoReverseMatch, reverse

from . import sections
from .plugins import ADMIN, GUEST, SECTIONS
from .site import section_titles


def current_stay(request):
    """The stay in progress (see ``status.current_stay``), looked up once per request."""
    if not hasattr(request, "_hub_stay"):
        from . import status  # status imports this module

        request._hub_stay = status.current_stay()
    return request._hub_stay


def stay_active(request) -> bool:
    """Whether guests are currently staying, as reported by an app's stay hook."""
    return current_stay(request) is not None


def stay_key(stay):
    """An opaque id for ``stay`` (a ``status.current_stay`` dict), "" for None.

    The one place the key is made: pages (``hub_stay_key``), the visitor
    identity sent to apps and the ``stays.current`` broker op all use it.
    """
    if not stay:
        return ""
    from bdh_sdk import stays

    # A stay with a permanent id keeps its key when its guest or arrival is edited.
    return stays.key(stay["guest"], stay["arrival"], stay.get("id", ""))


def welcome(stay):
    """Template context for the guest welcome card."""
    checkout = stay["checkout"]
    return {"guest": stay["guest"], "checkout": _when(checkout) if checkout else ""}


def _when(t):
    # Shown in the stay's own timezone: the hub's TIME_ZONE is UTC.
    hour = t.strftime("%I").lstrip("0")
    minute = t.strftime(":%M") if t.minute else ""
    return f"{t:%A}, {t:%b} {t.day} at {hour}{minute} {t:%p}"


def resolve_mode(request) -> str:
    """The viewer's role: ADMIN for an active staff account signed in, else
    GUEST (anyone else, signed in or not: see ``hub.guest_access``).

    Whether a stay is in progress isn't a role: see :func:`stay_active`.
    """
    from .guest_access import is_admin

    if is_admin(request.user):
        return ADMIN
    return GUEST


def plugins():
    """In-process plugins, then container apps (see ``broker.remote``)."""
    local = tuple(getattr(settings, "HUB_PLUGINS", ()))
    if "broker" not in settings.INSTALLED_APPS:
        return local
    from broker.remote import remote_specs

    return local + remote_specs(spec.id for spec in local)


SIZES = sections.SIZES

# The home layout (tile order and size per section), saved from Settings.
LAYOUT_APP, LAYOUT_KEY = "hub", "home_layout"

# Tiles the hub draws itself rather than an app: the lodge card.
BUILTIN_TILES = (
    {"id": "hub:lodge", "kind": "lodge", "section": "lodge", "title": "Lodge status",
     "icon": "", "order": 0},
)


def builtin_tiles():
    """The built-in tiles this site has."""
    return list(BUILTIN_TILES)


def home_layout():
    """The saved layout: ``{"groups": [{"key", "title", "tiles": [{"id", "size"}]}]}``.

    Layouts saved before groups were renamable are ``{section: [entries]}``.
    """
    from bdh_sdk.settings import app_setting

    layout = app_setting(LAYOUT_APP, LAYOUT_KEY, {})
    return layout if isinstance(layout, dict) else {}


GROUP_KEY = sections.KEY
MAX_GROUPS, MAX_TITLE = sections.MAX_SECTIONS, sections.MAX_NAME


def layout_groups(layout=None):
    """The home screen's groups in order: ``[{"key", "title", "tiles"}]``.

    Without a saved layout these are the app sections, titled by the site.
    Whatever is stored, the result keeps the :mod:`hub.sections` rules: the
    built-in sections are always there (missing ones are added at the end),
    there are at most ``MAX_GROUPS`` unless dropping empty ones you made isn't
    enough (sections with tiles are never dropped) and names are tidy, short
    and unique.
    """
    layout = home_layout() if layout is None else layout
    if not isinstance(layout, dict):
        layout = {}
    titles = section_titles()
    raw = layout.get("groups")
    if not isinstance(raw, list):
        raw = [{"key": key, "tiles": layout.get(key)} for key in titles]
    groups, seen = [], set()
    for group in raw:
        if not isinstance(group, dict):
            continue
        key, title = group.get("key"), group.get("title")
        if not isinstance(key, str) or not GROUP_KEY.match(key) or key in seen:
            continue
        tiles = group.get("tiles")
        groups.append({"key": key, "title": sections.tidy(title)[:MAX_TITLE].strip(),
                       "tiles": [e for e in tiles if isinstance(e, dict)] if isinstance(tiles, list) else []})
        seen.add(key)
    groups += [{"key": key, "title": title, "tiles": []} for key, title in titles.items() if key not in seen]
    # Too many: drop the last empty sections a person made. A section with
    # tiles is never dropped (an older layout that got its built-ins back may
    # go past the limit; hub.sections stops it adding more), nor a built-in.
    while len(groups) > MAX_GROUPS:
        empty = [i for i, g in enumerate(groups) if g["key"] not in titles and not g["tiles"]]
        if not empty:
            break
        groups.pop(empty[-1])
    names = set()
    for group in groups:
        base = group["title"] or titles.get(group["key"], "Section")
        title, n = base, 2
        while sections.same(title) in names:
            suffix = f" {n}"
            title, n = base[:MAX_TITLE - len(suffix)].rstrip() + suffix, n + 1
        group["title"] = title
        names.add(sections.same(title))
    return groups


def _catalog(mode=None):
    """Every tile per section, in default order, optionally only those shown in
    ``mode`` (and, for guests, only from apps they may use)."""
    from .guest_access import visible

    grouped = {key: [] for key in SECTIONS}
    for tile in builtin_tiles():
        grouped[tile["section"]].append({**tile, "plugin": "", "subtitle": "", "url": ""})
    specs = plugins() if mode is None else visible(plugins(), mode)
    for spec in specs:
        for tile in spec.tiles:
            if mode is not None and mode not in tile.modes:
                continue
            url = getattr(tile, "url", None)
            if not url:
                try:
                    url = reverse(tile.url_name)
                except NoReverseMatch:
                    continue
            grouped[tile.section].append({
                "id": f"{spec.id}:{tile.url_name}",
                "kind": "app",
                "plugin": spec.id,
                "title": tile.title,
                "subtitle": tile.subtitle,
                "url": url,
                "icon": tile.icon,
                "icon_on": getattr(tile, "icon_on", ""),
                "order": tile.order,
            })
    for items in grouped.values():
        items.sort(key=lambda t: (t["order"], t["title"]))
    return grouped


def arrange(items, saved):
    """Order and size ``items`` by the saved entries for their section.

    Saved tiles come first in their saved order; tiles the layout doesn't
    mention (e.g. a newly installed app) follow in default order. Without a
    saved size the first tile is large and the rest medium.
    """
    saved = [e for e in saved or () if isinstance(e, dict)]
    rank = {e.get("id"): i for i, e in enumerate(saved)}
    sizes = {e.get("id"): e.get("size") for e in saved}
    items = sorted(items, key=lambda t: rank.get(t["id"], len(rank)))
    for i, item in enumerate(items):
        size = sizes.get(item["id"])
        item["size"] = size if size in SIZES else ("l" if i == 0 else "m")
    return items


def tiles_for_mode(mode=None, include_empty=False, layout=None):
    """Return [(group_key, group_title, [tile dicts])], laid out as saved.

    With ``mode`` None every tile is included (the layout settings page).
    A tile the layout doesn't place goes in the group named after its app
    section, or the last group if that one was removed. Groups with nothing
    to show are left out unless ``include_empty``. ``layout`` is a saved
    layout value to use instead of the stored one (a snapshot).
    """
    groups = layout_groups(layout)
    placed = {}
    for group in groups:
        for entry in group["tiles"]:
            placed.setdefault(entry.get("id"), group["key"])
    buckets = {group["key"]: [] for group in groups}
    for section, items in _catalog(mode).items():
        for tile in items:
            key = placed.get(tile["id"]) or (section if section in buckets else groups[-1]["key"])
            buckets[key].append(tile)
    sections = []
    for group in groups:
        items = arrange(buckets[group["key"]], group["tiles"])
        # The lodge card alone doesn't make a section: it's often empty.
        if include_empty or any(t["kind"] != "lodge" for t in items):
            sections.append((group["key"], group["title"], items))
    return sections
