"""Settings -> Network routes: the UniFi console pin and key, which traffic routes, which client each TV is,
and the stop switch. Staff only; every change goes through :mod:`netroutes.core` under the site lock.

The console address comes from site.toml and can't be changed here. The key is write-only (never shown,
never sent anywhere but that address, and only after the certificate pin matched).
"""
import logging

from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables

from hub_settings import vault
from hub_settings.views import _render, staff_page

from . import core, siteconf
from .models import RouteConfig
from .unifi import UnifiError, normal_fingerprint, read_fingerprint

log = logging.getLogger(__name__)

MESSAGES = {
    "pin": "Certificate trusted.",
    "key": "Key saved.",
    "key_removed": "Key removed. Nothing can change the route until a new one is saved.",
    "routes": "Routes saved.",
    "map": "TV saved.",
    "stop": "Stopped. The TV route is off and no one can change it until you allow changes again.",
    "stop_unconfirmed": "Changes are stopped, but UniFi didn't confirm the TV route is off. Check again, or turn it off in UniFi.",
    "resume": "Changes allowed again. Every TV is still as it was; turn them on from Controls.",
}

ERRORS = {
    "not_configured": "Trust the console's certificate and save a key first.",
    "busy": "Another change to this route is in progress. Try again in a moment.",
    "route_missing": "That route isn't on the console any more. Reload the page.",
    "not_wireguard": "Pick a route that goes out a WireGuard client (the tunnel to Mercer Island).",
    "new_route_enabled": "Turn that route off in UniFi first; the hub turns it on when a TV is switched on.",
    "old_route_enabled": "The route this replaces is still on. Stop changes (or turn it off in UniFi) first.",
    "route_shape": "That route must send Internet traffic of listed devices only (no domains, IPs or regions).",
    "vlan_route_shape": "The network route must send one network out the same WireGuard client.",
    "tv_is_on": "That TV is on the route right now. Turn it off in Controls before picking another client.",
    "mac_taken": "That client is already picked for another TV.",
    "bad_mac": "Pick a client from the list.",
    "not_a_toggle_tv": "That TV can't be picked here.",
    "tls_pin_mismatch": "The console presented a different certificate than the trusted one. Read it again and check it before trusting it.",
    "unifi_auth": "UniFi refused the key. Save a new one.",
    "unifi_unreachable": "Couldn't reach the console.",
    "unifi_timeout": "The console didn't answer in time.",
    "bad_fingerprint": "That isn't a certificate fingerprint.",
    "fingerprint_changed": "The console now presents a different certificate. Read it again.",
    "vault": "The secret store has no key on this hub, so the UniFi key can't be saved; see the README.",
    "bad_key": "Paste the UniFi API key (Settings -> Control Plane -> Integrations in UniFi).",
}


def _error_text(code):
    if code in ERRORS:
        return ERRORS[code]
    if code.startswith("unifi_http_"):
        return f"UniFi answered {code[len('unifi_http_'):]}."
    return "That didn't work; see the hub log."


def _live(conf, cfg):
    """What the console says now, for the pickers and the status line (or ``error``)."""
    if not (cfg and cfg.cert_sha256 and core.key_saved()):
        return {}
    try:
        with core.console(conf, cfg) as con:
            routes = con.traffic_routes()
            conns = con.vpn_connections()
            clients = con.clients()
    except (core.Refusal, UnifiError) as exc:
        return {"error": _error_text(getattr(exc, "code", "unifi_unreachable"))}
    wg = {c.get("network_id"): c for c in conns if c.get("type") == "wireguard-client"}
    rows = []
    for r in routes:
        targets = r.get("target_devices") or []
        kinds = sorted({str(t.get("type")) for t in targets if isinstance(t, dict)})
        rows.append({"id": r.get("_id"), "name": str(r.get("description") or r.get("_id"))[:80],
                     "enabled": r.get("enabled") is True, "wg": r.get("network_id") in wg,
                     "kinds": "/".join(kinds) or "none", "count": len(targets)})
    mapped = {m for tv in cfg.tvs.all() for m in tv.macs} if cfg else set()
    route = next((r for r in routes if r.get("_id") == getattr(cfg, "route_id", None)), None)
    return {"routes": rows, "clients": sorted(clients, key=lambda c: c["name"].lower()),
            "tunnel": core.tunnel_state(conns, cfg) if cfg and cfg.iface_id else "unknown",
            "route": route, "problem": core.route_problem(route, cfg, mapped) if cfg and cfg.route_id else None,
            "vlan_ok": core.vlan_ok(next((r for r in routes if r.get("_id") == cfg.vlan_route_id), None), cfg)
            if cfg and cfg.vlan_route_id else False}


