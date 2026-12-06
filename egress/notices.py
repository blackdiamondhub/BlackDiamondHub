"""In-hub notices for the connection report, and the admin's "Looks fine".

A notice is something on an app's Talks to card that wants a look: a domain
the app hasn't talked to before (New), a connection whose name doesn't match
what the app asked for (Doesn't match), or, hub-wide, apps without internet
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

from .models import (
    DNS_LEAK, MISMATCH, NEW, NEW_DOMAIN, REVIEWED, EgressDomain, EgressMismatchClear, EgressNotice, EgressState,
)

MAX_OPEN = 50
UNDO_SECONDS = 600
UNDO_SALT = "egress.undo"


def _open(app_id):
    return EgressNotice.objects.filter(app_id=app_id, acked_at__isnull=True)


def _add(app_id, kind, now, pushable, **fields):
    """A new open notice, or (past MAX_OPEN open for the app) one more on the newest's count."""
    if _open(app_id).count() >= MAX_OPEN:
        newest = _open(app_id).order_by("-created", "-pk").first()
        EgressNotice.objects.filter(pk=newest.pk).update(count=F("count") + 1)
        return newest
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
                _add("", DNS_LEAK, now, True)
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


@transaction.atomic
def looks_fine(app_id, domain, user, now=None):
    """Clear ``domain`` for the app: ``reviewed``, its notices acknowledged and
    each of its mismatch pairs cleared for good. Returns a signed undo token
    that reverses exactly this (valid UNDO_SECONDS), or None if there was
    nothing to clear."""
    now = now or timezone.now()
    dom = EgressDomain.objects.select_for_update().filter(app_id=app_id, domain=domain).first()
    notices = list(_open(app_id).filter(domain=domain).exclude(kind=DNS_LEAK))
    if dom is None and not notices:
        return None
    who = _who(user)
    undo = {"app": app_id, "domain": domain, "nonce": secrets.token_hex(8), "notices": [n.pk for n in notices],
            "clears": [], "status": None}
    if dom is not None:
        undo["status"] = [dom.status, dom.reviewed_by, dom.reviewed_at.isoformat() if dom.reviewed_at else None]
        dom.status, dom.reviewed_by, dom.reviewed_at = REVIEWED, who, now
        dom.save(update_fields=["status", "reviewed_by", "reviewed_at"])
    EgressNotice.objects.filter(pk__in=undo["notices"]).update(acked_at=now, acked_by=who)
    pairs = set(EgressNotice.objects.filter(app_id=app_id, kind=MISMATCH, domain=domain)
                .values_list("host", "sni"))
    for host, sni in sorted(pairs):
        clear, made = EgressMismatchClear.objects.get_or_create(
            app_id=app_id, host=host, sni=sni, defaults={"cleared_by": who, "cleared_at": now})
        if made:
            undo["clears"].append(clear.pk)
    return signing.dumps(undo, salt=UNDO_SALT)


@transaction.atomic
def undo(app_id, token):
    """Reverse one Looks fine. True if it did; False for a bad or expired token."""
    try:
        data = signing.loads(token, salt=UNDO_SALT, max_age=UNDO_SECONDS)
    except signing.BadSignature:
        return False
    if data.get("app") != app_id:
        return False
    if data.get("status"):
        status, by, at = data["status"]
        EgressDomain.objects.filter(app_id=app_id, domain=data["domain"]).update(
            status=status, reviewed_by=by, reviewed_at=datetime.fromisoformat(at) if at else None)
    EgressNotice.objects.filter(pk__in=data["notices"], app_id=app_id).update(acked_at=None, acked_by="")
    EgressMismatchClear.objects.filter(pk__in=data["clears"], app_id=app_id).delete()
    return True


def expire(now=None):
    """Open notices older than 30 days stop asking (they stay in history)."""
    now = now or timezone.now()
    return _open_all().filter(created__lt=now - timedelta(days=30)).update(acked_at=now, acked_by="(expired)")


def _open_all():
    return EgressNotice.objects.filter(acked_at__isnull=True)


def is_new(app_id, domain):
    return EgressDomain.objects.filter(app_id=app_id, domain=domain, status=NEW).exists()
