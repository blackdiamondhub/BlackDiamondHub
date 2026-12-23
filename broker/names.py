"""What the hub calls an app, and the icon it draws for it (#483).

Every surface that shows an app's name or icon gets it here: Settings
(Installed, Manage, the Store, What guests see, Quick actions, Connectors,
Appliances, Occupancy, MCP), the app shell's title, the "waking up" page,
phone notifications, the assistant and the quick-actions bar. A test
(``hub/tests/test_names_guard.py``) fails when code or a template makes a
label out of an id instead.

The name, in order:

1. the catalog's name for the app (curated: "Sun Peaks Events", "PetKit");
2. the app's first tile title (in-process apps, apps the catalog doesn't
   list, or no catalog cached yet);
3. the id made readable, only when there is nothing else.

Tile titles stay tile titles (a tile's own label on Home), and ids stay ids
where they are a key or a diagnostic. Neither function ever fetches the
catalog: they read the snapshot this process already has
(``catalog.snapshot``), so a label never waits on GitHub.

The icon: the first tile's icon as the spec already resolved it (never
re-normalised), else a manifest tile's icon normalised like
``remote._tiles``, else the catalog's icon if it is an ``https`` SVG in the
app's own repo (drawn with ``<img>``, never inlined), else none.
"""
import logging
import re
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

NAME_MAX = 60
ICON_HOST = "raw.githubusercontent.com"
ICON_ORGS = ("blackdiamondlodge", "blackdiamondhub")
_SAFE_PATH = re.compile(r"^/[A-Za-z0-9._/-]+\.svg$")


def readable_id(app_id):
    """The last resort: ``sunpeaks_events`` -> "Sunpeaks Events"."""
    return str(app_id or "").replace("_", " ").replace("-", " ").strip().title() or "App"


def _clean(text):
    if not isinstance(text, str):
        return ""
    if any(ord(c) < 32 or ord(c) == 127 for c in text):
        return ""
    text = " ".join(text.split())
    if not text or len(text) > NAME_MAX:
        return ""
    return text


def _catalog_app(app_id, data):
    from . import catalog

    try:
        data = catalog.snapshot() if data is None else data
        entry = ((data or {}).get("apps") or {}).get(app_id)
    except Exception:  # noqa: BLE001 - a label must never break a page
        log.exception("catalog lookup for %s failed", app_id)
        return {}
    return entry if isinstance(entry, dict) else {}


DESCRIPTION_MAX = 200


def app_description(app_id, data=None):
    """The catalog's one-line description of ``app_id`` as plain text, or "" (unknown, control characters or
    longer than ``DESCRIPTION_MAX``). Used as a connector's Settings page subtitle."""
    text = _catalog_app(app_id, data).get("description")
    if not isinstance(text, str) or any(ord(c) < 32 or ord(c) == 127 for c in text):
        return ""
    text = " ".join(text.split())
    return text if len(text) <= DESCRIPTION_MAX else ""


def _spec_tile(spec):
    tiles = getattr(spec, "tiles", None) or ()
    return tiles[0] if tiles else None


def _manifest_tile(app_id, manifest):
    """The first tile the hub would actually show for this manifest: the
    same filter as ``remote._tiles`` (a valid route, a known section, a
    title), with its icon already normalised. None if there is none."""
    if not isinstance(manifest, dict) or not manifest.get("tiles"):
        return None
    from . import remote

    try:
        tiles = remote._tiles(app_id, manifest)
    except Exception:  # noqa: BLE001 - a malformed manifest must not break a label
        log.debug("%s: unreadable manifest tiles", app_id, exc_info=True)
        return None
    for tile in tiles:
        if _clean(tile.title):
            return tile
    return None


