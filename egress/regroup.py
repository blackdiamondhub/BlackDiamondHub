"""Keep stored domains grouped by the Public Suffix List the hub runs with.

The vendored list changes with a hub release (the monthly update PR). The
regroup then runs in bounded batches (``BATCH`` distinct names each, in
(app, host) order), each one its own transaction under the ``EgressState``
lock, which is released between batches so ingest is never held up for long.
It makes two passes: names whose new group the catalog lists first, then the
rest, so at the domain cap a listed name always takes a slot ahead of an
unlisted one. Within a batch names are taken one at a time in that order, so
the batch size decides only where transactions end, never who gets a slot.
``EgressState.regroup_sha``, ``regroup_pass`` and the (``regroup_app``,
``regroup_host``) cursor make it resumable: a crash or a deadline loses at
most the batch in flight (rolled back), and redoing a batch changes nothing
(a name already in its new group isn't moved). The waker runs batches for up to ``TICK_BUDGET``
seconds a tick. Mid-regroup, ingest stores a name it already has under the
group it is stored in, and the regroup moves it in its turn: ingest never
takes a slot ahead of the regroup's order. Per name:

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
   same way ingest does; past the cap its names fold into `(other)`. A
   group the regroup will empty (not one with a Looks fine) offers its slot
   the first time one of its names moves (``slot`` "offered": still counted,
   so ingest can't take it), and the first new group of that app that needs
   a slot is handed it (the source becomes "given" and stays, for the rest of
   its names to inherit from, until they have moved). At the end, or when a
   regroup starts over, a given row that still has names takes a slot again
   and an offer not taken is withdrawn (``slots``).

``EgressState.psl_sha`` records the list it was done with; until it equals
the list in use, the catalog refresh waits (``baseline.refresh``).
"""
import functools
import logging
import time

from django.db import transaction
from django.utils import timezone

