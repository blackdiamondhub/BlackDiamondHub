"""Store one ``gateway.egress_report`` chunk.

One transaction per chunk. The ``(boot, seq)`` ledger makes a resend a
no-op (409, which the gateway treats as delivered); the ledger keeps counts
only. Rows are attributed by their own app / install / version / digest,
stamped by the gateway when the connection was made, and grouped per
hub-local day.

Everything stored is capped, so storage stays bounded whatever an app (or a
broken gateway) sends. The hard caps count every row, named or not:
- 300 keys per app and 20,000 per hub each day (``APP_KEYS``, ``HUB_KEYS``).
  The last ``APP_FOLD_ROOM`` / ``HUB_FOLD_ROOM`` of each are kept for
  ``(other)`` rows, so past the named share a row folds into that app's
  ``(other)`` row (counted on a "folded" gap); past the whole cap it is only a
  count on a "dropped" gap (no names). The gateway's own placeholder apps
  (``(unmapped)``) are capped the same way under their own name;
- domains per app, and notices per app each day (``egress.notices``).
A purge never gives keys back: the caps count what was stored that day.

A row outside the 8-day window, from before an app's confirmed "delete data",
or reporting a connection made to a non-public address (the gateway never
makes one, so the row can't be trusted) is dropped on its own, never the
whole chunk; each is counted on its own gap kind. The gateway's spill and
overflow are stored as their own kinds and never added together.
Names and addresses go only into these tables: nothing here logs them.
"""
import ipaddress
import logging
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from hub import quiet_hours

from . import baseline, notices, psl, regroup, schema, slots
from . import names as N
from .models import (
    GAP_DROPPED, GAP_FOLDED, GAP_LOST, GAP_OVERFLOW, GAP_REJECTED, GAP_RESTART, GAP_SPILL, NEW, OK, EgressCount,
    EgressDomain, EgressHost, EgressPurge, EgressState, GatewayGap, GatewayReport,
)

log = logging.getLogger(__name__)

APP_KEYS = 300  # keys per app per day, (other) rows included
HUB_KEYS = 20000  # keys per hub per day, (other) rows included
APP_FOLD_ROOM = 32  # of APP_KEYS, kept for (other) rows (kind x outcome x build)
HUB_FOLD_ROOM = 1000  # of HUB_KEYS, kept for (other) rows
APP_DOMAINS = 2000
DOMAIN_DAY = datetime(1970, 1, 1).date()
PAUSE = 3600
EPOCH = datetime(1970, 1, 1, tzinfo=dt_timezone.utc)
PRIVATE = "private_addr"


class Duplicate(Exception):
    pass


def _at(seconds):
    return EPOCH + timedelta(seconds=seconds)


def _reserve(scope, day, cap):
    """Take one key under ``cap`` for (scope, day): True if there was room.
    Atomic across concurrent ingests (the UPDATE re-checks under the row lock)."""
    EgressCount.objects.get_or_create(scope=scope, day=day)
    return EgressCount.objects.filter(scope=scope, day=day, keys__lt=cap).update(keys=F("keys") + 1) == 1


def _release(scope, day):
    EgressCount.objects.filter(scope=scope, day=day, keys__gt=0).update(keys=F("keys") - 1)


def _take(scopes, day):
    """Reserve a key in every (scope, cap) or none: the scopes taken, or None."""
    took = []
    for scope, cap in scopes:
        if not _reserve(scope, day, cap):
            for s in took:
                _release(s, day)
            return None
        took.append(scope)
    return took


def _merge(obj, r, first, last):
    addrs = list(obj.addrs or [])
    for a in r["addrs"]:
        if len(addrs) >= 8:
            break
        if a not in addrs:
            addrs.append(a)
    EgressHost.objects.filter(pk=obj.pk).update(
        conns=F("conns") + r["conns"], up=F("up") + r["up"], down=F("down") + r["down"],
        first_seen=min(obj.first_seen, first), last_seen=max(obj.last_seen, last), addrs=sorted(addrs),
        mismatch=obj.mismatch or r["mismatch"], ech=obj.ech or r["ech"])


def _fold(key):
    return {**key, "host": N.OTHER, "sni": N.OTHER, "port": 0}


def _scopes(key):
    """The two counters every row takes a key in, with the limit for this kind
    of row: named rows stop short of the cap, leaving room for (other)."""
    app = key["app_id"]
    if key["host"] == N.OTHER:
        return ((f"app:{app}", APP_KEYS), ("hub", HUB_KEYS))
    return ((f"app:{app}", APP_KEYS - APP_FOLD_ROOM), ("hub", HUB_KEYS - HUB_FOLD_ROOM))


