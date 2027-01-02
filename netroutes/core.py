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

from django.db import InternalError, OperationalError, connection, transaction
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
#: A toggle's guarded phases fit the SDK's 20 s RPC with room to answer
#: (code-review check 3):
#:
#: - the ticket spend (T1) and every statement before the UniFi write run under one DB deadline,
#:   ``BUDGET - UNIFI_RESERVE`` (:class:`DbDeadline`: each statement's ``statement_timeout`` is the time
#:   left, lock waits included), so no number of waiting row locks adds up past it;
#: - UniFi gets at most what is left of ``BUDGET``: each request is a hard wall-clock bound, connect,
#:   TLS, headers and body together (:class:`netroutes.unifi.Console`), and one that isn't started in
#:   time sends nothing;
#: - recording the outcome gets ``TAIL`` more.
#:
#: So the guarded phases (from the ticket spend, through the UniFi write, to recording its outcome) fit
#: ``BUDGET + TAIL`` (18.5 s), and a write whose answer is lost on the way is ``unconfirmed``, never sent
#: again. That is a budget for those guarded DB and UniFi phases, not a hard bound on the whole op
#: (round 4 item 2): the op's short unguarded start (``ops._cfg_version`` and the argument checks, before
#: the DB deadline is installed) and each statement's ``MIN_STATEMENT_MS`` floor can add a little, and the
#: broker's own audit row and trim afterwards (``broker/views.py``, shared by every op) run outside it
#: with no statement timeout of their own. Those fit the SDK's 20 s while they take under the ~1.5 s of
#: headroom; nothing in code bounds them. A stall there can't repeat the UniFi write (the ticket is spent
#: and the op journalled before it).
BUDGET = 17.0
UNIFI_RESERVE = 6.0
TAIL = 1.5
MIN_STATEMENT_MS = 100
#: The status op's two console reads, each with its own bound (round 3 item 5). The page gives a status
#: read 8 s (usa.js READ_MS); these leave it 1.5 s for the hub and the app in between.
STATUS_ROUTES_S = 4.5
STATUS_HEALTH_S = 2.0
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
    """The advisory lock, in the caller's transaction, waited for at most ``timeout`` (``busy``).

    ``lock_timeout`` stays set for the rest of the transaction, so the row locks taken after it (the
    install, the admin's session, lease and user rows, the config row) are bounded the same way; a
    wait that runs out there is an ``OperationalError`` the caller turns into ``busy``."""
    timeout = timeout or LOCK_TIMEOUT
    if not connection.in_atomic_block:
        raise RuntimeError("site_lock needs a transaction")
    sid = transaction.savepoint()
    try:
        with connection.cursor() as cur:
            cur.execute(f"SET LOCAL lock_timeout = '{timeout}'")
            cur.execute("SELECT pg_advisory_xact_lock(%s, %s)", list(LOCK_KEY))
    except (OperationalError, InternalError) as exc:
        # The wait ran out (lock_timeout 55P03, or the DbDeadline's statement_timeout 57014): busy, never
        # a DB error. Which one is logged, so the two cases stay distinguishable (round 4 item 2).
        transaction.savepoint_rollback(sid)
        log.info("network route lock busy (SQLSTATE %s)", _sqlstate(exc))
        raise Refusal("busy") from None
    transaction.savepoint_commit(sid)
    yield


def _sqlstate(exc):
    cause = exc.__cause__ or exc.__context__
    return getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None) or "?"


class DbDeadline:
    """Bounds every statement this connection runs inside a transaction by ``until``
    (``time.monotonic()``): before each one it sets ``statement_timeout`` (which counts lock waits too)
    to the time left, so the statements together end by ``until`` however many there are and whatever
    they wait on. Movable: a toggle gives the statements before its UniFi write one bound and the few
    after it (recording the outcome) a short tail past the deadline (:data:`TAIL`)."""

    def __init__(self, until):
        self.until = until

    def __call__(self, execute, sql, params, many, context):
        if connection.in_atomic_block and self.until is not None and not _control(sql) and not _aborted():
            # A floor, so the COMMIT that follows (which runs under the last value) isn't cancelled; a
            # statement that starts after ``until`` and waits is still cut within it.
            ms = max(MIN_STATEMENT_MS, int((self.until - time.monotonic()) * 1000))
            context["cursor"].cursor.execute(f"SET LOCAL statement_timeout = {ms}")
        return execute(sql, params, many, context)


