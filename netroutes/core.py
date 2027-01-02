"""Changing a network route: one TV on or off, stop, and the Settings changes, all under one lock.

Every path that writes to the route or to what it is checked against takes the same Postgres advisory
lock first (:func:`site_lock`, a fixed key that never depends on the pinned route id), so toggles,
Settings saves and a stop are serialised and each one's read-modify-write of the route is whole.

A TV toggle (:func:`execute`) runs after the broker op has verified the admin's action ticket and, in
its own committed transaction, spent it and written a :class:`~netroutes.models.RouteOp` (``spent``).
Then, under the lock, it checks everything again from rows it reads now: the app's install, token
generation and grant, the admin's session (``principals.hold``: signed out, demoted or a password change
ends it), the stop fence, the config version the ticket was minted for and the TV's clients. Only then
is UniFi called: read the pinned route, check it is still ours, write the new target list, read it back.

Membership, with ``E`` the route's CLIENT MACs when it is enabled (nothing when it is disabled, so a
placeholder in a disabled route never becomes live):

- on: ``enabled: true``, ``E`` + the TV's MACs;
- off: ``E`` - the TV's MACs; when that leaves nothing, ``enabled: false`` and the list is kept
  (UniFi refuses an empty one);
- already so: no write (``unchanged``).

A write whose answer is lost is ``unconfirmed`` and is never retried. The read-back must show exactly the
intended enabled flag and MAC set, or it is ``unconfirmed`` too.
"""
import logging
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass

from django.db import OperationalError, connection, transaction
from django.db.models import F
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from . import siteconf
from .models import RouteConfig, RouteOp, RouteTv
from .unifi import Console, UnifiError

log = logging.getLogger(__name__)

LOCK_KEY = (0x62646E72, 82)  # "bdnr", #82: one fixed lock for every route on this hub
LOCK_TIMEOUT = "5s"
STOP_LOCK_TIMEOUT = "45s"  # waits out a toggle in flight (its I/O is bounded well under this)
#: A toggle is done (or has given up) within this many seconds of the broker op starting, so the app's
#: 20 s RPC never times out on a write that then lands: the lock wait and every UniFi request are cut
#: to what is left (:class:`netroutes.unifi.Console` ``deadline``).
BUDGET = 17.0
VAULT_OWNER = "hub"
KEY_NAME = "unifi_network_key"
MAC_RE = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")
EMPTY_LISTS = ("domains", "ip_addresses", "ip_ranges", "regions")
#: Every key a route may carry. Anything else (a field a newer UniFi adds, or one set by hand) means the
#: route is no longer the shape this module was written for, and it isn't written to.
ROUTE_KEYS = frozenset({"_id", "description", "domains", "enabled", "ip_addresses", "ip_ranges",
                        "kill_switch_enabled", "matching_target", "network_id", "next_hop", "regions",
                        "target_devices"})


class Refusal(Exception):
    """Nothing was written to UniFi; ``code`` says why."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


# --- the lock -------------------------------------------------------------------------------------

@contextmanager
def site_lock(timeout=None):
    """The advisory lock, in the caller's transaction, waited for at most ``timeout`` (``busy``)."""
    timeout = timeout or LOCK_TIMEOUT
    if not connection.in_atomic_block:
        raise RuntimeError("site_lock needs a transaction")
    sid = transaction.savepoint()
    try:
        with connection.cursor() as cur:
            cur.execute(f"SET LOCAL lock_timeout = '{timeout}'")
            cur.execute("SELECT pg_advisory_xact_lock(%s, %s)", list(LOCK_KEY))
            cur.execute("SET LOCAL lock_timeout = '0'")
    except OperationalError:
        transaction.savepoint_rollback(sid)
        raise Refusal("busy") from None
    transaction.savepoint_commit(sid)
    yield


# --- reading the route ----------------------------------------------------------------------------

def norm_mac(value):
    mac = value.strip().lower().replace("-", ":") if isinstance(value, str) else ""
    return mac if MAC_RE.fullmatch(mac) else None


