"""The connection report's share of the hub's 600 s waker tick.

- the name-lookup (DNS) isolation check: the app manager's verdict, as of its
  last run, moves the hub-wide note and notice;
- the catalog's list of what apps normally talk to (hourly);
- the daily push;
- retention, in short batches.
"""
import logging
from datetime import timedelta

from django.db import DatabaseError, transaction
from django.db.models import F, Q
from django.utils import timezone

from . import auth, baseline, notices, push, regroup, slots
from .models import (
    CATALOG, NEW, REVIEWED, UNSEEDED, EgressAction, EgressCount, EgressDomain, EgressHost, EgressMismatchClear,
    EgressNotice, EgressPurge, EgressPushBatch, EgressState, GatewayGap, GatewayReport,
)

log = logging.getLogger(__name__)

KEEP = timedelta(days=90)
KEEP_REPORTS = timedelta(days=7)
KEEP_ACTIONS = timedelta(days=1)
BATCH = 5000
DNS_STATES = ("ok", "leak", "unknown")


def dns_verdict(info):
    """The verdict that drives the notice: the supervisor's ``state`` (worked
    out for the layers apps actually run with). ``layers`` and ``effective``
    (which layers those are) are diagnostics and never decide it."""
    iso = (info or {}).get("dns_isolation") or {}
    state = iso.get("state") if isinstance(iso, dict) else None
    return state if state in DNS_STATES else "unknown"


def check_dns(now=None):
    info = auth.gateway_info()
    if info is None:
        return None  # no answer: keep the last state rather than guess
    state = dns_verdict(info)
    notices.dns_changed(state, now)
    return state


def _delete(qs):
    """Delete ``qs`` BATCH rows at a time (short transactions). Returns rows deleted."""
    total = 0
    while True:
        ids = list(qs.values_list("pk", flat=True)[:BATCH])
        if not ids:
            return total
        total += qs.model.objects.filter(pk__in=ids).delete()[0]


def _delete_domains(qs):
    """Delete the domains in ``qs`` BATCH at a time, each batch in one
    transaction with the release of their apps' ``domains:`` slots, under the
    reporting lock (serial with ingest, which takes and fills slots under it).
    A failure or crash leaves both or neither, so the counter always equals
    the rows that own a slot (``slots``). Returns rows deleted."""
    total = 0
    while True:
        with transaction.atomic():
            EgressState.locked()
            pks = list(qs.order_by("pk").values_list("pk", flat=True)[:BATCH])
            if not pks:
                return total
            total += slots.delete_domains(EgressDomain.objects.filter(pk__in=pks))


def prune(now=None):
    now = now or timezone.now()
    cut = now - KEEP
    day = (cut.astimezone(push._tz())).date()
    done = {
        "hosts": _delete(EgressHost.objects.filter(day__lt=day)),
        "gaps": _delete(GatewayGap.objects.filter(end__lt=cut)),
        "reports": _delete(GatewayReport.objects.filter(received__lt=now - KEEP_REPORTS)),
        "counts": _delete(EgressCount.objects.filter(day__lt=day).exclude(scope__startswith="domains:")),
        "acked": _delete(EgressNotice.objects.filter(acked_at__lt=cut)),
        "batches": _delete(EgressPushBatch.objects.filter(opened_at__lt=cut).exclude(state="gathering")),
        "actions": _delete(EgressAction.objects.filter(created__lt=now - KEEP_ACTIONS)),
    }
    notices.expire(now)
    # New / not-yet-listed domains not seen for 90 days are forgotten; a hub
    # decision (Looks fine, a cleared pair) stays while the app is installed.
    done["domains"] = _delete_domains(
        EgressDomain.objects.filter(status__in=(NEW, UNSEEDED, CATALOG), last_seen__lt=cut))
    done["decisions"] = _forget_decisions(now)
    # After the decisions: a tombstone outlives anything it could still have
    # to drop (rows are at most 8 days old) and holds the decisions 90 days.
    done["purges"] = _delete(EgressPurge.objects.filter(done=True, requested__isnull=True, purged_at__lt=cut))
    return done


def _forget_decisions(now):
    """Looks fine and cleared pairs of an app that has been gone 90 days.

    "Gone" counts from the later of the decision's own last sighting and the
    app's "delete data" cutoff: a decision is kept 90 days after the purge
    however old it was, and while a purge is still owed or unconfirmed."""
    from broker.models import AppInstall

    installed = set(AppInstall.objects.values_list("app_id", flat=True))
    cut = now - KEEP
    held = set(EgressPurge.objects.filter(Q(purged_at__gte=cut) | Q(purged_at__isnull=True) | Q(done=False))
               .values_list("app_id", flat=True))
    keep = installed | held
    gone = EgressDomain.objects.filter(status=REVIEWED, last_seen__lt=cut).exclude(app_id__in=keep)
    clears = EgressMismatchClear.objects.filter(cleared_at__lt=cut).exclude(app_id__in=keep)
    return _delete_domains(gone) + _delete(clears)


