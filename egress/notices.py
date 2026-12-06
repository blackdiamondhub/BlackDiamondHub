"""In-hub notices for the connection report, and the admin's "Looks fine".

A notice is something on an app's Talks to card that wants a look: a domain
the app hasn't talked to before (New), a connection whose name doesn't match
what the app asked for (Doesn't match), a name that pointed to the local
network (the hub stopped it), or, hub-wide, apps without internet
access that may be able to send data out through name lookups. Notices feed
the Apps-list marker and the one daily phone push (``egress.push``), which
carries counts only.
"""
import secrets
from datetime import datetime, timedelta

from django.core import signing
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from hub import quiet_hours

from .models import (
    DNS_LEAK, LOCAL_NAME, MISMATCH, NEW, NEW_DOMAIN, REVIEWED, EgressAction, EgressDomain, EgressMismatchClear,
    EgressNotice, EgressState,
)

MAX_OPEN = 50
NOTICES_DAY = 100  # notices raised per app (or hub-wide) per day
UNDO_SECONDS = 600
UNDO_SALT = "egress.undo"


def _open(app_id):
    return EgressNotice.objects.filter(app_id=app_id, acked_at__isnull=True)


def _bump_newest(app_id):
    newest = _open(app_id).order_by("-created", "-pk").first()
    if newest is not None:
        EgressNotice.objects.filter(pk=newest.pk).update(count=F("count") + 1)
    return newest


def _add(app_id, kind, now, pushable, **fields):
    """A new open notice; past MAX_OPEN open for the app, or NOTICES_DAY raised
    today, one more on the newest open one's count instead (or nothing)."""
    from .ingest import _reserve

    if _open(app_id).count() >= MAX_OPEN:
        return _bump_newest(app_id)
    if not _reserve(f"notices:{app_id}", now.astimezone(quiet_hours.site_tz()).date(), NOTICES_DAY):
        return _bump_newest(app_id)
    notice = EgressNotice.objects.create(app_id=app_id, kind=kind, created=now, pushable=pushable, **fields)
    if pushable:
        from . import push

        push.gather(now)
    return notice


def raise_new_domain(app_id, domain, pushable, now=None):
    now = now or timezone.now()
    if _open(app_id).filter(kind=NEW_DOMAIN, domain=domain).exists():
        return None
    return _add(app_id, NEW_DOMAIN, now, pushable, domain=domain)


def raise_mismatch(app_id, domain, host, sni, pushable, now=None):
    """Once per (app, host asked for, name connected): never again after Looks fine."""
    now = now or timezone.now()
    if EgressMismatchClear.objects.filter(app_id=app_id, host=host, sni=sni).exists():
        return None
    if EgressNotice.objects.filter(app_id=app_id, kind=MISMATCH, host=host, sni=sni).exists():
        return None  # already raised (open, or acknowledged some other way): first sighting only
    return _add(app_id, MISMATCH, now, pushable, domain=domain, host=host, sni=sni)


def raise_local_name(app_id, domain, host, pushable, now=None):
    """A name that pointed to a local or non-public address (the hub stopped
    it): once per (app, name). Like a mismatch, it reaches the daily push only
    for an app with a baseline."""
    now = now or timezone.now()
    if EgressNotice.objects.filter(app_id=app_id, kind=LOCAL_NAME, host=host).exists():
        return None
    return _add(app_id, LOCAL_NAME, now, pushable, domain=domain, host=host)


def dns_changed(state, now=None):
    """The hub's name-lookup check moved to ``state`` ("ok", "leak" or
    "unknown"). Raises one hub-wide notice on a move into "leak"; settles it
    on "ok" (the Apps-page note is computed and goes by itself)."""
    now = now or timezone.now()
    with transaction.atomic():
        st = EgressState.objects.select_for_update().get(pk=EgressState.get().pk)
        before = st.dns_state
        st.dns_state, st.dns_checked = state, now
        st.save(update_fields=["dns_state", "dns_checked"])
        if state == "leak" and before != "leak":
            if not EgressNotice.objects.filter(app_id="", kind=DNS_LEAK, acked_at__isnull=True).exists():
                # Reports off means no phone notice, this one included (it stays in the hub).
                _add("", DNS_LEAK, now, st.reporting)
        elif state == "ok":
            EgressNotice.objects.filter(app_id="", kind=DNS_LEAK, acked_at__isnull=True).update(
                acked_at=now, acked_by="(fixed)")


def marked_apps():
    """App ids with an open notice, while reports are on (the markers stop when they're off)."""
    if not EgressState.get().reporting:
        return set()
    return set(EgressNotice.objects.filter(acked_at__isnull=True).exclude(app_id="")
               .values_list("app_id", flat=True).distinct())


def open_items(app_id):
    return list(_open(app_id).exclude(kind=DNS_LEAK).order_by("created", "pk"))


def _who(user):
    return (getattr(user, "first_name", "") or getattr(user, "username", "") or "")[:150]


def _later(app_id, action, key, value):
    """True when a Looks fine after ``action`` touched the same thing and still stands."""
    return any(a.undo.get(key) == value for a in EgressAction.objects.filter(
        app_id=app_id, undone__isnull=True, created__gte=action.created).exclude(pk=action.pk))