def _client_macs(route):
    """The route's CLIENT MACs (lowercase), or None when any target isn't a plain CLIENT."""
    targets = route.get("target_devices")
    if not isinstance(targets, list):
        return None
    macs = set()
    for t in targets:
        if not isinstance(t, dict) or t.get("type") != "CLIENT" or set(t) - {"type", "client_mac"}:
            return None
        mac = norm_mac(t.get("client_mac"))
        if mac is None:
            return None
        macs.add(mac)
    return macs


def _plain(route):
    """The common shape of both routes: only known keys, Internet traffic, no domain/IP/region lists and
    no next hop (the traffic goes out the interface, nowhere else)."""
    return (isinstance(route, dict) and not set(route) - ROUTE_KEYS
            and route.get("matching_target") == "INTERNET" and isinstance(route.get("enabled"), bool)
            and all(route.get(k) in (None, []) for k in EMPTY_LISTS)
            and route.get("next_hop") in (None, "", {}))


def route_problem(route, cfg, conf, mapped):
    """Why the pinned TV route can't be trusted, or None:

    - ``missing``: not on the console;
    - ``shape``: another id, an unknown key, not Internet-only, a list, a next hop or the kill switch on;
    - ``interface``: not out the site's tunnel (site.toml ``tunnel``), or pinned for another one;
    - ``targets``: anything but CLIENT MACs, or none;
    - ``foreign``: a MAC that isn't a TV's. ``mapped`` is every MAC picked for a toggle TV: an enabled route
      lists nothing else; a disabled one may also keep the placeholder it was pinned with.
    """
    if route is None:
        return "missing"
    if route.get("_id") != cfg.route_id or not _plain(route) or route.get("kill_switch_enabled") is not False:
        return "shape"
    if not conf.tunnel or route.get("network_id") != conf.tunnel or cfg.iface_id != conf.tunnel:
        return "interface"
    macs = _client_macs(route)
    if macs is None or not macs:
        return "targets"
    allowed = set(mapped) if route["enabled"] else set(mapped) | ({cfg.placeholder_mac} - {""})
    if not macs <= allowed:
        return "foreign"
    return None


def vlan_shape(route, conf):
    """The VLAN route sends exactly the site's ``vlan_network`` out its ``tunnel``, and nothing else."""
    targets = route.get("target_devices") if isinstance(route, dict) else None
    return (_plain(route) and bool(conf.tunnel) and bool(conf.vlan_network)
            and route.get("network_id") == conf.tunnel and isinstance(targets, list)
            and targets == [{"network_id": conf.vlan_network, "type": "NETWORK"}])


def vlan_ok(route, cfg, conf):
    """The VLAN route is the one pinned, enabled and still sends that network out the same tunnel."""
    return (route is not None and bool(cfg.vlan_route_id) and route.get("_id") == cfg.vlan_route_id
            and route.get("enabled") is True and vlan_shape(route, conf))


def _find(routes, rid):
    return next((r for r in routes if r.get("_id") == rid), None) if rid else None


def tunnel_state(conns, conf):
    for c in conns:
        if c.get("network_id") == conf.tunnel and c.get("type") == "wireguard-client":
            return "connected" if c.get("status") == "CONNECTED" else "down"
    return "unknown"


def plan(route, tv_macs, on):
    """``(enabled, sorted macs)`` to write, or None when the route already is so."""
    current = _client_macs(route) or set()
    live = current if route["enabled"] else set()
    if on:
        enabled, macs = True, live | tv_macs
    else:
        left = live - tv_macs
        enabled, macs = (True, left) if left else (False, current or set(tv_macs))
    if enabled == route["enabled"] and macs == current:
        return None
    return enabled, sorted(macs)


def tv_state(route, macs):
    if not macs:
        return "unknown"
    if not route["enabled"]:
        return "off"
    have = (_client_macs(route) or set()) & set(macs)
    return "on" if have == set(macs) else ("off" if not have else "mixed")


# --- config ---------------------------------------------------------------------------------------

def mapped_macs(cfg, conf):
    toggles = {t.key for t in conf.tvs if t.mode == "toggle"}
    return {m for tv in cfg.tvs.all() if tv.key in toggles for m in tv.macs}