_CONTROL = ("ROLLBACK", "RELEASE", "SAVEPOINT", "COMMIT")


def _control(sql):
    """Savepoint and transaction control: these must run as they are, above all the ``ROLLBACK TO
    SAVEPOINT`` after a lock wait ran out (round 3 item 2). A ``SET`` before it would fail in the aborted
    transaction and turn ``busy`` into a database error."""
    return isinstance(sql, str) and sql.lstrip().upper().startswith(_CONTROL)


def _aborted():
    """Whether the transaction is already failed (only a rollback can run in it)."""
    try:
        from psycopg.pq import TransactionStatus

        return connection.connection.info.transaction_status == TransactionStatus.INERROR
    except Exception:  # noqa: BLE001 - no live connection or another driver: nothing to skip
        return False


@contextmanager
def db_deadline(until):
    guard = DbDeadline(until)
    with connection.execute_wrapper(guard):
        yield guard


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
            # Each read gets its own bound (round 3 item 5): the TV states never wait on the health read,
            # and a health read that stalls costs only its own short bound, not the page's status. Both
            # together stay under the page's 8 s per status read.
            con.deadline = time.monotonic() + STATUS_ROUTES_S
            routes = con.traffic_routes()
            try:
                con.deadline = time.monotonic() + STATUS_HEALTH_S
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
        out["stop_state"] = fresh_stop_state(cfg, route)
    return out


def fresh_stop_state(cfg, route):
    """A stop's state from the route as read just now, never from what the stop recorded (round 3 item 4):
    ``disabled`` only when the fresh read shows the route off or gone; while it is still on, ``stopping``
    if a stop is in flight, else ``unconfirmed``."""
    if route is None or route.get("enabled") is False:
        return "disabled"
    return "stopping" if cfg.stop_state == "stopping" else "unconfirmed"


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


def _seconds(timeout):
    """``"5s"`` / ``"500ms"`` -> seconds."""
    return float(timeout[:-2]) / 1000 if timeout.endswith("ms") else float(timeout.rstrip("s"))


def _lock_timeout(deadline, reserve=6.0):
    """The lock wait: at most LOCK_TIMEOUT, and short enough to leave ``reserve`` seconds for UniFi."""
    left = _left(deadline)
    if left is None:
        return LOCK_TIMEOUT
    ms = int(min(_seconds(LOCK_TIMEOUT), left - reserve) * 1000)
    if ms < 50:
        raise Refusal("busy")
    return f"{ms}ms"


def execute(op_id, caller, args, deadline=None, db=None):
    """The locked half of a toggle (module docstring): ``{"result", "seq"}`` or :class:`Refusal`.

    ``deadline`` (``time.monotonic()``) bounds it all (:data:`BUDGET`): the statements before the UniFi
    write end by ``deadline - UNIFI_RESERVE`` (``db``, the op's :class:`DbDeadline`, or one made here),
    a lock or row wait that runs out is ``busy`` with nothing sent, UniFi gets what is left, and the
    outcome is recorded within :data:`TAIL` after it."""
    if db is None:
        with db_deadline(None if deadline is None else deadline - UNIFI_RESERVE) as own:
            return _execute(op_id, caller, args, deadline, own)
    return _execute(op_id, caller, args, deadline, db)


UNIFI_MIN = 3.0  # seconds: with less left, UniFi isn't called at all (room for read, write, read-back)


def _checks(caller, name, key, args):
    """Everything the toggle is allowed on, from rows read (and locked) now: ``(conf, cfg, macs)``."""
    from bdh_sdk.network_routes import permission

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
    return conf, cfg, macs


