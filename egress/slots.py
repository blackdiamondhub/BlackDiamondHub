"""Who holds a place under an app's domain cap.

The counter ``EgressCount("domains:<app>", 1970-01-01)`` always equals the
app's domain rows that own a slot. A row owns one unless a regroup handed it
to a name its group split into (``EgressDomain.slot == GIVEN``); such a row
stays only until its last name has moved. Every delete of domain rows goes
through ``delete_domains`` so the counter drops by exactly the slots that go.
Callers hold the reporting lock (``EgressState.locked()``) in a transaction.
"""
from collections import Counter
from datetime import date

from django.db.models import F
from django.db.models.functions import Greatest

from .models import EgressCount, EgressDomain

OWNED, OFFERED, GIVEN = "", "offered", "given"
DAY = date(1970, 1, 1)


def scope(app_id):
    return f"domains:{app_id}"


def owns(dom):
    """True when the row holds a slot (its own, or one it has offered)."""
    return dom.slot != GIVEN


def owning(qs):
    return qs.exclude(slot=GIVEN)


def delete_domains(qs):
    """Delete the rows of ``qs``; the counter gives back one slot for each
    row that owned one. Returns the rows deleted."""
    pks = list(qs.values_list("pk", flat=True))
    if not pks:
        return 0
    rows = EgressDomain.objects.filter(pk__in=pks)
    per_app = Counter(owning(rows).values_list("app_id", flat=True))
    n = rows.delete()[0]
    for app_id, k in per_app.items():
        EgressCount.objects.filter(scope=scope(app_id), day=DAY).update(keys=Greatest(F("keys") - k, 0))
    return n


def given(app_ids):
    """``{(app, domain)}`` of the apps' rows that gave their slot away (only
    while a regroup is under way)."""
    return set(EgressDomain.objects.filter(app_id__in=app_ids, slot=GIVEN).values_list("app_id", "domain"))


def claim(app_id, domain):
    """A given row that gets a name of its own (ingest, or still holding one
    when a regroup ends) takes a slot like any new domain: True if it had
    room under the cap (the row owns one again), False if not (the caller
    folds the name into (other)). True for any row that isn't a given one."""
    from . import ingest  # ingest imports this module

    dom = EgressDomain.objects.select_for_update().filter(app_id=app_id, domain=domain, slot=GIVEN).first()
    if dom is None:
        return True
    if not ingest._reserve(scope(app_id), DAY, ingest.APP_DOMAINS):
        return False
    EgressDomain.objects.filter(pk=dom.pk).update(slot=OWNED)
    return True


def held(app_id):
    """The slots the app's rows hold (what the counter must say)."""
    return owning(EgressDomain.objects.filter(app_id=app_id)).count()


def counted(app_id):
    row = EgressCount.objects.filter(scope=scope(app_id), day=DAY).first()
    return row.keys if row else 0
