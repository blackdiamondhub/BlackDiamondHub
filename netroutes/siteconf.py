"""Which network routes this site has: the ``[network_routes.<name>]`` tables of its ``site.toml``.

::

    [network_routes.tvs_via_usa]
    title = "TVs via USA"
    console = "192.168.10.1"   # the UniFi console; nothing on the Settings page can change it
    tunnel = "891e5dcc-..."    # the WireGuard client both routes must use (to Mercer Island)
    vlan_network = "a81e..."   # the network the VLAN route sends out it (network TVs)
    app = "device_control"     # the one app that may call the ops (default)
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
ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{24}")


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
    #: The WireGuard client (UniFi network id) both routes must go out: the tunnel to Mercer Island.
    tunnel: str = ""
    #: The network the VLAN route sends out that tunnel (the network TVs' "VPN to Mercer Island").
    vlan_network: str = ""
    #: The only app whose install may call this route's ops.
    app: str = "device_control"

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
        tunnel, vlan_network = conf.get("tunnel"), conf.get("vlan_network", "")
        if not isinstance(tunnel, str) or not ID_RE.fullmatch(tunnel):
            raise ValueError(f"{at}: tunnel must be the WireGuard client's UniFi network id")
        if not isinstance(vlan_network, str) or (vlan_network and not ID_RE.fullmatch(vlan_network)):
            raise ValueError(f"{at}: vlan_network must be a UniFi network id")
        if any(t.mode == "network" for t in tvs) and not vlan_network:
            raise ValueError(f"{at}: network TVs need vlan_network")
        app = conf.get("app", "device_control")
        if not isinstance(app, str) or not NAME_RE.fullmatch(app):
            raise ValueError(f"{at}: bad app")
        out[name] = Route(name, str(conf.get("title") or name)[:60], console, tuple(tvs), tunnel, vlan_network, app)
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
