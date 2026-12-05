"""Template context shared by every page: brand, navbar title and stay key."""
import base64
import logging
from functools import lru_cache

from django.urls import NoReverseMatch, reverse

from . import modes
from .modes import current_stay, plugins

log = logging.getLogger(__name__)


def _data_uri(svg):
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()


@lru_cache(maxsize=1)
def _brand():
    from bdh_sdk.branding import brand as site_brand, monogram_svg

    info = site_brand()
    return {
        "name": info["name"],
        "subtitle": info["subtitle"],
        # Inline, so pages outside the static/auth paths (login, upload) can show it.
        "monogram": _data_uri(monogram_svg()),
        "monogram_light": _data_uri(monogram_svg(light=True)),
        "og_image": bool(og_image_path()),
    }


def og_image_path():
    """Path of the site's link-preview PNG (``og_image`` in site.toml), or None."""
    from django.conf import settings

    return (getattr(settings, "HUB_BRAND", None) or {}).get("og_image")


def brand(request):
    """``hub_brand``: the site's name, subtitle, monograms (as data URIs) and
    whether it has a link-preview card (``og_image``)."""
    return {"hub_brand": _brand()}


KIOSK_UA = "BDHDisplay/"


def kiosk(request):
    """``hub_kiosk``: the page is for the BDH Display kiosk app, whose WebView
    adds ``BDHDisplay/<version>`` to its user agent. ``base.html`` marks such
    pages ``<html class="bdh-kiosk">`` in the HTML itself, so their kiosk-only
    styles (no live blur, UI rules) apply from the first painted frame."""
    return {"hub_kiosk": KIOSK_UA in request.META.get("HTTP_USER_AGENT", "")}


def remote(request):
    """`hub_remote`: whether pages load the development remote control (hub/remote.py)."""
    from .remote import enabled

    return {"hub_remote": enabled()}


def stay_key(request):
    """``hub_stay_key``: an opaque id for the stay in progress, "" when there is none.

    Apps use it to reset per-stay browser data (e.g. the restaurants shortlist)
    when new guests arrive. It's a callable so the stay is only looked up on
    pages that render it.
    """
    def key():
        try:
            stay = current_stay(request)
        except Exception:
            log.exception("stay lookup failed")
            return ""
        return modes.stay_key(stay)

    return {"hub_stay_key": key}


def _tile_url(tile):
    if getattr(tile, "url", None):
        return tile.url
    try:
        return reverse(tile.url_name)
    except NoReverseMatch:
        return None


def nav_title(request):
    """Title of the plugin app that owns ``request.path``, or "" elsewhere.

    Uses the tile whose URL matches the page exactly, else the app's first
    tile. Templates can override it with ``{% block navbar_title %}``.
    """
    path = request.path
    best, best_len = None, -1
    for spec in plugins():
        if not (spec.urls or getattr(spec, "remote", False)) or not spec.tiles:
            continue
        prefix = "/" + spec.prefix
        if path.startswith(prefix) and len(prefix) > best_len:
            best, best_len = spec, len(prefix)
    if best is None:
        return {"hub_nav_title": ""}
    exact = next((t for t in best.tiles if _tile_url(t) == path), None)
    return {"hub_nav_title": (exact or best.tiles[0]).title}


def clock(request):
    from .clock import build_id, utc_offset_minutes

    return {"hub_utc_offset": utc_offset_minutes(), "hub_build": build_id()}