def tv_macs(cfg, key):
    row = cfg.tvs.filter(key=key).first()
    return set(row.macs) if row else set()


def key_saved():
    from hub_settings import vault

    return KEY_NAME in vault.names(VAULT_OWNER)


def ready(cfg):
    return bool(cfg and cfg.route_id and cfg.iface_id and cfg.cert_sha256) and key_saved()


@sensitive_variables("key")
def console(conf, cfg, fingerprint=None, deadline=None):
    from hub_settings import vault

    try:
        key = vault.get_secret(VAULT_OWNER, KEY_NAME)
    except KeyError:
        raise Refusal("not_configured") from None
    try:
        return Console(conf.console, fingerprint or cfg.cert_sha256, key, deadline=deadline)
    except UnifiError as exc:
        raise Refusal("not_configured") from exc


def _bump(name):
    RouteConfig.objects.filter(name=name).update(state_seq=F("state_seq") + 1)
    return RouteConfig.objects.values_list("state_seq", flat=True).get(name=name)


def _finish(op_id, state, outcome=""):
    RouteOp.objects.filter(pk=op_id).update(state=state, outcome=outcome[:40], finished=timezone.now())


# --- status ---------------------------------------------------------------------------------------

def _tvs(conf, cfg, route, route_ok, vlan):
    out = []
    macs = {tv.key: tv.macs for tv in cfg.tvs.all()} if cfg else {}
    for tv in conf.tvs:
        if tv.mode == "network":
            # Configured routing only: "on" means the VLAN route is pinned, enabled and right, not that
            # the TV's traffic was seen leaving in the USA.
            out.append({"key": tv.key, "label": tv.label, "mode": "network",
                        "state": "on" if vlan else "unknown"})
        elif not macs.get(tv.key):
            out.append({"key": tv.key, "label": tv.label, "mode": "unmapped", "state": "unknown"})
        else:
            state = tv_state(route, macs[tv.key]) if route_ok else "unknown"
            out.append({"key": tv.key, "label": tv.label, "mode": "toggle", "state": state})
    return out


def status(name):
    """What the app may know about the route (no MACs, ids or addresses). ``seq`` is read before UniFi."""
    conf = siteconf.get(name)
    if conf is None:
        return {"route": name, "configured": False, "seq": 0, "route_state": "not_configured",
                "tunnel": "unknown", "tvs": []}
    cfg = RouteConfig.objects.filter(name=name).first()
    seq = cfg.state_seq if cfg else 0
    base = {"route": name, "configured": False, "seq": seq, "route_state": "not_configured",
            "tunnel": "unknown", "tvs": _tvs(conf, cfg, None, False, False)}
    if not ready(cfg):
        return base
    base["configured"] = True
    try:
        with console(conf, cfg) as con:
            routes = con.traffic_routes()
            try:
                tunnel = tunnel_state(con.vpn_connections(), conf)
            except UnifiError:
                tunnel = "unknown"
    except (Refusal, UnifiError) as exc:
        base["route_state"] = "unreachable"
        base["error"] = getattr(exc, "code", "unifi_unreachable")
        return base
    route = _find(routes, cfg.route_id)
    problem = route_problem(route, cfg, conf, mapped_macs(cfg, conf))
    vlan = vlan_ok(_find(routes, cfg.vlan_route_id), cfg, conf)
    state = "stopped" if not cfg.writes_enabled else ("invalid" if problem else "ok")
    out = {**base, "route_state": state, "tunnel": tunnel, "tvs": _tvs(conf, cfg, route, not problem, vlan)}
    if problem:
        out["problem"] = problem
    if not cfg.writes_enabled:
        out["stop_state"] = cfg.stop_state or "stopping"
    return out


# --- a TV toggle ----------------------------------------------------------------------------------

@dataclass
class Caller:
    """Who the ticket said asked, for the checks under the lock."""

    install: object
    generation: object
    sk: str
    uid: int