def _tvs(conf, cfg, live):
    macs = {tv.key: tv.macs for tv in cfg.tvs.all()} if cfg else {}
    by_mac = {c["mac"]: c for c in live.get("clients") or ()}
    route = live.get("route")
    out = []
    for tv in conf.tvs:
        picked = macs.get(tv.key) or []
        state = ""
        if tv.mode == "network":
            state = "on" if live.get("vlan_ok") else "unknown"
        elif picked and route is not None and not live.get("problem"):
            state = core.tv_state(route, picked)
        out.append({"key": tv.key, "label": tv.label, "mode": tv.mode, "macs": picked, "state": state,
                    "picked": [by_mac.get(m) or {"mac": m, "name": "", "ip": "", "type": "", "uplink": "",
                                                "offline": True} for m in picked]})
    return out


def _page(request, conf, *, presented=None, error=None, status=200):
    cfg = RouteConfig.objects.filter(name=conf.name).first()
    live = _live(conf, cfg)
    saved = request.GET.get("saved", "")
    return _render(
        request, "netroutes/settings.html", "netroutes", conf=conf, cfg=cfg, live=live,
        tvs=_tvs(conf, cfg, live), key_set=core.key_saved(), vault_ok=vault.available(),
        presented=presented, error=error, saved=MESSAGES.get(saved, ""), saved_code=saved,
        stopped=bool(cfg and not cfg.writes_enabled), status=status,
        pin_short=(":".join(cfg.cert_sha256[i:i + 2] for i in range(0, 64, 2)).upper() if cfg and cfg.cert_sha256
                   else ""),
    )


def _conf(request):
    routes = siteconf.routes()
    name = request.POST.get("route") or request.GET.get("route") or next(iter(routes), None)
    return routes.get(name)


def _done(conf, code):
    return redirect(f"{reverse('netroutes_settings')}?route={conf.name}&saved={code}")


@staff_page
@sensitive_post_parameters("key")
@sensitive_variables("key")
def settings_page(request):
    conf = _conf(request)
    if conf is None:
        return _render(request, "netroutes/settings.html", "netroutes", conf=None, status=404)
    if request.method != "POST":
        return _page(request, conf)
    action, user, post = request.POST.get("action", ""), request.user, request.POST
    try:
        if action == "read_cert":
            return _page(request, conf, presented=_fmt(read_fingerprint(conf.console)))
        if action == "pin":
            fp = normal_fingerprint(post.get("fingerprint"))
            if fp is None:
                raise core.Refusal("bad_fingerprint")
            if read_fingerprint(conf.console) != fp:
                raise core.Refusal("fingerprint_changed")
            core.save_pin(conf.name, fp, user)
            return _done(conf, "pin")
        if action == "key":
            key = post.get("key", "").strip()
            if not vault.available():
                raise core.Refusal("vault")
            if not key or len(key) > 200 or any(ch.isspace() for ch in key):
                raise core.Refusal("bad_key")
            vault.set_secret(core.VAULT_OWNER, core.KEY_NAME, key, user=user)
            core.changed_key(conf.name, user)
            return _done(conf, "key")
        if action == "clear_key":
            vault.delete_secret(core.VAULT_OWNER, core.KEY_NAME)
            core.changed_key(conf.name, user)
            return _done(conf, "key_removed")
        if action == "routes":
            core.pin_routes(conf.name, post.get("route_id", ""), post.get("vlan_route_id", ""), user)
            return _done(conf, "routes")
        if action == "map":
            mac = post.get("mac", "")
            core.map_tv(conf.name, post.get("tv", ""), [mac] if mac else [], user)
            return _done(conf, "map")
        if action == "stop":
            return _done(conf, "stop" if core.stop(conf.name, user) == "disabled" else "stop_unconfirmed")
        if action == "recheck":
            return _done(conf, "stop" if core.recheck_stop(conf.name, user) == "disabled" else "stop_unconfirmed")
        if action == "resume":
            core.resume(conf.name, user)
            return _done(conf, "resume")
    except core.Refusal as exc:
        return _page(request, conf, error=_error_text(exc.code), status=400)
    except UnifiError as exc:
        return _page(request, conf, error=_error_text(exc.code), status=400)
    return _page(request, conf, error="Unknown action.", status=400)


def _fmt(fp):
    return ":".join(fp[i:i + 2] for i in range(0, 64, 2)).upper()


def nav_entry():
    """The Settings nav entry, only on a site whose site.toml has network routes."""
    try:
        if not siteconf.routes():
            return []
    except Exception:  # noqa: BLE001 - a bad site.toml must not break Settings
        log.exception("network_routes in site.toml")
        return []
    return [{"id": "netroutes", "label": "Network routes", "icon": "fa-route",
             "url": reverse("netroutes_settings")}]
