"""Store one ``gateway.egress_report`` chunk.

One transaction per chunk. The ``(boot, seq)`` ledger makes a resend a
no-op (409, which the gateway treats as delivered). Rows are attributed by
their own app / install / version / digest, stamped by the gateway when the
connection was made, and grouped per hub-local day. Key counts are capped per
app and per hub each day; past a cap a row folds into that app's ``(other)``
row, so storage stays bounded whatever an app does. Names and addresses go
only into these tables: nothing here logs them.
"""
import logging
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from hub import quiet_hours

from . import baseline, notices, psl
from . import names as N
from .models import (
    GAP_LOST, GAP_OVERFLOW, GAP_RESTART, NEW, OK, EgressCount, EgressDomain, EgressHost,
    EgressState, GatewayGap, GatewayReport,
)

log = logging.getLogger(__name__)

APP_KEYS = 300
HUB_KEYS = 20000
APP_DOMAINS = 2000
DOMAIN_DAY = datetime(1970, 1, 1).date()
PAUSE = 3600
EPOCH = datetime(1970, 1, 1, tzinfo=dt_timezone.utc)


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


def _store(r, key, domain, first, last):
    """Upsert one row under the caps. Returns the key it was stored under."""
    obj = EgressHost.objects.select_for_update().filter(**key).first()
    if obj is not None:
        _merge(obj, r, first, last)
        return key
    real = key["host"] != N.OTHER
    app_scope, day = f"app:{key['app_id']}", key["day"]
    took = []
    if real:
        if _reserve(app_scope, day, APP_KEYS - 1):  # one slot stays for (other)
            took.append(app_scope)
            if _reserve("hub", day, HUB_KEYS):
                took.append("hub")
            else:
                _release(app_scope, day)
                took = []
        if not took:
            key, domain = _fold(key), N.OTHER
            obj = EgressHost.objects.select_for_update().filter(**key).first()
            if obj is not None:
                _merge(obj, r, first, last)
                return key
    try:
        with transaction.atomic():
            EgressHost.objects.create(**key, domain=domain, addrs=sorted(r["addrs"])[:8], conns=r["conns"],
                                      up=r["up"], down=r["down"], first_seen=first, last_seen=last,
                                      mismatch=r["mismatch"], ech=r["ech"])
    except IntegrityError:  # a concurrent ingest made it first: give the slot back, merge
        for scope in took:
            _release(scope, day)
        obj = EgressHost.objects.select_for_update().get(**key)
        _merge(obj, r, first, last)
    return key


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


def _gaps(env, fresh_boot):
    for entry in env["lost"]:
        GatewayGap.objects.create(kind=GAP_LOST, start=_at(entry["from"]), end=_at(entry["to"]),
                                  conns=entry["conns"])
    spilled = env["spill"]["conns"]
    if env["overflow"] or spilled:
        at = _at(env["sealed_at"])
        GatewayGap.objects.create(kind=GAP_OVERFLOW, start=at, end=at, conns=spilled + env["overflow"])
    if fresh_boot is not None:
        GatewayGap.objects.create(kind=GAP_RESTART, start=fresh_boot, end=_at(env["sealed_at"]))


def ingest(env, now=None):
    """Store a validated chunk. Returns the reply's ``result``; raises Duplicate."""
    now = now or timezone.now()
    tz = quiet_hours.site_tz()
    state = EgressState.get()
    with transaction.atomic():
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
        _gaps(env, previous.received if previous is not None and previous.boot != env["boot"] else None)
        base = baseline.current()
        for r in env["rows"]:
            first, last = _at(r["first"]), _at(r["last"])
            day = _at(r["hour"] * 3600).astimezone(tz).date()
            host = r["host"]
            domain = psl.domain_of(host) if host not in N.SENTINELS else host
            key = {"app_id": r["app"], "install": r["install"], "version": r["version"], "digest": r["digest"],
                   "day": day, "kind": r["kind"], "host": host, "sni": r["sni"], "port": r["port"],
                   "outcome": r["outcome"]}
            stored = _store(r, key, domain, first, last)
            app = r["app"]
            if app in N.APP_SENTINELS:
                continue
            if r["outcome"] == OK and stored["host"] not in N.SENTINELS:
                _domain(app, psl.domain_of(stored["host"]), first, last, base, now)
            if r["mismatch"] and host not in N.SENTINELS and r["sni"] not in N.SENTINELS:
                notices.raise_mismatch(app, psl.domain_of(host), host, r["sni"], pushable=app in base, now=now)
    return {"ack": env["seq"]}