def _authority(caller, perm, conf):
    from appliances.control import access, principals
    from appliances.control.consumer import _caller_ok, _consumer_ok

    if conf is None or caller.install.app_id != conf.app:
        raise Refusal("authority_changed")
    row = access.lock_installs({caller.install.pk}).get(caller.install.pk)
    if not _consumer_ok(row, caller.install) or not _caller_ok(row, caller.generation):
        raise Refusal("authority_changed")
    if perm not in set(row["granted_permissions"] or ()) & set(row["requested_permissions"] or ()):
        raise Refusal("authority_changed")
    try:
        principals.hold(caller.sk, caller.uid, principals.ADMIN)
    except principals.Gone:
        raise Refusal("authority_changed") from None


def pause_point():
    """Nothing; tests patch it to act between the spend and the locked checks."""


def _left(deadline):
    return None if deadline is None else deadline - time.monotonic()


def _lock_timeout(deadline, reserve=6.0):
    """The lock wait: at most LOCK_TIMEOUT, and short enough to leave ``reserve`` seconds for UniFi."""
    left = _left(deadline)
    if left is None:
        return LOCK_TIMEOUT
    ms = int(min(5.0, left - reserve) * 1000)
    if ms < 50:
        raise Refusal("busy")
    return f"{ms}ms"


def execute(op_id, caller, args, deadline=None):
    """The locked half of a toggle (module docstring): ``{"result", "seq"}`` or :class:`Refusal`.
    ``deadline`` (``time.monotonic()``) bounds the lock wait and every UniFi request."""
    from bdh_sdk.network_routes import permission

    name, key, on = args["route"], args["tv"], args["on"]
    pause_point()
    sent = False
    try:
        with transaction.atomic():
            with site_lock(_lock_timeout(deadline)):
                conf = siteconf.get(name)
                _authority(caller, permission(name), conf)
                cfg = RouteConfig.objects.filter(name=name).first()
                if conf is None or not ready(cfg):
                    raise Refusal("not_configured")
                if not cfg.writes_enabled:
                    raise Refusal("stopped")
                tv = conf.tv(key)
                macs = tv_macs(cfg, key)
                if cfg.cfg_version != args["cfg"] or tv is None or tv.mode != "toggle" or not macs:
                    raise Refusal("config_changed")
                RouteOp.objects.filter(pk=op_id).update(state="running")
                with console(conf, cfg, deadline=deadline) as con:
                    try:
                        route = _find(con.traffic_routes(), cfg.route_id)
                    except UnifiError as exc:
                        raise Refusal(exc.code) from None
                    if route_problem(route, cfg, conf, mapped_macs(cfg, conf)):
                        raise Refusal("route_invalid")
                    change = plan(route, macs, on)
                    if change is None:
                        _finish(op_id, "unchanged")
                        return {"result": "unchanged", "seq": cfg.state_seq}
                    enabled, new = change
                    body = {**route, "enabled": enabled,
                            "target_devices": [{"client_mac": m, "type": "CLIENT"} for m in new]}
                    sent = True
                    try:
                        con.put_traffic_route(body)
                    except UnifiError as exc:
                        if not exc.maybe_sent:
                            raise Refusal(exc.code) from None
                        seq = _bump(name)
                        _finish(op_id, "unconfirmed", exc.code)
                        return {"result": "unconfirmed", "seq": seq}
                    result = "unconfirmed"
                    try:
                        back = _find(con.traffic_routes(), cfg.route_id)
                        if back is not None and not route_problem(back, cfg, conf, mapped_macs(cfg, conf)) \
                                and back["enabled"] == enabled and _client_macs(back) == set(new):
                            result = "confirmed"
                    except UnifiError:
                        pass
                    seq = _bump(name)
                    _finish(op_id, result, "" if result == "confirmed" else "read_back")
                    return {"result": result, "seq": seq}
    except Refusal as exc:
        with transaction.atomic():
            _finish(op_id, "refused", exc.code)
        raise
    except Exception:
        log.exception("network route %s: toggle %s failed", name, op_id)
        with transaction.atomic():
            if sent:
                _bump(name)
            _finish(op_id, "unconfirmed" if sent else "failed", "error")
        if sent:
            return {"result": "unconfirmed", "seq": None}
        raise


