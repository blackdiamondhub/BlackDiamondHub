"""Keep stored domains grouped by the Public Suffix List the hub runs with.

The vendored list changes with a hub release (the monthly update PR). The
first ingest or waker tick on the new list regroups, once, under the
``EgressState`` lock:

1. the baseline's own names (kept raw in ``baseline["hosts"]``) are grouped
   again, so a 304 from the catalog still leaves the right groups;
2. each stored row's domain is worked out again from its host;
3. a domain that appears inherits a status from where its names came from:
   ``catalog`` if the regrouped baseline lists it for the app, else the best
   of its sources (Looks fine keeps who and when). It never raises a notice:
   nothing new was seen;
4. open notices follow their names; a New notice whose domain is now listed
   is settled;
5. the per-app domain counter is set to the rows that exist.

``EgressState.psl_sha`` records the list it was done with.
"""
import functools
import logging

from django.db import transaction
from django.utils import timezone

from . import names as N
from . import psl
from .models import (
    CATALOG, NEW, NEW_DOMAIN, REVIEWED, UNSEEDED, EgressCount, EgressDomain, EgressHost, EgressNotice, EgressState,
)

log = logging.getLogger(__name__)

RANK = {UNSEEDED: 0, NEW: 1, CATALOG: 2, REVIEWED: 3}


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


def ensure(state=None):
    """Regroup if the list changed since the last time. Call inside ingest's
    lock (``state`` given) or on its own. Returns True when it regrouped."""
    sha = list_sha()
    if state is not None:
        if state.psl_sha == sha:
            return False
        _regroup(state, sha)
        return True
    if EgressState.get().psl_sha == sha:
        return False
    with transaction.atomic():
        state = EgressState.locked()
        if state.psl_sha == sha:
            return False
        _regroup(state, sha)
    return True


def _regroup(state, sha):
    from .ingest import DOMAIN_DAY as day  # noqa: N811 - ingest imports this module

    now = timezone.now()
    raw = state.baseline or {}
    if raw.get("apps") is not None or raw.get("hosts") is not None:
        raw = {**raw, "apps": group_baseline(raw), "psl": sha}
        state.baseline = raw
    base = {app: set(d) for app, d in (raw.get("apps") or {}).items()}

    # (app, old domain) -> new domains, from the rows.
    moves = {}
    pairs = EgressHost.objects.exclude(host__in=N.SENTINELS).values_list("app_id", "host", "domain").distinct()
    for app_id, host, old in pairs.iterator():
        new = psl.domain_of(host)
        if new != old:
            EgressHost.objects.filter(app_id=app_id, host=host, domain=old).update(domain=new)
            moves.setdefault((app_id, old), set()).add(new)

    for (app_id, old), news in moves.items():
        src = EgressDomain.objects.filter(app_id=app_id, domain=old).first()
        still = EgressHost.objects.filter(app_id=app_id, domain=old).exists()
        for new in sorted(news):
            _inherit(app_id, new, src, base, now)
        if src is not None:
            first = sorted(news)[0]
            # Open notices follow their names (a mismatch keeps its host).
            for n in EgressNotice.objects.filter(app_id=app_id, domain=old, acked_at__isnull=True):
                target = psl.domain_of(n.host) if n.host and n.host not in N.SENTINELS else first
                if n.kind == NEW_DOMAIN and EgressNotice.objects.filter(
                        app_id=app_id, kind=NEW_DOMAIN, domain=target, acked_at__isnull=True).exclude(pk=n.pk).exists():
                    n.delete()  # the new group already has one
                    continue
                EgressNotice.objects.filter(pk=n.pk).update(domain=target)
            if not still and src.status != REVIEWED:
                src.delete()

    # Whatever the regrouped baseline lists now is catalog, and its New notices settle.
    for app_id, listed in base.items():
        doms = EgressDomain.objects.filter(app_id=app_id, status__in=(NEW, UNSEEDED), domain__in=listed)
        for dom in doms:
            EgressNotice.objects.filter(app_id=app_id, kind=NEW_DOMAIN, domain=dom.domain,
                                        acked_at__isnull=True).update(acked_at=now, acked_by="(list)")
        doms.update(status=CATALOG)

    for app_id in {app for app, _ in moves}:
        EgressCount.objects.update_or_create(scope=f"domains:{app_id}", day=day, defaults={
            "keys": EgressDomain.objects.filter(app_id=app_id).count()})

    state.psl_sha = sha
    state.save(update_fields=["baseline", "psl_sha"])
    if moves:
        log.info("regrouped %d domain(s) for a new Public Suffix List", len(moves))


def _inherit(app_id, domain, src, base, now):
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
        EgressDomain.objects.create(app_id=app_id, domain=domain, **fields)
        return
    if RANK.get(status, 0) > RANK.get(dom.status, 0):
        EgressDomain.objects.filter(pk=dom.pk).update(**fields)
        if status != NEW:
            EgressNotice.objects.filter(app_id=app_id, kind=NEW_DOMAIN, domain=domain,
                                        acked_at__isnull=True).update(acked_at=now, acked_by="(list)")