def public_address(value):
    """The gateway's own rule for where it may connect (bdh-supervisor
    ``gateway.public_address``): a global unicast address."""
    try:
        ip = ipaddress.ip_address(str(value).split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def _put(r, key, domain, first, last):
    """Merge into ``key``'s row, or make it under its caps. False when there's no room."""
    obj = EgressHost.objects.select_for_update().filter(**key).first()
    if obj is not None:
        _merge(obj, r, first, last)
        return True
    took = _take(_scopes(key), key["day"])
    if took is None:
        return False
    try:
        with transaction.atomic():
            EgressHost.objects.create(**key, domain=domain, addrs=sorted(r["addrs"])[:8], conns=r["conns"],
                                      up=r["up"], down=r["down"], first_seen=first, last_seen=last,
                                      mismatch=r["mismatch"], ech=r["ech"])
    except IntegrityError:  # a concurrent ingest made it first: give the slots back, merge
        for scope in took:
            _release(scope, key["day"])
        _merge(EgressHost.objects.select_for_update().get(**key), r, first, last)
    return True


def _store(r, key, domain, first, last):
    """Store one row: under its own key, else folded into (other). Returns the
    key it went under, or None when even (other) is full (then it is only a
    count on a "dropped" gap)."""
    if _put(r, key, domain, first, last):
        return key
    if key["host"] == N.OTHER:
        return None
    folded = _fold(key)
    return folded if _put(r, folded, N.OTHER, first, last) else None


def _trusted(r):
    """True when the row can be stored (it may be changed in place). A refusal
    to go to a local address keeps no address at all; any other row naming a
    non-public peer is refused (the gateway never connects to one)."""
    if r["outcome"] == PRIVATE:
        r["addrs"] = []
        return True
    return all(public_address(a) for a in r["addrs"])


def _domain(app_id, domain, first, last, base, now, create=True):
    dom = EgressDomain.objects.select_for_update().filter(app_id=app_id, domain=domain).first()
    if dom is not None:
        if last > dom.last_seen:
            EgressDomain.objects.filter(pk=dom.pk).update(last_seen=last)
        return
    if not create:
        return
    if not _reserve(f"domains:{app_id}", DOMAIN_DAY, APP_DOMAINS):
        return  # past the cap: the rows still show (as their hosts), with no status or notice
    status = baseline.status_for(app_id, domain, base)
    try:
        with transaction.atomic():
            EgressDomain.objects.create(app_id=app_id, domain=domain, status=status, first_seen=first,
                                        last_seen=last)
    except IntegrityError:
        _release(f"domains:{app_id}", DOMAIN_DAY)
        return
    if status == NEW:
        notices.raise_new_domain(app_id, domain, pushable=True, now=now)


def _gaps(env, fresh_boot, epoch_now):
    # Times from the gateway clamped to what the report keeps: a lost stretch
    # from weeks ago (a long outage) or a broken clock isn't a date to show.
    lo, hi = epoch_now - schema.ROW_PAST, max(env["sealed_at"], epoch_now)

    def at(seconds):
        return _at(min(max(lo, seconds), hi))

    for entry in env["lost"]:
        GatewayGap.objects.create(kind=GAP_LOST, start=at(entry["from"]), end=at(entry["to"]),
                                  conns=entry["conns"])
    at_seal = _at(env["sealed_at"])
    spilled = (env["spill"] or {}).get("conns", 0)
    if spilled:  # counted while the hub was away, never named
        GatewayGap.objects.create(kind=GAP_SPILL, start=at_seal, end=at_seal, conns=spilled)
    if env["overflow"]:  # the gateway's table overflowed
        GatewayGap.objects.create(kind=GAP_OVERFLOW, start=at_seal, end=at_seal, conns=env["overflow"])
    if fresh_boot is not None:
        GatewayGap.objects.create(kind=GAP_RESTART, start=fresh_boot, end=_at(env["sealed_at"]))


def _flag(app, host, r, domain, base, first, last, now, pending=False):
    """What one stored (not folded) named row raises. ``pending``: stored
    under the group it had, which a regroup under way will move it out of; it
    takes no slot (the regroup gives it its group in its turn)."""
    if r["outcome"] == OK:
        _domain(app, domain, first, last, base, now, create=not pending)
    if r["mismatch"] and r["sni"] not in N.SENTINELS:
        notices.raise_mismatch(app, domain, host, r["sni"], pushable=app in base, now=now)
    if r["outcome"] == PRIVATE and not N.is_ip(host):
        # A name that led to a local or non-public address. An address the
        # app gave itself is only listed (Didn't connect).
        notices.raise_local_name(app, domain, host, pushable=app in base, now=now)


def ingest(env, now=None, counts=None):
    """Store a validated chunk. Returns the reply's ``result``; raises Duplicate.
    ``counts`` (a dict, if given) gets ``rejected``: connections refused as
    reported to a non-public address (a count, for the audit log; never names)."""
    now = now or timezone.now()
    epoch_now = int(now.timestamp())
    tz = quiet_hours.site_tz()
    with transaction.atomic():
        # Locked for the chunk: turning reports off waits for a chunk in
        # flight, and no chunk is stored after the switch has committed.
        state = EgressState.locked()
        known_boot = GatewayReport.objects.filter(boot=env["boot"]).exists()
        previous = None if known_boot else GatewayReport.objects.order_by("-received").first()
        try:
            with transaction.atomic():
                GatewayReport.objects.create(
                    boot=env["boot"], seq=env["seq"], sealed_at=_at(env["sealed_at"]), received=now,
                    rev=env["rev"], rows=len(env["rows"]) if state.reporting else 0,
                    conns=sum(r["conns"] for r in env["rows"]), overflow=env["overflow"], spill=env["spill"],
                    lost=env["lost"], stats=env["stats"], paused=env["paused"])
        except IntegrityError:
            raise Duplicate() from None
        if not state.reporting:
            return {"ack": env["seq"], "pause": PAUSE}
        _gaps(env, previous.received if previous is not None and previous.boot != env["boot"] else None, epoch_now)
        # Mid-regroup (a new Public Suffix List), a name already stored stays
        # in its group until the regroup moves it: ingest takes no slot ahead
        # of the regroup's order (listed names first).
        pending = regroup.stored_groups(state, [(r["app"], r["host"]) for r in env["rows"]])
        # Groups a regroup emptied of their slot: a name of their own takes
        # one only if there's room, else it folds, as any name at the cap does.
        given = slots.given({r["app"] for r in env["rows"]}) if state.psl_sha != regroup.list_sha() else set()
        base = baseline.current()
        # Only a confirmed purge drops rows: one still being asked for may not happen.
        purged = dict(EgressPurge.objects.filter(purged_at__isnull=False).values_list("app_id", "purged_at"))
        stale = []
        folded, dropped, rejected = {}, {}, 0
        for r in env["rows"]:
            if not schema.in_window(r, epoch_now):
                stale.append(r)
                continue
            if not _trusted(r):
                rejected += r["conns"]
                continue
            app, host = r["app"], r["host"]
            first, last = _at(r["first"]), _at(r["last"])
            if app in purged and first < purged[app]:
                continue  # from before the admin deleted the app's data
            day = _at(r["hour"] * 3600).astimezone(tz).date()
            domain = pending.get((app, host)) or (psl.domain_of(host) if host not in N.SENTINELS else host)
            key = {"app_id": app, "install": r["install"], "version": r["version"], "digest": r["digest"],
                   "day": day, "kind": r["kind"], "host": host, "sni": r["sni"], "port": r["port"],
                   "outcome": r["outcome"]}
            if (app, domain) in given and (app, host) not in pending and not slots.claim(app, domain):
                stored = _store(r, _fold(key), N.OTHER, first, last)
            else:
                stored = _store(r, key, domain, first, last)
            if stored is None:
                dropped[app] = dropped.get(app, 0) + r["conns"]
                continue
            if stored is not key and host != N.OTHER:
                folded[app] = folded.get(app, 0) + r["conns"]
            # Folded rows and the gateway's own placeholders raise nothing: a
            # cap must also bound the notices.
            if stored is key and app not in N.APP_SENTINELS and host not in N.SENTINELS:
                _flag(app, host, r, domain, base, first, last, now, pending=(app, host) in pending)
        at = _at(env["sealed_at"])
        for kind, per_app in ((GAP_FOLDED, folded), (GAP_DROPPED, dropped)):
            for app, conns in per_app.items():
                GatewayGap.objects.create(kind=kind, start=at, end=at, app_id=app[:64], conns=conns)
        if rejected:
            GatewayGap.objects.create(kind=GAP_REJECTED, start=at, end=at, conns=rejected)
            log.warning("refused %d connection(s) reported as made to a non-public address", rejected)
            if counts is not None:
                counts["rejected"] = rejected
        if stale:
            # Times clamped to the chunk's window: a row far in the future isn't a date to show.
            lo, hi = epoch_now - schema.ROW_PAST, env["sealed_at"]
            GatewayGap.objects.create(kind=GAP_LOST, start=_at(min(max(lo, min(r["first"] for r in stale)), hi)),
                                      end=_at(min(max(lo, max(r["last"] for r in stale)), hi)),
                                      conns=sum(r["conns"] for r in stale))
    return {"ack": env["seq"]}