# --- Settings: stop, resume, pin, map -------------------------------------------------------------

def _op(name, kind, user, **fields):
    return RouteOp.objects.create(route=name, kind=kind, user_id=getattr(user, "pk", None), state="running",
                                  **fields).pk


def _cfg(name, lock=False):
    cfg, _ = RouteConfig.objects.get_or_create(name=name)
    return RouteConfig.objects.select_for_update().get(name=name) if lock else cfg


def stop(name, user):
    """Close the fence, then disable the pinned route and read it back.

    The fence (``writes_enabled`` off, ``stop_state`` "stopping", ``cfg_version`` up so no ticket minted
    before it can act, ``stop_op`` this stop) is committed first, whatever happens next; if the hub dies
    here the page shows "stopping" (not confirmed) until someone checks again. Only a route that is still
    ours (no problem, or only a foreign MAC on it) is written; a repurposed one is left alone and the stop
    stays unconfirmed. Returns ``stop_state``: ``disabled`` or ``unconfirmed``."""
    conf = siteconf.get(name)
    with transaction.atomic():
        RouteConfig.objects.get_or_create(name=name)
        op_id = _op(name, "stop", user)
        RouteConfig.objects.filter(name=name).update(writes_enabled=False, stop_state="stopping", stop_op=op_id,
                                                     cfg_version=F("cfg_version") + 1, updated_by=user)
    outcome, note = "unconfirmed", ""
    try:
        with transaction.atomic():
            with site_lock(STOP_LOCK_TIMEOUT):
                cfg = _cfg(name)
                if conf is None or not cfg.route_id:
                    outcome = "disabled"  # nothing pinned: nothing of ours routes anything
                elif not ready(cfg):
                    note = "not_configured"
                else:
                    with console(conf, cfg) as con:
                        route = _find(con.traffic_routes(), cfg.route_id)
                        if route is not None and route.get("enabled") is not False:
                            note = route_problem(route, cfg, conf, mapped_macs(cfg, conf)) or ""
                            if note in ("", "foreign"):
                                try:
                                    con.put_traffic_route({**route, "enabled": False})
                                except UnifiError as exc:
                                    note = exc.code  # proven below or not at all
                                _bump(name)
                        back = _find(con.traffic_routes(), cfg.route_id)
                        if back is None or back.get("enabled") is False:
                            outcome = "disabled"
    except (Refusal, UnifiError) as exc:
        note = getattr(exc, "code", "unifi_error")
        log.warning("network route %s: stop not confirmed (%s)", name, note)
    except Exception:
        note = "error"
        log.exception("network route %s: stop failed", name)
    with transaction.atomic():
        # writes_enabled stays False whatever happened: only resume() opens it again. A later stop, a
        # recheck or a resume owns stop_state now if stop_op moved on.
        RouteConfig.objects.filter(name=name, writes_enabled=False, stop_op=op_id).update(stop_state=outcome)
        _finish(op_id, "confirmed" if outcome == "disabled" else "unconfirmed", outcome if not note else note)
    return outcome


def recheck_stop(name, user):
    """Read the route again after a stop that wasn't confirmed (or was interrupted): ``disabled`` when the
    route is gone or off now; ``unconfirmed`` when it is on (whatever else it has become) or can't be read."""
    conf = siteconf.get(name)
    with transaction.atomic():
        with site_lock():
            cfg = _cfg(name, lock=True)
            if cfg.writes_enabled:
                return ""
            state = "unconfirmed"
            if conf is None or not cfg.route_id:
                state = "disabled"
            else:
                try:
                    with console(conf, cfg) as con:
                        back = _find(con.traffic_routes(), cfg.route_id)
                    if back is None or back.get("enabled") is False:
                        state = "disabled"
                except (Refusal, UnifiError):
                    pass
            cfg.stop_state, cfg.stop_op = state, None
            cfg.save(update_fields=["stop_state", "stop_op"])
            RouteOp.objects.filter(pk=_op(name, "recheck", user)).update(
                state="confirmed" if state == "disabled" else "unconfirmed", finished=timezone.now())
            return state


