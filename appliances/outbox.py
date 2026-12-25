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

from bdh_sdk import appliances as ap
from django.db import transaction
from django.db.models import Max
from django.urls import reverse
from django.utils import timezone
from hub import quiet_hours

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
DEFAULT_NIGHT = quiet_hours.DEFAULT_NIGHT
SUMMARY_DAY, SUMMARY_HOUR = 6, 18  # Sunday 18:00 site time
CLAIM_TTL = timedelta(minutes=2)  # a send claimed longer ago than this was interrupted


def site_tz():
    return quiet_hours.site_tz()


def night_window():
    """``(from, until)`` minutes after local midnight (``hub.quiet_hours``)."""
    return quiet_hours.night_window()


def held_until(now, severity):
    """When a ``severity`` push due ``now`` may go out, or None for now (``hub.quiet_hours``)."""
    return quiet_hours.held_until(now, severity, window=night_window(), tz=site_tz())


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
    from . import rules
    from .models import Binding

    if rules.is_muted_laundry_fault(incident.appliance.type, incident.family):
        return False  # shown, never pushed by the hub: the connector delivers it (#592 plan §3.3)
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
    """``(title, message)``, or None when there is nothing to say. Appliances with no connector (and
    those being removed) are left out entirely: not named, not counted. A summary with only those left
    has nothing to say. A laundry machine whose only live problem is its (muted) fault is not named or
    counted either; its maintenance lines stay."""
    from . import rules

    lines, n = [], 0
    for a in appliances:
        if getattr(a, "remove_requested_at", None) is not None:
            continue
        if not getattr(a, "connected", True):
            continue
        n += 1
        verdict, headline = a.verdict, a.headline
        if _muted_fault_live(a):
            # The muted fault never decides the line: the headline comes from what is reportable, and a
            # machine with nothing else is neither named nor called good (#592 plan §3.3).
            verdict, headline = rules.summary_line(a)
            if verdict == ap.GOOD:
                n -= 1
        if verdict != ap.GOOD:
            lines.append(f"{a.name}: {headline or verdict}")
        for inc in a.incidents.filter(state__in=LIVE_STATES, severity=ap.MAINTENANCE, hidden=False):
            if rules.is_muted_laundry_fault(a.type, inc.family):
                continue
            lines.append(f"{a.name}: {inc.headline}")
    if not n and not lines:
        return None  # nothing but appliances with no connector (or none at all): no summary
    if not lines and n:
        lines.append(f"All {n} appliance{'s' if n != 1 else ''} good.")
    return "Weekly appliance summary", "\n".join(dict.fromkeys(lines))


def _muted_fault_live(a):
    from . import rules

    return (rules.is_muted_laundry_fault(a.type, rules.LAUNDRY_FAULT)
            and a.incidents.filter(state__in=LIVE_STATES, family=rules.LAUNDRY_FAULT).exists())


def _backoff(attempts):
    return timedelta(seconds=BACKOFF[min(attempts - 1, len(BACKOFF) - 1)])


def recover(now):
    """Claims that expired go back to pending, where the next claim checks everything again.

    A reservation (claimed, never handed to the sender) costs nothing: no attempt is counted. A send
    that was handed over may have reached ntfy before the hub died, so it may go out twice (accepted;
    never lost, and never sent after its appliance lost its connector, because the re-claim checks).
    Each interrupted hand-off counts as an attempt, so a send that keeps killing the hub ends as failed."""
    from django.db.models import F

    stale = Delivery.objects.filter(status=SENDING, claim_until__lt=now)
    n = stale.filter(handed_at__isnull=True).update(status=PENDING, claim_id=None, claim_until=None)
    handed = stale.filter(handed_at__isnull=False)
    n += handed.filter(attempts__gte=MAX_ATTEMPTS - 1).update(
        status=FAILED, attempts=F("attempts") + 1, claim_id=None, claim_until=None, handed_at=None,
        last_error="interrupted")
    return n + handed.update(status=PENDING, attempts=F("attempts") + 1, claim_id=None, claim_until=None,
                             handed_at=None, last_error="interrupted; trying again")


def _locked(pk, **match):
    """Lock delivery ``pk`` the way every outbox step does, in the lock order of ``appliances.bindings``
    (appliance, then incident, then delivery). Caller holds ``rules._lock`` and a transaction.
    Returns ``(delivery or None, incident or None)``."""
    peek = Delivery.objects.filter(pk=pk).values("incident_id", "incident__appliance_id").first()
    if peek is None:
        return None, None
    if peek["incident__appliance_id"] is not None:
        Appliance.objects.select_for_update().filter(pk=peek["incident__appliance_id"]).exists()
    inc = (Incident.objects.select_for_update(of=("self",)).filter(pk=peek["incident_id"])
           .select_related("appliance").first() if peek["incident_id"] else None)
    d = Delivery.objects.select_for_update().filter(pk=pk, **match).first()
    return d, inc


def _check(d, inc, now):
    """Is ``d`` still worth sending ``now``? Cancels or holds it if not (saved); renders its text again
    (the grouped headline and the summary change as appliances come and go). Returns True to send."""
    if d.incident_id is not None:
        if inc is None or not inc.live or not _deliverable(inc) or inc.state == ACKNOWLEDGED:
            d.status, d.claim_id, d.claim_until, d.handed_at = CANCELLED, None, None, None
            d.save(update_fields=["status", "claim_id", "claim_until", "handed_at"])
            return False
        hold = held_until(now, inc.severity)
        if hold is not None:
            d.status, d.claim_id, d.claim_until, d.handed_at = PENDING, None, None, None
            d.due_at, d.last_error = hold, "held for the night"
            d.save(update_fields=["status", "claim_id", "claim_until", "handed_at", "due_at", "last_error"])
            return False
        d.title, d.message = _content(inc, d.reason)
    elif d.reason == "summary":
        rendered = summary_text(summary_appliances())
        if rendered is None:
            d.status, d.claim_id, d.claim_until, d.handed_at = CANCELLED, None, None, None
            d.last_error = "nothing to say"
            d.save(update_fields=["status", "claim_id", "claim_until", "handed_at", "last_error"])
            return False
        d.title, d.message = rendered
    return True


