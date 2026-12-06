"""The delivery outbox: phone pushes for incidents, durable and idempotent (design §8.2).

Every scheduled send is a :class:`~.models.Delivery` row keyed
``(incident, channel, seq)``. It counts as delivered only when ntfy answers
2xx; otherwise it stays pending with backoff, and fails after
:data:`MAX_ATTEMPTS`. The night window holds check and problem pushes until
morning, never critical. Maintenance never pushes (the weekly summary lists it).
"""
import logging
import uuid
from datetime import timedelta
from datetime import timezone as dt_timezone

from bdh_sdk import appliances as ap
from django.db import transaction
from django.db.models import Max
from django.urls import reverse
from django.utils import timezone

from .models import (ACKNOWLEDGED, CANCELLED, DELIVERED, FAILED, LIVE_STATES, OPEN, PENDING, SENDING, Appliance,
                     Delivery, Incident)

log = logging.getLogger(__name__)

CHANNEL = "phone"
NOTIFY = (ap.CHECK, ap.PROBLEM, ap.CRITICAL)
REMIND = {ap.PROBLEM: timedelta(hours=24), ap.CRITICAL: timedelta(minutes=30)}
PRIORITY = {ap.CHECK: "default", ap.PROBLEM: "high", ap.CRITICAL: "urgent"}
TITLES = {ap.CHECK: "worth a look", ap.PROBLEM: "problem", ap.CRITICAL: "urgent"}
BACKOFF = (60, 300, 900, 3600)
MAX_ATTEMPTS = 8
BATCH = 20
# An offline incident waits this long so others that went down with it can be grouped.
GROUP_DELAY = timedelta(minutes=2)
DEFAULT_NIGHT = (22 * 60, 7 * 60)
SUMMARY_DAY, SUMMARY_HOUR = 6, 18  # Sunday 18:00 site time
CLAIM_TTL = timedelta(minutes=2)  # a send claimed longer ago than this was interrupted


def site_tz():
    from bdh_sdk.location import tzinfo

    try:
        return tzinfo()
    except Exception:  # noqa: BLE001 - no location: UTC
        return dt_timezone.utc


def night_window():
    """``(from, until)`` minutes after local midnight: the display's night if it has one on, else 22:00-07:00."""
    try:
        from display import schedule

        window = schedule.window()
    except Exception:  # noqa: BLE001 - no display app here
        window = None
    if window:
        return window["from"], window["until"]
    return DEFAULT_NIGHT