def resume(name, user):
    with transaction.atomic():
        with site_lock():
            cfg = _cfg(name, lock=True)
            cfg.writes_enabled, cfg.stop_state, cfg.stop_op, cfg.updated_by = True, "", None, user
            cfg.cfg_version += 1
            cfg.save()
            RouteOp.objects.filter(pk=_op(name, "resume", user)).update(state="confirmed", finished=timezone.now())


def save_pin(name, fingerprint, user):
    with transaction.atomic():
        with site_lock():
            cfg = _cfg(name, lock=True)
            cfg.cert_sha256, cfg.updated_by = fingerprint, user
            cfg.cfg_version += 1
            cfg.save()


def _key_changed(user):
    """Under the lock: every route's tickets minted before now stop matching (the key is the hub's)."""
    for name in siteconf.routes():
        RouteConfig.objects.get_or_create(name=name)
    RouteConfig.objects.update(cfg_version=F("cfg_version") + 1, updated_by=user)
    RouteOp.objects.create(route="*", kind="key", user_id=getattr(user, "pk", None), state="confirmed",
                           finished=timezone.now())


@sensitive_variables("key")
def set_key(key, user):
    """Save (or replace) the UniFi key. The vault row and the config bump commit together, under the lock,
    so no toggle runs with a half-changed key and every older ticket is refused (``config_changed``)."""
    from hub_settings import vault

    with transaction.atomic():
        with site_lock():
            vault.set_secret(VAULT_OWNER, KEY_NAME, key, user=user)
            _key_changed(user)


def clear_key(user):
    from hub_settings import vault

    with transaction.atomic():
        with site_lock():
            vault.delete_secret(VAULT_OWNER, KEY_NAME)
            _key_changed(user)


def _placeholder(route, mapped):
    """The one non-TV MAC a disabled route may keep, "" for none, None when it lists more than one."""
    extra = (_client_macs(route) or set()) - set(mapped)
    return next(iter(extra)) if len(extra) == 1 else ("" if not extra else None)


def pin_routes(name, route_id, vlan_route_id, user):
    """Pin the TV route (and the VLAN route the network TVs use). The new TV route must be disabled, out the
    site's tunnel and ours in shape, listing at most one device that isn't a TV (the placeholder); the old
    one must be disabled (or gone) first, so no re-pin leaves one running."""
    conf = siteconf.get(name)
    with transaction.atomic():
        with site_lock():
            cfg = _cfg(name, lock=True)
            if conf is None or not cfg.cert_sha256 or not key_saved():
                raise Refusal("not_configured")
            try:
                with console(conf, cfg) as con:
                    routes = con.traffic_routes()
                    conns = con.vpn_connections()
            except UnifiError as exc:
                raise Refusal(exc.code) from None
            new = _find(routes, route_id)
            if new is None or route_id == vlan_route_id:
                raise Refusal("route_missing")
            if tunnel_state(conns, conf) == "unknown" or new.get("network_id") != conf.tunnel:
                raise Refusal("not_wireguard")
            if new.get("enabled") is not False:
                raise Refusal("new_route_enabled")
            if cfg.route_id and cfg.route_id != route_id:
                old = _find(routes, cfg.route_id)
                if old is not None and old.get("enabled") is not False:
                    raise Refusal("old_route_enabled")
            mapped = mapped_macs(cfg, conf)
            placeholder = _placeholder(new, mapped)
            if placeholder is None:
                raise Refusal("route_targets")
            trial = RouteConfig(name=name, route_id=route_id, iface_id=conf.tunnel, placeholder_mac=placeholder)
            if route_problem(new, trial, conf, mapped):
                raise Refusal("route_shape")
            if vlan_route_id:
                vlan = _find(routes, vlan_route_id)
                if vlan is None or not vlan_shape(vlan, conf):
                    raise Refusal("vlan_route_shape")
            cfg.route_id, cfg.iface_id, cfg.placeholder_mac = route_id, conf.tunnel, placeholder
            cfg.vlan_route_id = vlan_route_id or ""
            cfg.vlan_network_id = conf.vlan_network if vlan_route_id else ""
            cfg.cfg_version += 1
            cfg.updated_by = user
            cfg.save()
            RouteOp.objects.filter(pk=_op(name, "pin", user)).update(state="confirmed", finished=timezone.now())


