"""Keep stored domains grouped by the Public Suffix List the hub runs with.

The vendored list changes with a hub release (the monthly update PR). The
regroup then runs in bounded batches (``BATCH`` distinct names each, in
(app, host) order), each one its own transaction under the ``EgressState``
lock, which is released between batches so ingest is never held up for long.
``EgressState.regroup_sha`` and the (``regroup_app``, ``regroup_host``)
cursor make it resumable: a crash or a deadline loses at most the batch in
flight (rolled back), and redoing a batch changes nothing (a name already in
its new group isn't moved). The waker runs batches for up to ``TICK_BUDGET``
seconds a tick. Ingest regroups only its own chunk's names first, so a name
seen mid-regroup lands where it belongs without waiting for the rest. Per name:

1. the baseline's own names (kept raw in ``baseline["hosts"]``) are grouped
   again, so a 304 from the catalog still leaves the right groups;
2. each stored row's domain is worked out again from its host;
3. a domain that appears inherits a status from where its names came from:
   ``catalog`` if the regrouped baseline lists it for the app, else the best
   of its sources (Looks fine keeps who and when). It never raises a notice:
   nothing new was seen;
4. open notices follow their names; a New notice whose domain is now listed
   is settled;
5. a group that splits off takes a slot under the app's domain cap, the
   same way ingest does; past the cap its names fold into `(other)`.

``EgressState.psl_sha`` records the list it was done with; until it equals
the list in use, the catalog refresh waits (``baseline.refresh``).
"""
import functools
import logging
import time

from django.db import transaction
from django.utils import timezone

from . import names as N
from . import psl
from .models import (
    CATALOG, NEW, NEW_DOMAIN, REVIEWED, UNSEEDED, EgressDomain, EgressHost, EgressNotice, EgressState,
)

log = logging.getLogger(__name__)

RANK = {UNSEEDED: 0, NEW: 1, CATALOG: 2, REVIEWED: 3}
BATCH = 1000  # distinct (app, host) names per transaction
TICK_BUDGET = 20.0  # seconds of batches per waker tick


@functools.lru_cache(maxsize=1)
def list_sha():
    return psl.list_sha256()


def clear_cache():
    list_sha.cache_clear()
    psl._rules.cache_clear()


def group_baseline(raw):
    """``{app: sorted(domains)}`` from the baseline's raw names, with this list."""
    hosts = raw.get("hosts")
    if not isinstance(hosts, dict):
        hosts = raw.get("apps") or {}
    return {app: sorted({psl.domain_of(h) for h in names}) for app, names in hosts.items()}


def done(state=None):
    """True when the stored domains are grouped with the list in use."""
    state = state or EgressState.get()
    return state.psl_sha == list_sha()


def prepare(state):
    """Inside the caller's lock: start a regroup for the list in use if one
    isn't under way (the baseline's own names first, so ingest and the catalog
    settle against the new groups at once). Cheap: no stored rows are read."""
    sha = list_sha()
    if state.psl_sha == sha or state.regroup_sha == sha:
        return
    raw = state.baseline or {}
    if raw.get("apps") is not None or raw.get("hosts") is not None:
        state.baseline = {**raw, "apps": group_baseline(raw), "psl": sha}
    # psl_sha is cleared until the pass ends: a list that changes back
    # mid-way still gets a full pass (some names already moved).
    state.psl_sha, state.regroup_sha, state.regroup_app, state.regroup_host = "", sha, "", ""
    state.save(update_fields=["baseline", "psl_sha", "regroup_sha", "regroup_app", "regroup_host"])


def chunk(state, pairs, now=None):
    """Inside ingest's lock, mid-regroup: regroup just the chunk's own
    (app, host) names before it is stored. Bounded by the chunk."""
    if state.psl_sha == list_sha():
        return
    prepare(state)
    _apply(_moves(pairs), _base(state), now or timezone.now())


