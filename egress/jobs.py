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
from django.db.models import F
from django.utils import timezone

from . import auth, baseline, notices, push
from .models import (
    CATALOG, NEW, REVIEWED, UNSEEDED, EgressAction, EgressCount, EgressDomain, EgressHost, EgressMismatchClear,
    EgressNotice, EgressPurge, EgressPushBatch, GatewayGap, GatewayReport,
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
        # A tombstone outlives anything it could still have to drop (rows are at most 8 days old).
        "purges": _delete(EgressPurge.objects.filter(done=True, purged_at__lt=cut)),
    }
    notices.expire(now)
    # New / not-yet-listed domains not seen for 90 days are forgotten; a hub
    # decision (Looks fine, a cleared pair) stays while the app is installed.
    stale = EgressDomain.objects.filter(status__in=(NEW, UNSEEDED, CATALOG), last_seen__lt=cut)
    for app_id in set(stale.values_list("app_id", flat=True)):
        n = _delete(stale.filter(app_id=app_id))
        EgressCount.objects.filter(scope=f"domains:{app_id}").update(keys=F("keys") - n)
    done["domains"] = True
    done["decisions"] = _forget_decisions(now)
    return done


def _forget_decisions(now):
    """Looks fine and cleared pairs of an app that has been gone 90 days."""
    from broker.models import AppInstall

    installed = set(AppInstall.objects.values_list("app_id", flat=True))
    cut = now - KEEP
    gone = EgressDomain.objects.filter(status=REVIEWED, last_seen__lt=cut).exclude(app_id__in=installed)
    clears = EgressMismatchClear.objects.filter(cleared_at__lt=cut).exclude(app_id__in=installed)
    return _delete(gone) + _delete(clears)


def mark_purge(app_id, now=None):
    """The tombstone for an uninstall with "delete data" (see ``purge_app``)."""
    EgressPurge.objects.update_or_create(app_id=app_id, defaults={"purged_at": now or timezone.now(),
                                                                  "done": False})


def unmark_purge(app_id):
    """The uninstall didn't happen after all: no delete is owed."""
    EgressPurge.objects.filter(app_id=app_id, done=False).delete()


def purge_app(app_id, now=None):
    """Uninstall with "delete data". The tombstone is written first, in its
    own transaction, so even if the delete fails (the waker retries it) rows
    from before now that arrive later (still in the gateway's buffer, or
    resent) are dropped. The app's rows and notices go; the hub's decisions
    (Looks fine, cleared pairs) stay and age out 90 days later."""
    mark_purge(app_id, now)
    return run_purge(app_id)


def _purge_rows(app_id):
    EgressHost.objects.filter(app_id=app_id).delete()
    EgressNotice.objects.filter(app_id=app_id).delete()
    EgressDomain.objects.filter(app_id=app_id).exclude(status=REVIEWED).delete()
    EgressCount.objects.filter(scope__in=(f"app:{app_id}", f"domains:{app_id}", f"fold:{app_id}",
                                          f"notices:{app_id}")).delete()


def run_purge(app_id):
    """The delete itself; True once it has gone through (then ``done``)."""
    try:
        with transaction.atomic():
            _purge_rows(app_id)
            EgressPurge.objects.filter(app_id=app_id).update(done=True)
    except DatabaseError as exc:
        EgressPurge.objects.filter(app_id=app_id).update(attempts=F("attempts") + 1)
        log.warning("couldn't clear an app's connection report yet: %s", type(exc).__name__)
        return False
    return True


def retry_purges():
    """Finish any "delete data" that failed (each waker tick)."""
    return sum(run_purge(app_id) for app_id in
               EgressPurge.objects.filter(done=False).values_list("app_id", flat=True)[:20])


def tick(now=None):
    """Everything above, each step on its own (one failing doesn't stop the rest)."""
    steps = (("purge", retry_purges), ("dns", lambda: check_dns(now)), ("baseline", lambda: baseline.refresh(now=now)),
             ("push", lambda: push.tick(now)), ("prune", lambda: prune(now)))
    out = {}
    for name, step in steps:
        try:
            out[name] = step()
        except Exception:
            log.exception("connection report: %s failed", name)
            out[name] = "error"
    return out
