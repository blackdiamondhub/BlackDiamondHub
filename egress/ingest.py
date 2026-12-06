"""Store one ``gateway.egress_report`` chunk.

One transaction per chunk. The ``(boot, seq)`` ledger makes a resend a
no-op (409, which the gateway treats as delivered); the ledger keeps counts
only. Rows are attributed by their own app / install / version / digest,
stamped by the gateway when the connection was made, and grouped per
hub-local day.

Everything stored is capped, so storage stays bounded whatever an app (or a
broken gateway) sends:
- named keys per app and per hub each day; past a cap a row folds into that
  app's ``(other)`` row;
- ``(other)`` keys per app and per hub each day; past those the row is kept
  only as a count on an overflow gap (no names);
- domains per app, and notices per app each day (``egress.notices``).

A row outside the 8-day window, or from before an app's "delete data", is
dropped on its own (the first counted as lost), never the whole chunk.
Names and addresses go only into these tables: nothing here logs them.
"""
import logging
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from hub import quiet_hours

from . import baseline, notices, psl, schema
from . import names as N
from .models import (
    GAP_LOST, GAP_OVERFLOW, GAP_RESTART, NEW, OK, EgressCount, EgressDomain, EgressHost, EgressPurge, EgressState,
    GatewayGap, GatewayReport,
)

log = logging.getLogger(__name__)

APP_KEYS = 300  # named keys per app per day
HUB_KEYS = 20000  # named keys per hub per day
APP_FOLDS = 32  # (other) keys per app per day (kind x outcome x build)
HUB_FOLDS = 1000  # (other) keys per hub per day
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
    app = key["app_id"]
    if key["host"] == N.OTHER:
        return ((f"fold:{app}", APP_FOLDS), ("fold:hub", HUB_FOLDS))
    return ((f"app:{app}", APP_KEYS), ("hub", HUB_KEYS))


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
    count on the chunk's overflow gap)."""
    if _put(r, key, domain, first, last):
        return key
    if key["host"] == N.OTHER:
        return None
    folded = _fold(key)
    return folded if _put(r, folded, N.OTHER, first, last) else None


def _domain(app_id, domain, first, last, base, now):
    dom = EgressDomain.objects.select_for_update().filter(app_id=app_id, domain=domain).first()
    if dom is not None:
        if last > dom.last_seen:
            EgressDomain.objects.filter(pk=dom.pk).update(last_seen=last)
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
    spilled = (env["spill"] or {}).get("conns", 0)
    if env["overflow"] or spilled:
        at = _at(env["sealed_at"])
        GatewayGap.objects.create(kind=GAP_OVERFLOW, start=at, end=at, conns=spilled + env["overflow"])
    if fresh_boot is not None:
        GatewayGap.objects.create(kind=GAP_RESTART, start=fresh_boot, end=_at(env["sealed_at"]))


def _flag(app, host, r, domain, base, first, last, now):
    """What one stored (not folded) named row raises."""
    if r["outcome"] == OK:
        _domain(app, domain, first, last, base, now)
    if r["mismatch"] and r["sni"] not in N.SENTINELS:
        notices.raise_mismatch(app, domain, host, r["sni"], pushable=app in base, now=now)
    if r["outcome"] == PRIVATE and not N.is_ip(host):
        # A name that led to a local or non-public address. An address the
        # app gave itself is only listed (Didn't connect).
        notices.raise_local_name(app, domain, host, now=now)


def ingest(env, now=None):
    """Store a validated chunk. Returns the reply's ``result``; raises Duplicate."""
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
        base = baseline.current()
        purged = dict(EgressPurge.objects.values_list("app_id", "purged_at"))
        dropped, stale = 0, []
        for r in env["rows"]:
            if not schema.in_window(r, epoch_now):
                stale.append(r)
                continue
            app, host = r["app"], r["host"]
            first, last = _at(r["first"]), _at(r["last"])
            if app in purged and first < purged[app]:
                continue  # from before the admin deleted the app's data
            day = _at(r["hour"] * 3600).astimezone(tz).date()
            domain = psl.domain_of(host) if host not in N.SENTINELS else host
            key = {"app_id": app, "install": r["install"], "version": r["version"], "digest": r["digest"],
                   "day": day, "kind": r["kind"], "host": host, "sni": r["sni"], "port": r["port"],
                   "outcome": r["outcome"]}
            stored = _store(r, key, domain, first, last)
            if stored is None:
                dropped += r["conns"]
                continue
            # Folded rows and the gateway's own placeholders raise nothing: a
            # cap must also bound the notices.
            if stored is key and app not in N.APP_SENTINELS and host not in N.SENTINELS:
                _flag(app, host, r, domain, base, first, last, now)
        if dropped:
            at = _at(env["sealed_at"])
            GatewayGap.objects.create(kind=GAP_OVERFLOW, start=at, end=at, conns=dropped)
        if stale:
            # Times clamped to the chunk's window: a row far in the future isn't a date to show.
            lo, hi = epoch_now - schema.ROW_PAST, env["sealed_at"]
            GatewayGap.objects.create(kind=GAP_LOST, start=_at(min(max(lo, min(r["first"] for r in stale)), hi)),
                                      end=_at(min(max(lo, max(r["last"] for r in stale)), hi)),
                                      conns=sum(r["conns"] for r in stale))
    return {"ack": env["seq"]}