def ensure(budget=None, batch=None):
    """Advance the regroup (the waker): batches of ``batch`` names (``BATCH``),
    each its own transaction under the lock, until done or ``budget`` seconds
    (``TICK_BUDGET``) have gone; at least one batch. Returns True when it did
    any work."""
    batch = batch or BATCH
    budget = TICK_BUDGET if budget is None else budget
    with transaction.atomic():
        state = EgressState.locked()
        if state.psl_sha == list_sha():
            return False
        prepare(state)
    deadline = time.monotonic() + budget
    while not _step(batch):
        if time.monotonic() >= deadline:
            break
    return True


def _step(batch):
    """One batch. True when the regroup is finished."""
    sha = list_sha()
    with transaction.atomic():
        state = EgressState.locked()
        if state.psl_sha == sha:
            return True
        if state.regroup_sha != sha:  # the list changed again under way: start over
            prepare(state)
        now = timezone.now()
        app, host = state.regroup_app, state.regroup_host
        # A row-value comparison: an index range scan on (app_id, host), so a
        # batch reads only its own names however many rows are kept.
        pairs = list(EgressHost.objects.extra(where=["(app_id, host) > (%s, %s)"], params=[app, host])
                     .exclude(host__in=N.SENTINELS)
                     .order_by("app_id", "host").values_list("app_id", "host").distinct()[:batch])
        if pairs:
            _apply(_moves(pairs), _base(state), now)
            state.regroup_app, state.regroup_host = pairs[-1]
            state.save(update_fields=["regroup_app", "regroup_host"])
            return False
        _settle_listed(_base(state), now)
        state.psl_sha, state.regroup_app, state.regroup_host = sha, "", ""
        state.save(update_fields=["psl_sha", "regroup_app", "regroup_host"])
        log.info("regrouped the stored domains for a new Public Suffix List")
        return True


def _base(state):
    return {app: set(d) for app, d in ((state.baseline or {}).get("apps") or {}).items()}


def _moves(pairs):
    """(app, old domain) -> {new domain: {hosts}} for the rows of ``pairs``
    whose stored domain isn't the one this list gives."""
    by_app = {}
    for app_id, host in pairs:
        if host not in N.SENTINELS:
            by_app.setdefault(app_id, set()).add(host)
    moves = {}
    for app_id, hosts in by_app.items():
        rows = (EgressHost.objects.filter(app_id=app_id, host__in=hosts)
                .values_list("host", "domain").distinct())
        for host, old in rows:
            new = psl.domain_of(host)
            if new != old:
                moves.setdefault((app_id, old), {}).setdefault(new, set()).add(host)
    return moves


def _apply(moves, base, now):
    from . import ingest  # ingest imports this module

    day = ingest.DOMAIN_DAY
    for (app_id, old), news in moves.items():
        moving = set().union(*news.values())
        src = EgressDomain.objects.select_for_update().filter(app_id=app_id, domain=old).first()
        still = EgressHost.objects.filter(app_id=app_id, domain=old).exclude(host__in=moving).exists()
        gone = src is not None and not still and src.status != REVIEWED
        if gone:
            # Its slot is free for what it splits into (a decision, Looks fine, stays).
            src.delete()
            ingest._release(f"domains:{app_id}", day)
        placed = {}
        for new in sorted(news):
            # A new group takes a slot through the same cap as ingest; past the
            # cap its names fold into (other), as ingest folds them.
            if _inherit(app_id, new, src, base, now):
                EgressHost.objects.filter(app_id=app_id, domain=old, host__in=news[new]).update(domain=new)
                placed[new] = True
            else:
                _fold_hosts(app_id, old, news[new])
                placed[new] = False
        if src is not None:
            first = next((d for d in sorted(news) if placed[d]), N.OTHER)
            # Open notices follow their names (a mismatch keeps its host); a
            # name folded into (other) takes its notice there.
            for n in EgressNotice.objects.filter(app_id=app_id, domain=old, acked_at__isnull=True):
                target = psl.domain_of(n.host) if n.host and n.host not in N.SENTINELS else first
                if target in placed and not placed[target]:
                    target = N.OTHER
                elif target not in placed and gone:
                    target = first
                elif target not in placed:
                    continue  # still a name of the old group
                if n.kind == NEW_DOMAIN and EgressNotice.objects.filter(
                        app_id=app_id, kind=NEW_DOMAIN, domain=target, acked_at__isnull=True).exclude(pk=n.pk).exists():
                    n.delete()  # the new group already has one
                    continue
                EgressNotice.objects.filter(pk=n.pk).update(domain=target)


