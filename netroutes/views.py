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
    "stop_unconfirmed": "Changes are stopped, but UniFi didn't confirm the TV route is off. Check again, or turn it off in UniFi.",
    "stop_superseded": "Changes were allowed again before the stop ran, so it did nothing. Stop again if you meant to.",
    "resume": "Changes allowed again. Every TV is still as it was; turn them on in Controls\u00a0\u2192\u00a0TVs.",
}

ERRORS = {
    "not_configured": "Trust the console's certificate and save a key first.",
    "busy": "Another change to this route is in progress. Try again in a moment.",
    "route_missing": "That route isn't on the console any more. Reload the page.",
    "not_wireguard": "Pick a route that goes out the WireGuard client to Mercer Island (this site's tunnel).",
    "new_route_enabled": "Turn that route off in UniFi first; the hub turns it on when a TV is switched on.",
    "old_route_enabled": "The route this replaces is still on. Turn all TVs off and stop (or turn it off in UniFi) first.",
    "route_shape": "That route must send the internet traffic of listed devices only (no domains, IPs, regions, next hop or kill switch).",
    "route_targets": "That route lists more than one device that isn't one of these TVs. Leave just one on it in UniFi.",
    "vlan_route_shape": "The network route must send only the \u201cVPN to Mercer Island\u201d network out the same WireGuard client.",
    "tv_is_on": "That TV is on the route right now. Turn it off in Controls before picking another client.",
    "mac_taken": "That client is already picked for another TV.",
    "placeholder": "That device holds the TV route's place while it's off, so it can't be a TV. Pick the TV itself.",
    "not_a_tv": "UniFi doesn't list that device as a TV on this network. Pick one from the list.",
    "last_target": "The TV route would be left with no device. Add any one device to it in UniFi first, then save again.",
    "last_mapping": "This is the only TV on the route, so it can't be cleared or changed here. Pick another TV first, then change this one.",
    "repin_targets": "That route lists a device that isn't one of these TVs. In UniFi, list only TVs picked below on it (still off), then pick it.",
    "remap_unconfirmed": "UniFi didn't confirm the TV route change, so the TV wasn't changed. Reload and check the route before saving again.",
    "route_invalid": "The TV route was changed in UniFi, so the hub won't touch it. Fix it in UniFi or pick another.",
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
        n = len(targets)
        what = (f"{n} device{'s' if n != 1 else ''}" if kinds == ["CLIENT"]
                else f"{n} network{'s' if n != 1 else ''}" if kinds == ["NETWORK"] else "other targets")
        rows.append({"id": r.get("_id"), "name": str(r.get("description") or r.get("_id"))[:80],
                     "enabled": r.get("enabled") is True, "wg": r.get("network_id") in wg,
                     "kinds": "/".join(kinds) or "none", "count": n, "what": what})
    mapped_all = {m for tv in cfg.tvs.all() for m in tv.macs} if cfg else set()
    route = next((r for r in routes if r.get("_id") == getattr(cfg, "route_id", None)), None)
    # The pickers list only clients a TV may be mapped to, plus any already picked (so a select never
    # silently shows "None" for a saved mapping).
    tv_clients = [c for c in clients if core.eligible(c, conf) or c["mac"] in mapped_all]
    return {"routes": rows, "clients": sorted(clients, key=lambda c: c["name"].lower()),
            "tv_clients": sorted(tv_clients, key=lambda c: c["name"].lower()),
            "tunnel": core.tunnel_state(conns, conf),
            "route": route,
            "problem": core.route_problem(route, cfg, conf, core.mapped_macs(cfg, conf))
            if cfg and cfg.route_id else None,
            "vlan_ok": core.vlan_ok(next((r for r in routes if r.get("_id") == cfg.vlan_route_id), None), cfg, conf)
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
        # Two pickers per TV: a TV can have a wired and a Wi-Fi client (the Games Room TV has both).
        slots = (list(picked) + ["", ""])[:max(2, len(picked))]
        out.append({"key": tv.key, "label": tv.label, "mode": tv.mode, "macs": picked, "state": state,
                    "slots": slots,
                    "picked": [by_mac.get(m) or {"mac": m, "name": "", "ip": "", "type": "", "uplink": "",
                                                "offline": True} for m in picked]})
    return out


def _pairs(fp):
    return [fp[i:i + 2].upper() for i in range(0, 64, 2)] if fp else []


def _names(labels):
    labels = list(labels)
    return ", ".join(labels[:-1]) + " and " + labels[-1] if len(labels) > 1 else "".join(labels)


def _stop_text(conf):
    """What a stop changes, naming only the TVs the switch controls (the network TVs aren't touched)."""
    toggles = _names(tv.label for tv in conf.tvs if tv.mode == "toggle") or "the TVs"
    fixed = _names(tv.label for tv in conf.tvs if tv.mode == "network")
    done = (f"Stopped. \u201cInternet via USA\u201d is off for {toggles}, and no one can turn it on until you "
            "allow changes again.")
    ask = (f"Turn \u201cInternet via USA\u201d off for {toggles} and stop all changes until you allow them again? "
           "They go back to the local internet.")
    if fixed:
        # Round 3 item 4: they are unaffected; whether they go via USA isn't this page's claim to make
        # (the VLAN route may be off or unknown, the tunnel down).
        done += f" This doesn't change {fixed}."
        ask += f" This doesn't change {fixed}."
    return done, ask


def _stop_proof(cfg, live):
    """Whether the TV route is off, from the console now (never from what a stop recorded): ``off`` (gone,
    disabled or never pinned), ``on`` or ``unknown`` (the console couldn't be read)."""
    if not cfg or not cfg.route_id:
        return "off"
    if not live.get("routes"):
        return "unknown"
    route = live.get("route")
    return "off" if route is None or route.get("enabled") is False else "on"


def _page(request, conf, *, presented=None, error=None, status=200):
    cfg = RouteConfig.objects.filter(name=conf.name).first()
    live = _live(conf, cfg)
    saved = request.GET.get("saved", "")
    stopped = bool(cfg and not cfg.writes_enabled)
    proof = _stop_proof(cfg, live) if stopped else ""
    if saved == "stop" and proof != "off":
        saved = "stop_unconfirmed"  # the redirect said off; the console doesn't say so now
    stop_done, stop_ask = _stop_text(conf)
    return _render(
        request, "netroutes/settings.html", "netroutes", conf=conf, cfg=cfg, live=live,
        tvs=_tvs(conf, cfg, live), key_set=core.key_saved(), vault_ok=vault.available(),
        presented=presented, presented_pairs=_pairs(normal_fingerprint(presented)), error=error,
        saved=stop_done if saved == "stop" else MESSAGES.get(saved, ""), saved_code=saved,
        stopped=stopped, stop_proof=proof, stop_ask=stop_ask, status=status,
        pin_short=(":".join(cfg.cert_sha256[i:i + 2] for i in range(0, 64, 2)).upper() if cfg and cfg.cert_sha256
                   else ""),
        pin_pairs=_pairs(cfg.cert_sha256 if cfg else ""),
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
    action, user, post = request.POST.get("step", ""), request.user, request.POST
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
            core.set_key(key, user)
            return _done(conf, "key")
        if action == "clear_key":
            core.clear_key(user)
            return _done(conf, "key_removed")
        if action == "routes":
            core.pin_routes(conf.name, post.get("route_id", ""), post.get("vlan_route_id", ""), user)
            return _done(conf, "routes")
        if action == "map":
            macs = [m for m in post.getlist("mac") if m]
            core.map_tv(conf.name, post.get("tv", ""), macs, user)
            return _done(conf, "map")
        if action == "stop":
            outcome = core.stop(conf.name, user)
            if outcome == "superseded":
                return _done(conf, "stop_superseded")
            return _done(conf, "stop" if outcome == "disabled" else "stop_unconfirmed")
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
