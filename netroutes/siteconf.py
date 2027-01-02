"""Which network routes this site has: the ``[network_routes.<name>]`` tables of its ``site.toml``.

::

    [network_routes.tvs_via_usa]
    title = "TVs via USA"
    console = "192.168.10.1"   # the UniFi console; nothing on the Settings page can change it
    tvs = [
        { key = "office", label = "Office" },                       # an admin turns it on or off
        { key = "living_room", label = "Living Room", mode = "network" },  # always routed by its network
    ]

A route is changed only through :mod:`netroutes.core`; the UniFi route it pins, each TV's UniFi clients
and the certificate pin are chosen on Settings -> Network routes.
"""
import re
import tomllib
from dataclasses import dataclass

from django.conf import settings

NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,39}")
MODES = ("toggle", "network")


@dataclass(frozen=True)
class Tv:
    key: str
    label: str
    mode: str = "toggle"


@dataclass(frozen=True)
class Route:
    name: str
    title: str
    console: str
    tvs: tuple

    def tv(self, key):
        return next((t for t in self.tvs if t.key == key), None)


def parse(tables, where="site.toml"):
    """``{name: Route}`` from the ``network_routes`` tables; ``ValueError`` when one is wrong."""
    from .unifi import HOST_RE

    out = {}
    for name, conf in (tables or {}).items():
        at = f"{where}: [network_routes.{name}]"
        if not NAME_RE.fullmatch(name) or not isinstance(conf, dict):
            raise ValueError(f"{at}: bad name or not a table")
        console = conf.get("console")
        if not isinstance(console, str) or not HOST_RE.fullmatch(console):
            raise ValueError(f"{at}: console must be a host name or IPv4 address")
        tvs, seen = [], set()
        for tv in conf.get("tvs") or ():
            key, label, mode = tv.get("key"), tv.get("label"), tv.get("mode", "toggle")
            if (not isinstance(key, str) or not NAME_RE.fullmatch(key) or key in seen
                    or not isinstance(label, str) or not label.strip() or mode not in MODES):
                raise ValueError(f"{at}: bad tv {tv!r}")
            seen.add(key)
            tvs.append(Tv(key, label.strip()[:40], mode))
        out[name] = Route(name, str(conf.get("title") or name)[:60], console, tuple(tvs))
    return out


_cache = {}


def routes():
    """This site's routes. Tests set ``settings.HUB_NETWORK_ROUTES`` (the tables) instead."""
    tables = getattr(settings, "HUB_NETWORK_ROUTES", None)
    if tables is not None:
        return parse(tables)
    site = settings.HUB_SITE
    if site not in _cache:
        from hub.site import SITES_DIR

        path = SITES_DIR / site / "site.toml"
        conf = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        _cache[site] = parse(conf.get("network_routes"), f"site {site!r}")
    return _cache[site]


def get(name):
    return routes().get(name) if isinstance(name, str) else None