# --- "delete data" ----------------------------------------------------------------
#
# The uninstall writes ``requested`` first (its own transaction), then removes
# the app, then confirms: ``purged_at`` (the cutoff) is set only once the app
# is certainly gone. Only a confirmed purge deletes anything, and only what
# came before its cutoff, so a failed uninstall loses nothing and a reinstall's
# own rows survive a late retry. A purge never touches the day's key counters
# (the caps keep counting what was stored that day); the domain counter goes
# down by exactly the domains deleted.


def mark_purge(app_id, now=None):
    """An uninstall with "delete data" is starting: owe a purge, not yet confirmed.
    An earlier confirmed purge that is still owed keeps its cutoff."""
    from broker.models import AppInstall

    now = now or timezone.now()
    install = AppInstall.objects.filter(app_id=app_id).values_list("pk", flat=True).first()
    with transaction.atomic():
        row, made = EgressPurge.objects.select_for_update().get_or_create(
            app_id=app_id, defaults={"requested": now, "install_pk": install})
        if not made:
            EgressPurge.objects.filter(pk=row.pk).update(requested=now, install_pk=install)


def unmark_purge(app_id):
    """The uninstall didn't happen: nothing new is owed (an earlier confirmed purge still is)."""
    with transaction.atomic():
        EgressPurge.objects.filter(app_id=app_id, purged_at__isnull=True).delete()
        # install_pk cleared too: purge_asked must not read a withdrawn request as this install's.
        EgressPurge.objects.filter(app_id=app_id).update(requested=None, install_pk=None)


def purge_asked(app_id, install_pk):
    """True when an uninstall of the install ``install_pk`` asked for "delete data" and it wasn't
    withdrawn (still owed or already confirmed). A waiting uninstall finished later reads its choice here."""
    return install_pk is not None and EgressPurge.objects.filter(app_id=app_id, install_pk=install_pk).exists()


def confirm_purge(app_id, now=None, cutoff=None, checked=None):
    """The app is gone: the cutoff is now (or ``cutoff``). Returns True if a purge was owed.
    ``checked``: the request row the caller checked; only that exact request is confirmed (a newer
    attempt's request that replaced it meanwhile isn't).

    Under the reporting lock that ingest holds for a whole chunk: a chunk
    being stored finishes first (its old rows are then deleted by the purge),
    and a chunk stored after reads this cutoff (and drops what came before it)."""
    cutoff = cutoff or now or timezone.now()
    with transaction.atomic():
        EgressState.locked()
        qs = EgressPurge.objects.filter(app_id=app_id, requested__isnull=False)
        if checked is not None:
            qs = qs.filter(pk=checked.pk, requested=checked.requested, install_pk=checked.install_pk)
        return qs.update(requested=None, purged_at=cutoff, done=False) == 1


GONE, REINSTALLED = "gone", "reinstalled"


def _manager(app_id):
    """What the app manager says: ``"none"`` (it has no such app),
    ``"has"`` (it answered with it), or None (it can't be asked: unreachable,
    disabled, an odd reply)."""
    from broker import supervisor

    try:
        supervisor.get_app(app_id)
    except supervisor.NotFound as exc:
        # Only the explicit "no such app" naming it; any other 404 (an older
        # supervisor, a missing route) says nothing about the app.
        return "none" if exc.app_gone(app_id) else None
    except Exception:  # noqa: BLE001 - can't say
        return None
    return "has"


def _manager_has_none(app_id):
    return _manager(app_id) == "none"


def confirm_if_gone(app_id, now=None):
    """Right after a successful uninstall: confirm its purge only on the same
    evidence as Leftover data (no install record, and the app manager says it
    has no such app). Otherwise the request stays and the waker settles it."""
    from broker.models import AppInstall

    if AppInstall.objects.filter(app_id=app_id).exists():
        return False
    if not _manager_has_none(app_id):
        return False
    return confirm_purge(app_id, now)


def _gone(row):
    """What became of the install a request was about: GONE when the app
    manager says it has no such app (no lease running; a record the uninstall
    left behind doesn't count against it); REINSTALLED when the record is a
    newer one (so the old one was removed); None otherwise, and the request
    stays. Its answer that it still has the app never withdraws a request: it
    can't say whether a delete is still running (its GET doesn't wait for the
    delete's lock), so a delete that timed out may yet go through. The admin
    can run the uninstall again; nothing is deleted until the app is gone."""
    from broker import leases
    from broker.models import AppInstall

    app_id = row.app_id
    if leases.busy(app_id):
        return None  # an uninstall (or install) is running now
    current = AppInstall.objects.filter(app_id=app_id).values_list("pk", flat=True).first()
    if current is not None:
        if row.install_pk is not None and current != row.install_pk:
            return REINSTALLED
    # The same record or none: gone only on the app manager's word that it has no such app.
    return GONE if _manager_has_none(app_id) else None


SETTLE_BATCH = 20  # purge requests checked a tick