from . import names as N
from . import psl, slots
from .models import (
    CATALOG,
    NEW,
    NEW_DOMAIN,
    REVIEWED,
    UNSEEDED,
    EgressDomain,
    EgressHost,
    EgressNotice,
    EgressState,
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
    _settle_slots()
    state.psl_sha, state.regroup_sha, state.regroup_app, state.regroup_host = "", sha, "", ""
    state.regroup_pass = 1
    state.save(update_fields=["baseline", "psl_sha", "regroup_sha", "regroup_app", "regroup_host", "regroup_pass"])


def _settle_slots():
    """Between regroups every row owns its slot. A given row that still has
    names takes one only if the cap has room; otherwise its names fold into
    (other) and it goes (it owns no slot, so nothing is given back). The cap
    is never exceeded here. An offer nobody took is withdrawn."""
    for dom in list(EgressDomain.objects.select_for_update().filter(slot=slots.GIVEN).order_by("pk")):
        hosts = list(EgressHost.objects.filter(app_id=dom.app_id, domain=dom.domain)
                     .values_list("host", flat=True).distinct())
        if hosts and slots.claim(dom.app_id, dom.domain):
            continue
        if hosts:
            _fold_hosts(dom.app_id, dom.domain, hosts)
        for n in EgressNotice.objects.filter(app_id=dom.app_id, domain=dom.domain, acked_at__isnull=True):
            _retarget(n, dom.app_id, N.OTHER)
        slots.delete_domains(EgressDomain.objects.filter(pk=dom.pk))
    EgressDomain.objects.filter(slot=slots.OFFERED).update(slot=slots.OWNED)


def stored_groups(state, pairs):
    """Inside ingest's lock: ``{(app, host): domain}`` for the chunk's names
    that are still stored under another group while a regroup is under way.
    Ingest stores them there (no new group, no slot, nothing new), and the
    regroup moves them in its turn. Empty when no regroup is under way."""
    if state.psl_sha == list_sha():
        return {}
    prepare(state)
    pairs = {(a, h) for a, h in pairs if h not in N.SENTINELS}
    if not pairs:
        return {}
    found = {}
    rows = (EgressHost.objects.filter(app_id__in={a for a, _ in pairs}, host__in={h for _, h in pairs})
            .values_list("app_id", "host", "domain").distinct())
    for app_id, host, domain in rows:
        if (app_id, host) in pairs:
            found.setdefault((app_id, host), set()).add(domain)
    out = {}
    for (app_id, host), domains in found.items():
        new = psl.domain_of(host)
        if new not in domains:
            out[(app_id, host)] = min(domains)
    return out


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
            _apply(pairs, _base(state), now, listed_only=state.regroup_pass == 1)
            state.regroup_app, state.regroup_host = pairs[-1]
            state.save(update_fields=["regroup_app", "regroup_host"])
            return False
        if state.regroup_pass == 1:  # the listed names are done: now the rest, from the start
            state.regroup_pass, state.regroup_app, state.regroup_host = 2, "", ""
            state.save(update_fields=["regroup_pass", "regroup_app", "regroup_host"])
            return False
        _settle_listed(_base(state), now)
        _settle_slots()
        state.psl_sha, state.regroup_app, state.regroup_host, state.regroup_pass = sha, "", "", 1
        state.save(update_fields=["psl_sha", "regroup_app", "regroup_host", "regroup_pass"])
        log.info("regrouped the stored domains for a new Public Suffix List")
        return True


def _base(state):
    return {app: set(d) for app, d in ((state.baseline or {}).get("apps") or {}).items()}


def _apply(pairs, base, now, listed_only=False):
    """Move the stored rows of each (app, host) in ``pairs``, one name at a
    time in the order given, to the group this list gives it. With
    ``listed_only``, only names whose new group the catalog lists for the app."""
    for app_id, host in pairs:
        if host in N.SENTINELS:
            continue
        new = psl.domain_of(host)
        if listed_only and new not in base.get(app_id, ()):
            continue
        olds = (EgressHost.objects.filter(app_id=app_id, host=host).exclude(domain=new)
                .values_list("domain", flat=True).distinct())
        for old in sorted(olds):
            _move(app_id, host, old, new, base, now)


def _emptied(app_id, old):
    """True when this list takes every name of the group elsewhere."""
    hosts = EgressHost.objects.filter(app_id=app_id, domain=old).values_list("host", flat=True).distinct()
    return all(h not in N.SENTINELS and psl.domain_of(h) != old for h in hosts.iterator())


def _move(app_id, host, old, new, base, now):
    src = EgressDomain.objects.select_for_update().filter(app_id=app_id, domain=old).first()
    if src is not None and src.status != REVIEWED and src.slot == slots.OWNED and _emptied(app_id, old):
        # The group will be empty when the regroup is done (a decision, Looks
        # fine, stays): its slot is offered to what it splits into, still counted.
        EgressDomain.objects.filter(pk=src.pk).update(slot=slots.OFFERED)
        src.slot = slots.OFFERED
    # A new group takes a slot through the same cap as ingest; past the cap the
    # name folds into (other), as ingest folds it.
    if _inherit(app_id, new, src, base, now):
        EgressHost.objects.filter(app_id=app_id, domain=old, host=host).update(domain=new)
        target = new
    else:
        _fold_hosts(app_id, old, [host])
        target = N.OTHER
    # Open notices follow their name (a mismatch keeps its host).
    for n in EgressNotice.objects.filter(app_id=app_id, domain=old, host=host, acked_at__isnull=True):
        _retarget(n, app_id, target)
    if src is None or EgressHost.objects.filter(app_id=app_id, domain=old).exists():
        return
    # Its last name left: what it still has goes with that name, and it goes
    # (a Looks fine stays, with its slot).
    for n in EgressNotice.objects.filter(app_id=app_id, domain=old, acked_at__isnull=True):
        _retarget(n, app_id, target)
    if src.status != REVIEWED:
        slots.delete_domains(EgressDomain.objects.filter(pk=src.pk))  # its slot goes back if it still has it


def _retarget(n, app_id, target):
    if n.kind == NEW_DOMAIN and EgressNotice.objects.filter(
            app_id=app_id, kind=NEW_DOMAIN, domain=target, acked_at__isnull=True).exclude(pk=n.pk).exists():
        n.delete()  # the new group already has one
        return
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
        donor = (EgressDomain.objects.select_for_update().filter(app_id=app_id, slot=slots.OFFERED)
                 .order_by("pk").first())
        if donor is not None:  # a group this regroup empties hands its slot over
            EgressDomain.objects.filter(pk=donor.pk).update(slot=slots.GIVEN)
            if src is not None and donor.pk == src.pk:
                src.slot = slots.GIVEN
        elif not ingest._reserve(slots.scope(app_id), slots.DAY, ingest.APP_DOMAINS):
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