def _settle_listed(base, now):
    """Whatever the regrouped baseline lists now is catalog, and its New notices settle."""
    for app_id, listed in base.items():
        doms = EgressDomain.objects.filter(app_id=app_id, status__in=(NEW, UNSEEDED), domain__in=listed)
        for dom in doms:
            EgressNotice.objects.filter(app_id=app_id, kind=NEW_DOMAIN, domain=dom.domain,
                                        acked_at__isnull=True).update(acked_at=now, acked_by="(list)")
        doms.update(status=CATALOG)


def _inherit(app_id, domain, src, base, now):
    """Give ``domain`` (split off ``src``) its status. False when it has no row
    and the app's domain cap has no room for one (its names then fold)."""
    from . import ingest

    if app_id in base:
        status = CATALOG if domain in base[app_id] else (src.status if src is not None else NEW)
    else:
        status = src.status if src is not None else UNSEEDED
    fields = {"status": status, "from_seed": bool(src and src.from_seed),
              "first_seen": src.first_seen if src else now, "last_seen": src.last_seen if src else now}
    if status == REVIEWED and src is not None:
        fields.update(reviewed_by=src.reviewed_by, reviewed_at=src.reviewed_at, review_rev=src.review_rev)
    dom = EgressDomain.objects.filter(app_id=app_id, domain=domain).first()
    if dom is None:
        if not ingest._reserve(f"domains:{app_id}", ingest.DOMAIN_DAY, ingest.APP_DOMAINS):
            return False
        EgressDomain.objects.create(app_id=app_id, domain=domain, **fields)
        return True
    if RANK.get(status, 0) > RANK.get(dom.status, 0):
        EgressDomain.objects.filter(pk=dom.pk).update(**fields)
        if status != NEW:
            EgressNotice.objects.filter(app_id=app_id, kind=NEW_DOMAIN, domain=domain,
                                        acked_at__isnull=True).update(acked_at=now, acked_by="(list)")
    return True


def _fold_hosts(app_id, old, hosts):
    """Fold the named rows of ``hosts`` (in group ``old``) into the app's
    (other) rows, through ingest's own caps; what doesn't fit is a count on a
    "dropped" gap. Keys are never given back (the caps count the day)."""
    from . import ingest
    from .models import GAP_DROPPED, GatewayGap

    dropped = 0
    rows = EgressHost.objects.select_for_update().filter(app_id=app_id, domain=old, host__in=hosts)
    for obj in list(rows):
        key = {"app_id": obj.app_id, "install": obj.install, "version": obj.version, "digest": obj.digest,
               "day": obj.day, "kind": obj.kind, "host": obj.host, "sni": obj.sni, "port": obj.port,
               "outcome": obj.outcome}
        r = {"conns": obj.conns, "up": obj.up, "down": obj.down, "addrs": list(obj.addrs or []),
             "mismatch": obj.mismatch, "ech": obj.ech}
        first, last = obj.first_seen, obj.last_seen
        obj.delete()
        if not ingest._put(r, ingest._fold(key), N.OTHER, first, last):
            dropped += obj.conns
    if dropped:
        now = timezone.now()
        GatewayGap.objects.create(kind=GAP_DROPPED, start=now, end=now, app_id=app_id[:64], conns=dropped)