def _execute(op_id, caller, args, deadline, db):
    name, key, on = args["route"], args["tv"], args["on"]
    pause_point()
    sent = False
    try:
        with transaction.atomic():
            with site_lock(_lock_timeout(deadline)):
                try:
                    conf, cfg, macs = _checks(caller, name, key, args)
                    RouteOp.objects.filter(pk=op_id).update(state="running")
                except OperationalError:
                    # A row lock (install, session, lease, user) or the DB deadline ran out: nothing sent.
                    raise Refusal("busy") from None
                left = _left(deadline)
                if left is not None and left < UNIFI_MIN:
                    raise Refusal("busy")
                if deadline is not None:
                    db.until = deadline + TAIL  # from here on only the outcome is written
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
        _record(db, deadline, op_id, "refused", exc.code)
        raise
    except OperationalError:
        if not sent:
            # A row wait or the DB deadline ran out before anything was sent.
            _record(db, deadline, op_id, "refused", "busy")
            raise Refusal("busy") from None
        log.warning("network route %s: toggle %s sent, but its outcome couldn't be recorded in time", name, op_id)
        _record(db, deadline, op_id, "unconfirmed", "db_timeout", bump=name)
        return {"result": "unconfirmed", "seq": None}
    except Exception:
        log.exception("network route %s: toggle %s failed", name, op_id)
        _record(db, deadline, op_id, "unconfirmed" if sent else "failed", "error", bump=name if sent else None)
        if sent:
            return {"result": "unconfirmed", "seq": None}
        raise


def _record(db, deadline, op_id, state, outcome, bump=None):
    """The journal row for a toggle that ended early, within :data:`TAIL` of the deadline. A row wait that
    runs past it is logged, never raised: the answer (a refusal, or unconfirmed) matters more than the row."""
    if deadline is not None:
        db.until = deadline + TAIL
    try:
        with transaction.atomic():
            if bump:
                _bump(bump)
            _finish(op_id, state, outcome)
    except OperationalError:
        log.warning("network route: toggle %s ended %s/%s, but the journal row wasn't written in time",
                    op_id, state, outcome)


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
    stays unconfirmed. Under the lock, before any UniFi call, the stop checks it still owns the closed
    fence (``writes_enabled`` off and ``stop_op`` this stop): if a resume or a later stop got there first it
    does nothing (``superseded``). Returns ``disabled``, ``unconfirmed`` or ``superseded``."""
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
                if cfg.writes_enabled or cfg.stop_op != op_id:
                    # Under the lock, before anything is sent: a resume (or a later stop) came first, so
                    # this stop is obsolete and must not turn the route off behind an open fence.
                    outcome = "superseded"
                elif conf is None or not cfg.route_id:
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
        if outcome == "superseded":
            _finish(op_id, "refused", "superseded")
            return outcome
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
            # stop_op is left alone: a stop still waiting for the lock keeps its turn (and its write).
            cfg.stop_state = state
            cfg.save(update_fields=["stop_state"])
            RouteOp.objects.filter(pk=_op(name, "recheck", user)).update(
                state="confirmed" if state == "disabled" else "unconfirmed", finished=timezone.now())
            return state


def _save(cfg, *fields):
    """Save only what a Settings change sets, never ``state_seq``: a ``_bump`` in the same transaction (a
    remap that rewrote the route) must survive, or a poll could take an older answer for a newer one."""
    cfg.save(update_fields=[*fields, "cfg_version", "updated_by", "updated_at"])


def resume(name, user):
    with transaction.atomic():
        with site_lock():
            cfg = _cfg(name, lock=True)
            cfg.writes_enabled, cfg.stop_state, cfg.stop_op, cfg.updated_by = True, "", None, user
            cfg.cfg_version += 1
            _save(cfg, "writes_enabled", "stop_state", "stop_op")
            RouteOp.objects.filter(pk=_op(name, "resume", user)).update(state="confirmed", finished=timezone.now())


def save_pin(name, fingerprint, user):
    with transaction.atomic():
        with site_lock():
            cfg = _cfg(name, lock=True)
            cfg.cert_sha256, cfg.updated_by = fingerprint, user
            cfg.cfg_version += 1
            _save(cfg, "cert_sha256")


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
            if cfg.route_id and placeholder and not (route_id == cfg.route_id and placeholder == cfg.placeholder_mac):
                # Only the first pin may bring a placeholder (UniFi won't save a route with no device, and
                # there is no TV to list yet). A re-pin must list mapped TVs only, so no device that isn't a
                # TV ever rides a route that is already in use; re-pinning the same route keeps its own.
                raise Refusal("repin_targets")
            if vlan_route_id:
                vlan = _find(routes, vlan_route_id)
                if vlan is None or not vlan_shape(vlan, conf):
                    raise Refusal("vlan_route_shape")
            cfg.route_id, cfg.iface_id, cfg.placeholder_mac = route_id, conf.tunnel, placeholder
            cfg.vlan_route_id = vlan_route_id or ""
            cfg.vlan_network_id = conf.vlan_network if vlan_route_id else ""
            cfg.cfg_version += 1
            cfg.updated_by = user
            _save(cfg, "route_id", "iface_id", "placeholder_mac", "vlan_route_id", "vlan_network_id")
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
    removed, it is rewritten first (still disabled) to TVs that stay mapped, and read back in full; the
    mapping is saved only if UniFi shows exactly that route (else ``remap_unconfirmed``: the mapping isn't
    changed, the status sequence moves on and the next toggle re-reads the route)."""
    conf = siteconf.get(name)
    tv = conf.tv(key) if conf else None
    if tv is None or tv.mode != "toggle":
        raise Refusal("not_a_toggle_tv")
    clean = sorted({norm_mac(m) for m in macs})
    if None in clean or len(clean) > 4:
        raise Refusal("bad_mac")
    try:
        _map_tv(name, conf, key, clean, user)
    except Refusal as exc:
        if exc.code == "remap_unconfirmed":
            with transaction.atomic():
                _bump(name)  # the route may have changed: pollers must not keep an older answer
                RouteOp.objects.filter(pk=_op(name, "map", user, tv=key)).update(
                    state="unconfirmed", outcome=exc.code, finished=timezone.now())
        raise


