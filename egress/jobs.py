"""The connection report's share of the hub's 600 s waker tick.

- the name-lookup (DNS) isolation check: the app manager's verdict, as of its
  last run, moves the hub-wide note and notice;
- the catalog's list of what apps normally talk to (hourly);
- the daily push;
- retention, in short batches.
"""
import logging
from datetime import timedelta

from django.db.models import F
from django.utils import timezone

from . import auth, baseline, notices, push
from .models import (
    CATALOG, NEW, REVIEWED, UNSEEDED, EgressCount, EgressDomain, EgressHost, EgressMismatchClear, EgressNotice,
    EgressPushBatch, GatewayGap, GatewayReport,
)

log = logging.getLogger(__name__)

KEEP = timedelta(days=90)
KEEP_REPORTS = timedelta(days=7)
BATCH = 5000
DNS_STATES = ("ok", "leak", "unknown")


def dns_verdict(info):
    """The effective verdict (``effective``, which drives the notice), else "unknown"."""
    iso = (info or {}).get("dns_isolation") or {}
    state = iso.get("effective") or iso.get("state")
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


def purge_app(app_id):
    """Uninstall with "delete data": the app's rows and notices go now; the
    hub's decisions (Looks fine, cleared pairs) stay and age out later."""
    _delete(EgressHost.objects.filter(app_id=app_id))
    _delete(EgressNotice.objects.filter(app_id=app_id))
    _delete(EgressDomain.objects.filter(app_id=app_id).exclude(status=REVIEWED))
    EgressCount.objects.filter(scope__in=(f"app:{app_id}", f"domains:{app_id}")).delete()


def tick(now=None):
    """Everything above, each step on its own (one failing doesn't stop the rest)."""
    steps = (("dns", lambda: check_dns(now)), ("baseline", lambda: baseline.refresh(now=now)),
             ("push", lambda: push.tick(now)), ("prune", lambda: prune(now)))
    out = {}
    for name, step in steps:
        try:
            out[name] = step()
        except Exception:
            log.exception("connection report: %s failed", name)
            out[name] = "error"
    return out