def held_until(now, severity):
    """When a ``severity`` push due ``now`` may go out, or None for now."""
    if severity not in (ap.CHECK, ap.PROBLEM):
        return None
    start, end = night_window()
    local = now.astimezone(site_tz())
    minute = local.hour * 60 + local.minute
    if start == end:
        return None
    night = start <= minute < end if start < end else (minute >= start or minute < end)
    if not night:
        return None
    morning = local.replace(hour=end // 60, minute=end % 60, second=0, microsecond=0)
    if morning <= local:
        morning += timedelta(days=1)
    return morning.astimezone(dt_timezone.utc)


def _click():
    try:
        return reverse("appliances")
    except Exception:  # noqa: BLE001
        return None


def _deliverable(incident):
    if not (incident.severity in NOTIFY and not incident.hidden and incident.parent_id is None and incident.live):
        return False
    if incident.appliance_id is None:
        return True
    from .models import Binding

    # An appliance with no connector never pushes (it keeps one admin note on the pages instead).
    return Binding.objects.filter(appliance_id=incident.appliance_id, until__isnull=True).exists()


def _content(incident, reason):
    name = incident.appliance.name if incident.appliance_id else "Appliances"
    title = f"{name}: {TITLES.get(incident.severity, incident.severity)}"
    if reason == "reminder":
        title += " (reminder)"
    elif reason == "worse":
        title += " (worse)"
    message = incident.headline
    if incident.text and incident.text not in message:
        message += "\n" + incident.text
    return title[:120], message


def schedule(incident, reason, now, delay=timedelta(0)):
    """Add the next push for ``incident``; returns the Delivery or None when it doesn't push."""
    if not _deliverable(incident):
        return None
    with transaction.atomic():
        seq = (incident.deliveries.filter(channel=CHANNEL).aggregate(m=Max("seq"))["m"] or 0) + 1
        title, message = _content(incident, reason)
        return Delivery.objects.create(
            incident=incident, channel=CHANNEL, seq=seq, key=f"inc:{incident.pk}:{CHANNEL}:{seq}", reason=reason,
            title=title, message=message, priority=PRIORITY.get(incident.severity, "default"), due_at=now + delay)


def on_open(incident, now):
    delay = GROUP_DELAY if incident.family == ap.OFFLINE and incident.appliance_id else timedelta(0)
    return schedule(incident, "open", now, delay)


def on_worse(incident, now):
    if incident.parent_id:
        return None  # the parent speaks for it
    cancel_pending(incident)
    return schedule(incident, "worse", now)


def cancel_pending(incident):
    incident.deliveries.filter(status=PENDING).update(status=CANCELLED)


def acknowledge(incident, now=None):
    """Stop repeats; the incident stays visible until its condition clears."""
    now = now or timezone.now()
    targets = [incident] + list(incident.children.filter(state__in=LIVE_STATES))
    for inc in targets:
        if inc.state == OPEN:
            inc.state, inc.acknowledged_at = ACKNOWLEDGED, now
            inc.evidence = (list(inc.evidence or []) + [{"at": now.isoformat(), "what": "acknowledged"}])[-50:]
            inc.save(update_fields=["state", "acknowledged_at", "evidence"])
        cancel_pending(inc)


def reminders(now):
    """Schedule repeats for unacknowledged problem (24 h) and critical (30 min) incidents."""
    for inc in Incident.objects.filter(state=OPEN, severity__in=list(REMIND), hidden=False, parent__isnull=True):
        last = inc.deliveries.exclude(status=CANCELLED).order_by("-seq").first()
        if last is None or last.status != DELIVERED or last.delivered_at is None:
            continue
        if now - last.delivered_at >= REMIND[inc.severity]:
            schedule(inc, "reminder", now)


def weekly_summary(now):
    """Queue Sunday's summary once (after 18:00 site time) when any appliance exists. What it says is
    rendered again when it is sent (:func:`_claim`)."""
    local = now.astimezone(site_tz())
    if local.weekday() != SUMMARY_DAY or local.hour < SUMMARY_HOUR:
        return None
    rendered = summary_text(summary_appliances())
    if rendered is None:
        return None
    year, week, _ = local.isocalendar()
    key = f"summary:{year}-W{week:02d}"
    if Delivery.objects.filter(key=key).exists():
        return None
    title, message = rendered
    delivery, _ = Delivery.objects.get_or_create(
        key=key, defaults={"incident": None, "channel": CHANNEL, "seq": 1, "reason": "summary", "title": title,
                           "message": message, "due_at": now})
    return delivery


def summary_appliances():
    """Appliances the summary speaks about: all but those being removed, each annotated with
    ``connected`` (has a connector now)."""
    from .bindings import ACTIVE

    return list(Appliance.objects.filter(remove_requested_at__isnull=True).annotate(connected=ACTIVE).order_by("pk"))


def summary_text(appliances):
    """``(title, message)``, or None when there is nothing to say. Appliances with no connector appear
    only as "<name> has no connector."; they count as neither good nor anything else."""
    lines, unbound, n = [], [], 0
    for a in appliances:
        if getattr(a, "remove_requested_at", None) is not None:
            continue
        if not getattr(a, "connected", True):
            unbound.append(f"{a.name} has no connector.")
            continue
        n += 1
        if a.verdict != ap.GOOD:
            lines.append(f"{a.name}: {a.headline or a.verdict}")
        for inc in a.incidents.filter(state__in=LIVE_STATES, severity=ap.MAINTENANCE, hidden=False):
            lines.append(f"{a.name}: {inc.headline}")
    if not n and not unbound:
        return None
    if not lines and n:
        lines.append(f"All {n} appliance{'s' if n != 1 else ''} good.")
    return "Weekly appliance summary", "\n".join(dict.fromkeys(lines + unbound))


def _backoff(attempts):
    return timedelta(seconds=BACKOFF[min(attempts - 1, len(BACKOFF) - 1)])


def recover(now):
    """Sends whose claim expired (the hub died or hung mid-send) go back to pending. One the sender
    took before the hub died may go out twice; none is lost, and the re-claim checks again. Each
    interruption counts as an attempt, so a send that keeps killing the hub ends as failed."""
    from django.db.models import F

    stale = Delivery.objects.filter(status=SENDING, claim_until__lt=now)
    n = stale.filter(attempts__gte=MAX_ATTEMPTS - 1).update(
        status=FAILED, attempts=F("attempts") + 1, claim_id=None, claim_until=None, last_error="interrupted")
    return n + stale.update(status=PENDING, attempts=F("attempts") + 1, claim_id=None, claim_until=None,
                            last_error="interrupted; trying again")


def _claim(pk, now):
    """Claim pending delivery ``pk`` for one send. Under the appliance's row lock (the lock order of
    ``appliances.bindings``) it is checked again: an incident that went away, or an appliance with no
    connector, cancels it; a summary is rendered again. Returns the claimed row, or None."""
    from . import rules

    with rules._lock, transaction.atomic():
        peek = Delivery.objects.filter(pk=pk).values("incident_id", "incident__appliance_id").first()
        if peek is None:
            return None
        if peek["incident__appliance_id"] is not None:
            Appliance.objects.select_for_update().filter(pk=peek["incident__appliance_id"]).exists()
        inc = (Incident.objects.select_for_update(of=("self",)).filter(pk=peek["incident_id"])
               .select_related("appliance").first()
               if peek["incident_id"] else None)
        d = Delivery.objects.select_for_update().filter(pk=pk, status=PENDING, due_at__lte=now).first()
        if d is None:
            return None
        if peek["incident_id"] is not None:
            if inc is None or not inc.live or not _deliverable(inc) or inc.state == ACKNOWLEDGED:
                d.status = CANCELLED
                d.save(update_fields=["status"])
                return None
            hold = held_until(now, inc.severity)
            if hold is not None:
                d.due_at, d.last_error = hold, "held for the night"
                d.save(update_fields=["due_at", "last_error"])
                return None
        elif d.reason == "summary":
            rendered = summary_text(summary_appliances())
            if rendered is None:
                d.status, d.last_error = CANCELLED, "nothing to say"
                d.save(update_fields=["status", "last_error"])
                return None
            d.title, d.message = rendered
        d.status, d.claim_id, d.claim_until = SENDING, uuid.uuid4(), now + CLAIM_TTL
        d.save(update_fields=["status", "claim_id", "claim_until", "title", "message"])
        return d


def _record(d, ok, detail, now):
    """Write the send's result, only if the claim is still ours."""
    attempts = d.attempts + 1
    fields = {"attempts": attempts, "claim_id": None, "claim_until": None}
    if ok:
        fields.update(status=DELIVERED, delivered_at=now, last_error="")
    else:
        fields["last_error"] = str(detail or "failed")[:200]
        if attempts >= MAX_ATTEMPTS:
            fields["status"] = FAILED
        else:
            fields.update(status=PENDING, due_at=now + _backoff(attempts))
    return bool(Delivery.objects.filter(pk=d.pk, status=SENDING, claim_id=d.claim_id).update(**fields))


def run_due(now=None, sender=None):
    """Send what's due; returns how many were delivered. Each send is claimed first (``sending`` with an
    expiry), made outside any transaction or lock, then recorded against the claim."""
    if sender is None:
        from hub_settings import phone

        sender = phone.deliver
    now = now or timezone.now()
    recover(now)
    sent = 0
    due = Delivery.objects.filter(status=PENDING, due_at__lte=now).order_by("due_at").values_list("pk", flat=True)
    for pk in list(due[:BATCH]):
        d = _claim(pk, now)
        if d is None:
            continue
        try:
            ok, detail = sender(d.title, d.message, d.priority, _click())
        except Exception as exc:  # noqa: BLE001 - a broken sender is a failed attempt
            ok, detail = False, type(exc).__name__
        if _record(d, ok, detail, now) and ok:
            sent += 1
    return sent


def tick(now=None):
    """Reminders, the weekly summary and due sends; never raises."""
    now = now or timezone.now()
    for step in (reminders, weekly_summary, run_due):
        try:
            step(now)
        except Exception:  # noqa: BLE001
            log.exception("appliances: outbox %s failed", step.__name__)