def _map_tv(name, conf, key, clean, user):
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
            fields = []
            if added or (removed and cfg.route_id):
                if not cfg.cert_sha256 or not key_saved():
                    raise Refusal("not_configured")
                try:
                    with console(conf, cfg) as con:
                        if added:
                            known = {c["mac"]: c for c in con.clients()}
                            if not all(eligible(known.get(m), conf) for m in added):
                                raise Refusal("not_a_tv")
                        if cfg.route_id and _clear_removed(con, conf, cfg, name, key, old, new, removed):
                            cfg.placeholder_mac = ""
                            fields.append("placeholder_mac")
                except UnifiError as exc:
                    raise Refusal(exc.code) from None
            if clean:
                RouteTv.objects.update_or_create(route=cfg, key=key, defaults={"macs": clean})
            else:
                RouteTv.objects.filter(route=cfg, key=key).delete()
            cfg.cfg_version += 1
            cfg.updated_by = user
            _save(cfg, *fields)
            RouteOp.objects.filter(pk=_op(name, "map", user, tv=key)).update(state="confirmed",
                                                                             finished=timezone.now())


def _clear_removed(con, conf, cfg, name, key, old, new, removed):
    """map_tv's route half: refuse while the TV is on; take removed MACs off the disabled route.

    The rewritten route lists only TVs that stay mapped (the rest of its list, or one of them), never the
    placeholder again; with no other TV mapped there is nothing safe to list, so that is refused
    (``last_mapping``). The route is checked whole before the write and after it (shape, tunnel, the exact
    list, still disabled) against the mapping as it will be. Returns True when it was rewritten."""
    route = _find(con.traffic_routes(), cfg.route_id)
    if route is None:
        return False
    targets = _client_macs(route) or set()
    if route.get("enabled") and targets & old:
        raise Refusal("tv_is_on")
    if route.get("enabled") or not targets & removed:
        return False
    mapped = mapped_macs(cfg, conf)
    if route_problem(route, cfg, conf, mapped):
        raise Refusal("route_invalid")
    after = (mapped - old) | new
    keep = (targets - removed) & after
    left = keep or ({min(after)} if after else set())
    if not left:
        raise Refusal("last_mapping")
    body = {**route, "enabled": False, "target_devices": [{"client_mac": m, "type": "CLIENT"} for m in sorted(left)]}
    try:
        con.put_traffic_route(body)
    except UnifiError as exc:
        raise Refusal("remap_unconfirmed" if exc.maybe_sent else exc.code) from None
    trial = RouteConfig(name=name, route_id=cfg.route_id, iface_id=cfg.iface_id, placeholder_mac="")
    try:
        back = _find(con.traffic_routes(), cfg.route_id)
    except UnifiError:
        raise Refusal("remap_unconfirmed") from None
    if (back is None or back.get("enabled") is not False or _client_macs(back) != left
            or route_problem(back, trial, conf, after)):
        raise Refusal("remap_unconfirmed")
    _bump(name)
    return True