def eligible(client, conf):
    """A client a TV may be mapped to: UniFi calls it a Smart TV and it isn't on the VLAN that is always
    routed (those TVs are the read-only network ones)."""
    return bool(client and client.get("tv") is True
                and not (conf.vlan_network and client.get("network_id") == conf.vlan_network))


def map_tv(name, key, macs, user):
    """Pick the UniFi clients for one toggle TV.

    Refused when a new MAC isn't a TV UniFi knows now (``not_a_tv``), is another TV's (``mac_taken``),
    while the TV is on (``tv_is_on``) or when the route can't be read. Saving the same MACs again is a
    no-op (so an offline TV's mapping can be re-saved). When the disabled route still lists a MAC being
    removed, it is rewritten first (still disabled) to the rest, or to the new MACs, or to the placeholder,
    and read back; the mapping is saved only if UniFi shows exactly that (else ``remap_unconfirmed``, and
    nothing here changed)."""
    conf = siteconf.get(name)
    tv = conf.tv(key) if conf else None
    if tv is None or tv.mode != "toggle":
        raise Refusal("not_a_toggle_tv")
    clean = sorted({norm_mac(m) for m in macs})
    if None in clean or len(clean) > 4:
        raise Refusal("bad_mac")
    with transaction.atomic():
        with site_lock():
            cfg = _cfg(name, lock=True)
            others = {m for t in cfg.tvs.exclude(key=key) for m in t.macs}
            if others & set(clean):
                raise Refusal("mac_taken")
            if cfg.placeholder_mac and cfg.placeholder_mac in clean:
                raise Refusal("placeholder")
            old, new = tv_macs(cfg, key), set(clean)
            if new == old:
                return
            added, removed = new - old, old - new
            if added or (removed and cfg.route_id):
                if not cfg.cert_sha256 or not key_saved():
                    raise Refusal("not_configured")
                try:
                    with console(conf, cfg) as con:
                        if added:
                            known = {c["mac"]: c for c in con.clients()}
                            if not all(eligible(known.get(m), conf) for m in added):
                                raise Refusal("not_a_tv")
                        if cfg.route_id:
                            _clear_removed(con, conf, cfg, name, old, new, removed)
                except UnifiError as exc:
                    raise Refusal(exc.code) from None
            if clean:
                RouteTv.objects.update_or_create(route=cfg, key=key, defaults={"macs": clean})
            else:
                RouteTv.objects.filter(route=cfg, key=key).delete()
            cfg.cfg_version += 1
            cfg.updated_by = user
            cfg.save()
            RouteOp.objects.filter(pk=_op(name, "map", user, tv=key)).update(state="confirmed",
                                                                             finished=timezone.now())


def _clear_removed(con, conf, cfg, name, old, new, removed):
    """map_tv's route half: refuse while the TV is on; take removed MACs off the disabled route."""
    route = _find(con.traffic_routes(), cfg.route_id)
    if route is None:
        return
    targets = _client_macs(route) or set()
    if route.get("enabled") and targets & old:
        raise Refusal("tv_is_on")
    if route.get("enabled") or not targets & removed:
        return
    if route_problem(route, cfg, conf, mapped_macs(cfg, conf)):
        raise Refusal("route_invalid")
    left = (targets - removed) or new or ({cfg.placeholder_mac} - {""})
    if not left:
        raise Refusal("last_target")
    body = {**route, "enabled": False, "target_devices": [{"client_mac": m, "type": "CLIENT"} for m in sorted(left)]}
    try:
        con.put_traffic_route(body)
    except UnifiError as exc:
        raise Refusal("remap_unconfirmed" if exc.maybe_sent else exc.code) from None
    back = _find(con.traffic_routes(), cfg.route_id)
    if back is None or back.get("enabled") is not False or _client_macs(back) != left:
        raise Refusal("remap_unconfirmed")
    _bump(name)