def app_name(app_id, spec=None, manifest=None, data=None):
    """What to call app ``app_id`` anywhere a person reads it.

    ``spec`` (a PluginSpec or RemoteSpec) and ``manifest`` (an install's
    manifest) are optional; ``data`` is a catalog already in hand (default:
    the cached snapshot). Always a non-empty plain-text string: templates
    and JS escape it like any other text."""
    name = _clean(_catalog_app(app_id, data).get("name"))
    if name:
        return name
    tile = _spec_tile(spec)
    if tile is not None and _clean(getattr(tile, "title", "")):
        return _clean(tile.title)
    tile = _manifest_tile(app_id, manifest)
    if tile is not None:
        return _clean(tile.title)
    if isinstance(manifest, dict) and _clean(manifest.get("name")) not in ("", app_id):
        return _clean(manifest["name"])  # never the bare id passed off as a name
    return readable_id(app_id)


def install_name(install, data=None):
    """``app_name`` for an ``AppInstall`` (its manifest stands in for a spec)."""
    return app_name(install.app_id, manifest=install.manifest, data=data)


def name_for(app_id, data=None):
    """``app_name`` when all you have is the id. The catalog answers first;
    only when it has no name is the running spec looked up (loading specs
    can touch every installed app, so a cache hit must never do it)."""
    name = _clean(_catalog_app(app_id, data).get("name"))
    if name:
        return name
    return app_name(app_id, spec=_spec(app_id), data={})


def tile_casing_problems(spec, data=None):
    """A tile titled like the app's catalog name must spell it the same way.

    Tile titles stay tile titles (a tile's own label on Home), so a catalog
    rename such as "Petkit" -> "PetKit" leaves a tile in the old casing until
    the app changes it too. ``hub_smoke`` reports that drift. ``data`` is a
    catalog in hand (default: the cached snapshot); no catalog, no problems."""
    name = _clean(_catalog_app(spec.id, data).get("name"))
    if not name:
        return []
    return [f"{spec.id}: tile title {tile.title!r} spells the catalog name {name!r} differently"
            for tile in getattr(spec, "tiles", None) or ()
            if _clean(tile.title).casefold() == name.casefold() and _clean(tile.title) != name]


def _spec(app_id):
    try:
        from hub.modes import plugins

        return next((s for s in plugins() if s.id == app_id), None)
    except Exception:  # noqa: BLE001 - a label must never break a page or a notification
        log.debug("no spec for %s", app_id, exc_info=True)
        return None


def catalog_icon(app_id, entry):
    """The catalog entry's icon URL if it is safe to draw: ``https`` on
    raw.githubusercontent.com, in the app's own repo (either org name), an
    ``.svg`` path with no tricks. Else ""."""
    icon = entry.get("icon") if isinstance(entry, dict) else None
    repo = str((entry or {}).get("repo") or "")
    if not isinstance(icon, str) or "/" not in repo:
        return ""
    try:
        parts = urlsplit(icon)
    except ValueError:
        return ""
    if parts.scheme != "https" or parts.netloc != ICON_HOST or parts.query or parts.fragment:
        return ""
    if not _SAFE_PATH.match(parts.path) or "/../" in parts.path or "/./" in parts.path or "//" in parts.path:
        return ""
    segs = parts.path.split("/")
    repo_name = repo.split("/", 1)[1]
    if len(segs) < 5 or segs[1] not in ICON_ORGS or segs[2] != repo_name:
        return ""
    return icon


def app_icon(app_id, spec=None, manifest=None, data=None):
    """The icon to draw for ``app_id`` (a URL or a static path for the
    ``tile_icon`` filter), or "" for the generic one."""
    placeholder = remote_static_root(app_id)  # a remote tile with no icon: not an icon
    tile = _spec_tile(spec)
    if tile is not None and getattr(tile, "icon", "") and tile.icon != placeholder:
        return tile.icon  # already resolved by the spec: never re-normalise it
    if spec is None:
        tile = _manifest_tile(app_id, manifest)
        if tile is not None and tile.icon and tile.icon != placeholder:
            return tile.icon  # normalised by remote._tiles, like the Home tile
    return catalog_icon(app_id, _catalog_app(app_id, data))


def remote_static_root(app_id):
    """What ``remote._tiles`` makes of a tile with no icon (not an icon)."""
    from . import remote

    return remote.static_url(app_id, "")


def install_icon(install, data=None):
    return app_icon(install.app_id, manifest=install.manifest, data=data)