def _clock(now):
    """``now`` as a clock: a callable is one already, a time is a fixed clock (tests)."""
    return now if callable(now) else (lambda: now)


def _claim(pk, clock):
    """Reserve pending delivery ``pk`` for one send (``sending`` with an expiry, not yet handed over).
    Checked again under the locks: an incident that went away, or an appliance with no connector,
    cancels it. The time is read once the locks are held (waiting for them must not age it). Returns the
    reserved row, or None."""
    from . import rules

    with rules._lock, transaction.atomic():
        d, inc = _locked(pk, status=PENDING)
        now = _clock(clock)()
        if d is None or d.due_at > now or not _check(d, inc, now):
            return None
        d.status, d.claim_id, d.claim_until, d.handed_at = SENDING, uuid.uuid4(), now + CLAIM_TTL, None
        d.save(update_fields=["status", "claim_id", "claim_until", "handed_at", "title", "message"])
        return d


def _hand_off(d, clock):
    """Turn reservation ``d`` into a send, just before the sender gets it. With a fresh time, under the
    same locks: the claim must still be ours and unexpired, and everything ``_claim`` checked is checked
    again (the appliance may have lost its connector, the incident cleared, the summary changed). From
    here on a crash counts as an attempt. Returns the row to send, or None."""
    from . import rules

    with rules._lock, transaction.atomic():
        row, inc = _locked(d.pk, status=SENDING, claim_id=d.claim_id, handed_at__isnull=True)
        now = _clock(clock)()  # after the locks: a wait for them can outlast the claim
        if row is None or row.claim_until is None or row.claim_until <= now:
            return None  # expired (recovery took it back) or no longer ours
        if not _check(row, inc, now):
            return None
        row.handed_at, row.claim_until = now, now + CLAIM_TTL
        row.save(update_fields=["handed_at", "claim_until", "title", "message"])
        return row


def _still_wanted(d, inc):
    """Is a failed send of ``d`` worth trying again? Not when its incident went away, was
    acknowledged or its appliance lost its connector, nor a summary with nothing left to say."""
    if d.incident_id is not None:
        return inc is not None and inc.live and _deliverable(inc) and inc.state != ACKNOWLEDGED
    if d.reason == "summary":
        return summary_text(summary_appliances()) is not None
    return True


def _record(d, ok, detail, clock):
    """Write the send's result, only if the claim is still ours, under the same locks as the claim and
    the hand-off (appliance, incident, delivery) with a fresh time. A failure is put back to pending only
    when it is still worth sending; otherwise it is cancelled (an unbind or an acknowledgement while it
    was being sent never revives it)."""
    from . import rules

    with rules._lock, transaction.atomic():
        row, inc = _locked(d.pk, status=SENDING, claim_id=d.claim_id, handed_at__isnull=False)
        now = _clock(clock)()  # after the locks: the time the result is written at
        if row is None:
            return False
        row.attempts += 1
        row.claim_id, row.claim_until, row.handed_at = None, None, None
        if ok:
            row.status, row.delivered_at, row.last_error = DELIVERED, now, ""
        else:
            row.last_error = str(detail or "failed")[:200]
            if row.attempts >= MAX_ATTEMPTS:
                row.status = FAILED
            elif not _still_wanted(row, inc):
                row.status = CANCELLED
            else:
                row.status, row.due_at = PENDING, now + _backoff(row.attempts)
        row.save(update_fields=["attempts", "claim_id", "claim_until", "handed_at", "status", "delivered_at",
                                "last_error", "due_at"])
        return True


def run_due(now=None, sender=None, clock=None):
    """Send what's due; returns how many were delivered. Each send is reserved first (``sending`` with
    an expiry), handed off with a fresh check just before the sender gets it, made outside any
    transaction or lock, then recorded against the claim. ``clock`` gives the fresh times (tests)."""
    if sender is None:
        from hub_settings import phone

        sender = phone.deliver
    if clock is None:
        clock = (lambda: now) if now is not None else timezone.now
    start = clock()
    recover(start)
    sent = 0
    due = Delivery.objects.filter(status=PENDING, due_at__lte=start).order_by("due_at").values_list("pk", flat=True)
    for pk in list(due[:BATCH]):
        d = _claim(pk, clock)
        if d is None:
            continue
        d = _hand_off(d, clock)
        if d is None:
            continue
        try:
            ok, detail = sender(d.title, d.message, d.priority, _click())
        except Exception as exc:  # noqa: BLE001 - a broken sender is a failed attempt
            ok, detail = False, type(exc).__name__
        if _record(d, ok, detail, clock) and ok:
            sent += 1
    return sent


def tick(now=None, sender=None):
    """Reminders, the weekly summary and due sends; never raises. Sends use a live clock: each claim,
    hand-off and result gets the time it happens at (a slow send must not make the next claim's
    expiry, or a result's time, stale)."""
    when = now or timezone.now()
    for name, step in (("reminders", lambda: reminders(when)), ("weekly_summary", lambda: weekly_summary(when)),
                       ("run_due", lambda: run_due(sender=sender, clock=timezone.now))):
        try:
            step()
        except Exception:  # noqa: BLE001
            log.exception("appliances: outbox %s failed", name)