def _finish_local(row):
    """The app is gone but the install the request was about may still have its row (its uninstall's
    outcome was unknown, with Keep or no appliances waiting to be resolved): finish the hub's half of
    that uninstall, with its purge. True when nothing is left to do."""
    from broker import services
    from broker.models import AppInstall

    if row.install_pk is None or not AppInstall.objects.filter(pk=row.install_pk).exists():
        return True
    try:
        return services.finish_deferred_uninstall(row.app_id, row.install_pk)
    except Exception:  # noqa: BLE001 - retried next tick
        log.exception("finishing %s's uninstall failed", row.app_id)
        return False


def _next_requests(n):
    """Up to ``n`` open requests in id order after the last one checked, then
    from the start again (a keyset cursor kept on EgressState), so a request
    past the first ``n`` is still checked within a few ticks."""
    after = EgressState.objects.values_list("settle_after", flat=True).first() or 0
    open_ = EgressPurge.objects.filter(requested__isnull=False).order_by("pk")
    rows = list(open_.filter(pk__gt=after)[:n])
    if len(rows) < n:  # wrap around
        seen = {r.pk for r in rows}
        rows += [r for r in open_.filter(pk__lte=after)[:n - len(rows)] if r.pk not in seen]
    last = rows[-1].pk if rows else 0
    EgressState.get()  # the row exists
    EgressState.objects.update(settle_after=last)
    return rows


def settle_requests(now=None):
    """Purges an uninstall asked for but never confirmed (it crashed, its
    delete gave no clear answer, or the confirm's write failed): confirmed once
    the app is certainly gone, otherwise left for the next tick (see _gone)."""
    now = now or timezone.now()
    settled = 0
    for row in _next_requests(SETTLE_BATCH):
        gone = _gone(row)
        if gone == GONE:
            if not _finish_local(row):
                continue  # the hub's half first (it reads this request); confirmed on a later tick
            settled += confirm_purge(row.app_id, now, checked=row)
        elif gone == REINSTALLED:
            # Removed, then installed again before anyone confirmed: the cutoff
            # is the request, so the new install's rows (all after it) stay.
            settled += confirm_purge(row.app_id, cutoff=row.requested, checked=row)
    return settled


def purge_app(app_id, now=None):
    """Uninstall with "delete data", for an app already confirmed gone (tests and tools)."""
    mark_purge(app_id, now)
    confirm_purge(app_id, now)
    return run_purge(app_id)


def _purge_rows(app_id, cutoff):
    """Delete what the app had before ``cutoff``. Counters are left alone except
    the domain count, which drops by the domains deleted."""
    EgressHost.objects.filter(app_id=app_id, first_seen__lt=cutoff).delete()
    EgressNotice.objects.filter(app_id=app_id, created__lt=cutoff).delete()
    slots.delete_domains(EgressDomain.objects.filter(app_id=app_id, last_seen__lt=cutoff).exclude(status=REVIEWED))


def run_purge(app_id):
    """The delete itself, for a confirmed purge; True once it has gone through
    (then ``done``). False while it isn't confirmed, or when it failed."""
    try:
        with transaction.atomic():
            EgressState.locked()  # serial with ingest (see confirm_purge)
            row = EgressPurge.objects.select_for_update().filter(app_id=app_id, purged_at__isnull=False).first()
            if row is None:
                return False
            if not row.done:
                _purge_rows(app_id, row.purged_at)
                EgressPurge.objects.filter(pk=row.pk).update(done=True)
    except DatabaseError as exc:
        EgressPurge.objects.filter(app_id=app_id).update(attempts=F("attempts") + 1)
        log.warning("couldn't clear an app's connection report yet: %s", type(exc).__name__)
        return False
    return True


def pending(app_id):
    """True while the app's "delete data" is owed (asked for, or confirmed and not done)."""
    return EgressPurge.objects.filter(app_id=app_id).filter(Q(requested__isnull=False) | Q(done=False)).exists()


def retry_purges(now=None):
    """Settle unconfirmed requests, then finish any confirmed delete that failed (each waker tick)."""
    settle_requests(now)
    return sum(run_purge(app_id) for app_id in _owed(SETTLE_BATCH))


def _owed(n):
    """Up to ``n`` confirmed purges still to delete, the least tried first: a
    failed delete counts an attempt, so ones that keep failing can't hold the
    rest back (the same class as the settle cursor)."""
    return list(EgressPurge.objects.filter(done=False, purged_at__isnull=False)
                .order_by("attempts", "pk").values_list("app_id", flat=True)[:n])


def tick(now=None):
    """Everything above, each step on its own (one failing doesn't stop the rest)."""
    steps = (("regroup", regroup.ensure), ("purge", lambda: retry_purges(now)), ("dns", lambda: check_dns(now)),
             ("baseline", lambda: baseline.refresh(now=now)), ("push", lambda: push.tick(now)),
             ("prune", lambda: prune(now)))
    out = {}
    for name, step in steps:
        try:
            out[name] = step()
        except Exception:
            log.exception("connection report: %s failed", name)
            out[name] = "error"
    return out
