"""The broker ops ``network_routes.status`` and ``network_routes.set`` and the action-ticket check.

``set`` runs in three steps (design rev 4, code-review check 1):

1. outside any transaction: the grant, the payload's shape, the current config version and the admin's
   action ticket for exactly ``{route, tv, on, cfg}`` by this install, token generation and visitor;
2. one committed transaction, under the DB deadline: the ticket's expiry, the admin's live authority
   (``principals.hold``: session, role, wall-screen lease), its spend (``TicketUse``) and a ``RouteOp``
   journal row (``spent``), so a replay is refused and the attempt is on record before UniFi is called;
3. :func:`netroutes.core.execute`: everything again under the site lock, then UniFi.
"""
import re
import time
from datetime import datetime
from datetime import timezone as dt_tz

from django.db import IntegrityError, OperationalError, transaction
from django.utils import timezone

from . import core, siteconf
from .models import RouteConfig, RouteOp

OP_SET = "network_routes.set"
OP_STATUS = "network_routes.status"
RID_RE = re.compile(r"[A-Za-z0-9._:-]{1,64}")
#: A set names a TV by its key, never a MAC or a UniFi id: anything else in the payload is refused.
SET_KEYS = frozenset({"route", "tv", "on", "ticket", "vid", "request_id"})

#: core.Refusal codes the app sees as they are; anything else from UniFi is ``unifi_error``.
PASS_THROUGH = frozenset({"authority_changed", "config_changed", "busy", "route_invalid", "stopped",
                          "not_configured"})


def _route(payload):
    from bdh_sdk.network_routes import permission

    name = payload.get("route")
    try:
        perm = permission(name)
    except ValueError:
        raise _err("invalid", "route must be a route name") from None
    return name, perm


def _err(code, message):
    from broker.rpc import OpError

    return OpError(code, message)


def _grant(grants, perm):
    if perm not in grants:
        raise _err("forbidden", f"needs the {perm!r} permission")


def _app(install, name):
    """Only the app site.toml names for the route (``app``, default ``device_control``) may call it: another
    install with the same grant is refused."""
    conf = siteconf.get(name)
    if conf is not None and install.app_id != conf.app:
        raise _err("forbidden", "this route belongs to another app")


def _cfg_version(name):
    return RouteConfig.objects.filter(name=name).values_list("cfg_version", flat=True).first() or 0


def normal_args(args, cfg):
    """The ticket's args: ``{route, tv, on}`` exactly (``on`` a real bool) plus the config version."""
    from bdh_sdk.network_routes import action_args

    if not isinstance(args, dict) or set(args) != {"route", "tv", "on"}:
        raise ValueError("args")
    return {**action_args(args["route"], args["tv"], args["on"]), "cfg": cfg}


def check_action(install, args):
    """The ticket mint's check (``broker.ticket_views.register_action``): an action ticket is minted only
    for a toggle TV of a configured route the app is granted, while changes are allowed."""
    from broker.ticket_views import Refused
    from bdh_sdk.network_routes import permission

    name = args.get("route") if isinstance(args, dict) else None
    norm = normal_args(args, 0)
    if permission(name) not in install.grants:
        raise Refused("not_granted")
    conf = siteconf.get(name)
    if conf is not None and install.app_id != conf.app:
        raise Refused("not_granted")
    cfg = RouteConfig.objects.filter(name=name).first()
    tv = conf.tv(norm["tv"]) if conf else None
    if tv is None or tv.mode != "toggle" or cfg is None or not cfg.tvs.filter(key=tv.key).exists():
        raise Refused("not_found", 404)
    if not core.ready(cfg):
        raise Refused("not_configured", 409)
    if not cfg.writes_enabled:
        raise Refused("stopped", 409)
    return {**norm, "cfg": cfg.cfg_version}


def status(install, grants, payload):
    name, perm = _route(payload)
    _grant(grants, perm)
    _app(install, name)
    return core.status(name)


def set_route(install, grants, payload):
    """Turn one TV on or off. Answers only ``{route, result, seq}``: the page reads the status again
    (ordered by ``seq``) instead of trusting a status taken after a write that may not have landed."""
    from appliances.control import principals
    from appliances.control.consumer import _gen
    from broker import tickets
    from broker.models import TicketUse

    deadline = time.monotonic() + core.BUDGET
    name, perm = _route(payload)
    _grant(grants, perm)
    _app(install, name)
    if set(payload) - SET_KEYS:
        raise _err("invalid", "only route, tv, on, ticket, vid and request_id")
    rid, ticket, vid = payload.get("request_id"), payload.get("ticket"), payload.get("vid")
    if not isinstance(rid, str) or not RID_RE.fullmatch(rid) or not isinstance(ticket, str) or not ticket:
        raise _err("invalid", "request_id and ticket are required")
    try:
        args = normal_args({k: payload.get(k) for k in ("route", "tv", "on")}, _cfg_version(name))
    except (ValueError, TypeError):
        raise _err("invalid", "tv must be a TV key and on true or false") from None
    gen = _gen(install)
    try:
        claim = tickets.verify_action(ticket, app_id=install.app_id, install_pk=install.pk, generation=gen,
                                      vid=vid if isinstance(vid, str) else "", op=OP_SET, args=args,
                                      request_id=rid)
    except tickets.BadTicket:
        raise _err("bad_ticket", "the action ticket isn't valid for this change") from None
    bad = _err("bad_ticket", "the action ticket isn't valid for this change")
    try:
        with transaction.atomic(), core.db_deadline(deadline - core.UNIFI_RESERVE):
            if timezone.now().timestamp() > claim.expires or TicketUse.objects.filter(pk=claim.tid_hash).exists():
                raise bad
            # Live authority before the ticket is spent: an admin who has since signed out, been demoted or
            # lost the wall-screen lease can't burn it (or reach UniFi). The rows stay held until the spend
            # commits; execute() checks again under the site lock.
            try:
                principals.hold(claim.sk, claim.uid, principals.ADMIN)
            except principals.Gone:
                raise _err("authority_changed", "the admin is no longer signed in here") from None
            # Two replays at once both pass the exists() check; the primary key lets one insert win and the
            # other fails here (IntegrityError), so it is refused the same way.
            TicketUse.objects.create(tid_hash=claim.tid_hash, app_id=install.app_id, kind="action",
                                     expires=datetime.fromtimestamp(claim.expires + 5, tz=dt_tz.utc))
            op = RouteOp.objects.create(route=name, kind="set", tv=args["tv"], on=args["on"], user_id=claim.uid,
                                        app_id=install.app_id, install_pk=install.pk, generation=str(gen),
                                        request_id=rid, cfg_version=args["cfg"], state="spent")
    except IntegrityError:
        raise bad from None
    except OperationalError:
        # A row wait (ticket, session, lease, user) ran past the DB deadline: nothing spent, nothing sent.
        raise _err("busy", "busy") from None
    caller = core.Caller(install=install, generation=gen, sk=claim.sk, uid=claim.uid)
    try:
        done = core.execute(op.pk, caller, args, deadline=deadline)
    except core.Refusal as exc:
        code = exc.code if exc.code in PASS_THROUGH else "unifi_error"
        raise _err(code, exc.code) from None
    return {"route": name, "result": done["result"], "seq": done.get("seq")}


def register():
    """The ticket mint's check (the two ops are in ``broker.rpc.OPS``)."""
    from broker import ticket_views

    ticket_views.register_action(OP_SET, check_action)