@transaction.atomic
def looks_fine(app_id, domain, user, now=None):
    """Clear ``domain`` for the app: ``reviewed``, its notices acknowledged and
    each of its mismatch pairs cleared for good. Returns a signed undo token
    for exactly this action (one use, valid UNDO_SECONDS), or None if there
    was nothing to clear. What it changed is kept in an ``EgressAction``, and
    every change carries its nonce (the review revision) so Undo can tell its
    own changes from a later review's.

    A name that pointed to a local address isn't cleared here: it has its own
    Looks fine (``looks_fine_local``)."""
    now = now or timezone.now()
    dom = EgressDomain.objects.select_for_update().filter(app_id=app_id, domain=domain).first()
    notices = list(_open(app_id).select_for_update().filter(domain=domain).exclude(kind__in=(DNS_LEAK, LOCAL_NAME)))
    if dom is None and not notices:
        return None
    who = _who(user)
    nonce = secrets.token_hex(16)
    undo = {"domain": domain, "notices": [n.pk for n in notices], "clears": [], "status": None}
    if dom is not None:
        undo["status"] = [dom.status, dom.reviewed_by, dom.reviewed_at.isoformat() if dom.reviewed_at else None,
                          dom.review_rev]
        dom.status, dom.reviewed_by, dom.reviewed_at, dom.review_rev = REVIEWED, who, now, nonce
        dom.save(update_fields=["status", "reviewed_by", "reviewed_at", "review_rev"])
    EgressNotice.objects.filter(pk__in=undo["notices"]).update(acked_at=now, acked_by=who, ack_rev=nonce)
    pairs = set(EgressNotice.objects.filter(app_id=app_id, kind=MISMATCH, domain=domain)
                .values_list("host", "sni"))
    for host, sni in sorted(pairs):
        clear, made = EgressMismatchClear.objects.get_or_create(
            app_id=app_id, host=host, sni=sni, defaults={"cleared_by": who, "cleared_at": now, "rev": nonce})
        if made:
            undo["clears"].append(clear.pk)
    EgressAction.objects.create(nonce=nonce, app_id=app_id, created=now, by=who, undo=undo)
    return signing.dumps({"app": app_id, "nonce": nonce}, salt=UNDO_SALT)


@transaction.atomic
def looks_fine_local(app_id, host, user, now=None):
    """Acknowledge "pointed to your local network" for one name of the app.
    Changes no domain status and clears no pairs. Undo token, or None."""
    now = now or timezone.now()
    notices = list(_open(app_id).select_for_update().filter(kind=LOCAL_NAME, host=host))
    if not notices:
        return None
    who = _who(user)
    nonce = secrets.token_hex(16)
    EgressNotice.objects.filter(pk__in=[n.pk for n in notices]).update(acked_at=now, acked_by=who, ack_rev=nonce)
    EgressAction.objects.create(nonce=nonce, app_id=app_id, created=now, by=who,
                                undo={"local": host, "notices": [n.pk for n in notices], "clears": [],
                                      "status": None})
    return signing.dumps({"app": app_id, "nonce": nonce}, salt=UNDO_SALT)


@transaction.atomic
def undo(app_id, token, now=None):
    """Reverse one Looks fine, once. True if it did; False for a bad, expired
    or already used token, and for one a later Looks fine has overtaken.

    All of its effects go back together or none do: the domain's status only
    while the domain still carries this action's revision, and its notices
    and cleared pairs only where they still carry it. A later review of the
    same domain (or name) refuses the Undo outright."""
    now = now or timezone.now()
    try:
        data = signing.loads(token, salt=UNDO_SALT, max_age=UNDO_SECONDS)
    except signing.BadSignature:
        return False
    if not isinstance(data, dict) or data.get("app") != app_id or not isinstance(data.get("nonce"), str):
        return False
    nonce = data["nonce"]
    action = EgressAction.objects.select_for_update().filter(nonce=nonce, app_id=app_id).first()
    if action is None or action.undone is not None:
        return False
    did = action.undo
    key, value = ("local", did["local"]) if did.get("local") else ("domain", did.get("domain"))
    if _later(app_id, action, key, value):
        return False
    if did.get("status"):
        dom = EgressDomain.objects.select_for_update().filter(app_id=app_id, domain=did["domain"]).first()
        if dom is None or dom.review_rev != nonce:
            return False  # someone changed the domain since: it keeps its newer state
        status, prev_by, prev_at, *rest = did["status"]
        EgressDomain.objects.filter(pk=dom.pk).update(
            status=status, reviewed_by=prev_by, reviewed_at=datetime.fromisoformat(prev_at) if prev_at else None,
            review_rev=rest[0] if rest else "")
    action.undone = now
    action.save(update_fields=["undone"])
    EgressNotice.objects.filter(pk__in=did["notices"], app_id=app_id, ack_rev=nonce).update(
        acked_at=None, acked_by="", ack_rev="")
    EgressMismatchClear.objects.filter(pk__in=did["clears"], app_id=app_id, rev=nonce).delete()
    return True


def expire(now=None):
    """Open notices older than 30 days stop asking (they stay in history)."""
    now = now or timezone.now()
    return _open_all().filter(created__lt=now - timedelta(days=30)).update(acked_at=now, acked_by="(expired)")


def _open_all():
    return EgressNotice.objects.filter(acked_at__isnull=True)


def is_new(app_id, domain):
    return EgressDomain.objects.filter(app_id=app_id, domain=domain, status=NEW).exists()
