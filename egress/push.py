"""The hub's one connection push a day (counts only, never names).

The first pushable notice opens a gathering batch due 15 minutes later. The
600 s waker tick claims a due batch, writing the hub-local ``send_date``
(unique), so at most one push goes out per local day whatever restarts or
overlapping workers do.

The send itself runs under the reporting switch's lock, and only after
reading the clock again: the local date must still be the claimed one, quiet
hours must not have started, reports must still be on, and each notice must
still be open and pushable. Any of those failing carries the notices over
(or, with reports off, stands the push down) without sending.

Only a send that certainly never reached ntfy is retried (the name didn't
resolve, the connection was refused, or connecting timed out), twice, 15
minutes apart, on the same date. Anything else (a 5xx, a read timeout, the
connection dropping after the request went out, a crash mid-send) may have
been delivered and is never resent: a missed push is better than two. A 4xx
is final too. Holding the lock blocks reports being stored for at most the
send's timeout (once a day); the gateway resends a chunk that times out and
the hub's duplicate check makes that harmless.
"""
import logging
import os
import uuid
from datetime import datetime, time as dtime, timedelta
from datetime import timezone as dt_timezone

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from bdh_sdk import appliances as ap
from hub import navpath, quiet_hours

from .models import (
    AMBIGUOUS, DNS_LEAK, FAILED, GATHERING, LOCAL_NAME, MISMATCH, NEW_DOMAIN, SENDING, SENT, EgressNotice,
    EgressPushBatch, EgressState,
)

log = logging.getLogger(__name__)

WINDOW = timedelta(minutes=15)
RETRY = timedelta(minutes=15)
MAX_ATTEMPTS = 3
STUCK = timedelta(minutes=10)
STALE = timedelta(days=7)
MAX_APPS = 3
# ``phone.deliver_staged`` stages that mean ntfy certainly never got the message.
RETRYABLE = ("dns", "refused", "connect_timeout")
SEND_TIMEOUT = (3.05, 5)  # connect, read: the send holds the reporting lock

DNS_LINE = ("Apps that should have no internet access may be able to send small amounts of data out. "
            f"This usually follows a system update on the hub. See {navpath.settings('Apps')}.")


def _tz():
    return quiet_hours.site_tz()


def local_date(now):
    return now.astimezone(_tz()).date()


def _held(at):
    """``at``, or the end of quiet hours when ``at`` falls inside them."""
    return quiet_hours.held_until(at, ap.CHECK) or at


def _next_day(now):
    """The start of the next local day, pushed past quiet hours."""
    tz = _tz()
    tomorrow = datetime.combine(local_date(now) + timedelta(days=1), dtime(0, 0), tzinfo=tz)
    return _held(tomorrow.astimezone(dt_timezone.utc))


def gather(now=None):
    """Make sure a batch is gathering (called when a pushable notice is raised)."""
    now = now or timezone.now()
    if EgressPushBatch.objects.filter(state=GATHERING).exists():
        return
    try:
        with transaction.atomic():
            EgressPushBatch.objects.create(opened_at=now, due_at=_held(now + WINDOW), state=GATHERING)
    except IntegrityError:
        pass  # another worker opened it


def _pending(claimed_at):
    """Notices the push may carry: open, pushable, not yet in a push, raised
    before the claim and within the last week (older backlog stays in the hub)."""
    return (EgressNotice.objects.filter(acked_at__isnull=True, pushable=True, batch__isnull=True,
                                        created__lte=claimed_at, created__gte=claimed_at - STALE)
            .order_by("created", "pk"))


def _app_name(app_id):
    from broker import names

    try:
        return names.app_name(app_id)
    except Exception:  # noqa: BLE001 - a label never blocks a push
        return app_id


def _plural(n, one, many):
    return one if n == 1 else many


def app_line(name, new, mismatch, local=0):
    names = _plural(new, "name", "names")
    if local:
        if not (new or mismatch):
            return f"{name}: {local} {_plural(local, 'name', 'names')} pointed to your local network."
        # Several kinds: doesn't match, then local network, then new names.
        verb = _plural(mismatch, "doesn't", "don't")
        parts = [f"{mismatch} {verb} match"] if mismatch else []
        parts.append(f"{local} pointed to your local network")
        if new:
            parts.append(f"{new} new {names}")
        return f"{name}: {', '.join(parts)}."
    if new and mismatch:
        verb = _plural(mismatch, "doesn't", "don't")
        return f"{name}: {new} new {names}, {mismatch} {verb} match."
    if new:
        return f"{name}: {new} new {names}."
    what = _plural(mismatch, "connection doesn't", "connections don't")
    return f"{name}: {mismatch} {what} match."


def compose(notices):
    """``(title, body, click_path)`` for these notices, or None. Counts only:
    no names, addresses or times (spec §2)."""
    dns = any(n.kind == DNS_LEAK for n in notices)
    apps = {}
    slot = {NEW_DOMAIN: 0, MISMATCH: 1, LOCAL_NAME: 2}
    for n in notices:
        if n.kind in slot and n.app_id:
            counts = apps.setdefault(n.app_id, [0, 0, 0])
            counts[slot[n.kind]] += n.count
    if not dns and not apps:
        return None
    lines = [DNS_LINE] if dns else []
    order = list(apps)  # first notice first (``notices`` is in creation order)
    if len(order) == 1:
        app_id = order[0]
        name = _app_name(app_id)
        new, mism, local = apps[app_id]
        lines.append(app_line(name, new, mism, local))
        where = navpath.settings("Apps", name, "Talks to")
        lines.append(f"Often harmless, but worth a look: {where}." if mism else f"Open {where}.")
        return f"{name}: worth a look", "\n".join(lines), f"/settings/apps/{app_id}/manage/?show=talks-to"
    for app_id in order[:MAX_APPS]:
        lines.append(app_line(_app_name(app_id), *apps[app_id]))
    if len(order) > MAX_APPS:
        more = len(order) - MAX_APPS
        lines.append(f"…and {more} more {_plural(more, 'app', 'apps')}.")
    lines.append(f"Open {navpath.settings('Apps')}.")
    return "Apps: worth a look", "\n".join(lines), "/settings/apps/"


def _deliver(title, body, click):
    """``(ok, detail, stage)`` from ``phone.deliver_staged``."""
    from hub_settings import phone

    return phone.deliver_staged(title, body, priority="default", click_path=click, who="connections",
                                timeout=SEND_TIMEOUT)


def _clock(skew):
    """The live clock at the moment of sending. ``skew`` keeps a caller's own
    notion of now (tests drive the tick with set times) while still moving
    with real time: whatever elapses between claim and send counts."""
    return timezone.now() + skew


def _carry_over(pk, now, detail):
    """The batch can't go out on its date: its notices wait for the next push.
    The date stays used once a delivery was attempted (one may have counted);
    with none attempted it is freed."""
    batch = EgressPushBatch.objects.get(pk=pk)
    fields = {"state": FAILED, "attempts": MAX_ATTEMPTS, "detail": detail[:64]}
    if batch.attempts == 0:
        fields["send_date"] = None
    EgressPushBatch.objects.filter(pk=pk).update(**fields)
    EgressNotice.objects.filter(batch_id=pk).update(batch=None)
    gather(now)
    used = batch.attempts > 0 and local_date(now) == batch.send_date
    EgressPushBatch.objects.filter(state=GATHERING).update(due_at=_next_day(now) if used else _held(now))
    return "carried"


def tick(now=None):
    """One pass: settle a stuck send, retry a failed one, send a due batch.
    Returns what it did (for tests and logs; never names)."""
    skew = (now - timezone.now()) if now is not None else timedelta(0)
    now = now or timezone.now()
    EgressPushBatch.objects.filter(state=SENDING, claimed_at__lt=now - STUCK).update(
        state=AMBIGUOUS, detail="interrupted")
    if not EgressState.get().reporting:
        return "off"
    retry = EgressPushBatch.objects.filter(state=FAILED, attempts__lt=MAX_ATTEMPTS, due_at__lte=now).first()
    if retry is not None:
        return _retry(retry, now, skew)
    batch = EgressPushBatch.objects.filter(state=GATHERING, due_at__lte=now).first()
    if batch is None:
        return "idle"
    held = quiet_hours.held_until(now, ap.CHECK)
    if held:
        EgressPushBatch.objects.filter(pk=batch.pk).update(due_at=held)
        return "held"
    today = local_date(now)
    try:
        with transaction.atomic():
            # Under the switch's lock: a push never starts after reports were turned off.
            if not EgressState.locked().reporting:
                return "off"
            claimed = EgressPushBatch.objects.filter(pk=batch.pk, state=GATHERING).update(
                state=SENDING, send_date=today, claimed_at=now, claimed_by=f"{os.getpid()}:{uuid.uuid4().hex[:8]}")
    except IntegrityError:
        # Today's push has gone: this batch takes tomorrow morning's slot.
        EgressPushBatch.objects.filter(pk=batch.pk).update(due_at=_next_day(now))
        return "tomorrow"
    if not claimed:
        return "raced"
    pending = list(_pending(now))
    if not pending:
        # Nothing left (all acknowledged) and nothing attempted: free the date for a later notice today.
        EgressPushBatch.objects.filter(pk=batch.pk).update(state=SENT, send_date=None, detail="empty")
        return "empty"
    EgressNotice.objects.filter(pk__in=[n.pk for n in pending]).update(batch=batch)
    return _send(batch.pk, skew)


def _stand_down(pk):
    """Reports went off between claim and send: nothing goes out, and nothing new
    is gathered (the switch turned the push off). The notices stay in the hub."""
    batch = EgressPushBatch.objects.get(pk=pk)
    fields = {"state": FAILED, "attempts": MAX_ATTEMPTS, "detail": "off"}
    if batch.attempts == 0:
        fields["send_date"] = None
    EgressPushBatch.objects.filter(pk=pk).update(**fields)
    EgressNotice.objects.filter(batch_id=pk).update(batch=None)
    return "off"


def _send(pk, skew=timedelta(0)):
    """Send batch ``pk`` (claimed, SENDING), deciding everything again at the
    last moment, under the reporting lock (see the module notes)."""
    with transaction.atomic():
        state = EgressState.locked()
        batch = EgressPushBatch.objects.select_for_update().get(pk=pk)
        if batch.state != SENDING:
            return "raced"
        now = _clock(skew)
        if not state.reporting:
            return _stand_down(pk)
        if local_date(now) != batch.send_date:
            return _carry_over(pk, now, "date")  # the push counts against the day it is actually sent
        if quiet_hours.held_until(now, ap.CHECK):
            return _carry_over(pk, now, "quiet")
        notices = list(EgressNotice.objects.filter(batch_id=pk, acked_at__isnull=True, pushable=True)
                       .order_by("created", "pk"))
        EgressNotice.objects.filter(batch_id=pk).exclude(pk__in=[n.pk for n in notices]).update(batch=None)
        message = compose(notices)
        if message is None:
            fields = {"state": SENT, "detail": "empty"}
            if batch.attempts == 0:
                fields["send_date"] = None  # nothing was ever attempted: the date is still free
            EgressPushBatch.objects.filter(pk=pk).update(**fields)
            return "empty"
        EgressPushBatch.objects.filter(pk=pk).update(attempts=F("attempts") + 1)
        try:
            ok, detail, stage = _deliver(*message)
        except Exception as exc:  # noqa: BLE001 - unknown whether it went
            ok, detail, stage = False, type(exc).__name__, "ambiguous"
        return _settle(pk, now, ok, detail or "", stage)


def _settle(pk, now, ok, detail, stage):
    if ok:
        EgressPushBatch.objects.filter(pk=pk).update(state=SENT, sent_at=now, detail=detail[:64])
        return "sent"
    if stage == "no_topic":
        EgressPushBatch.objects.filter(pk=pk).update(state=FAILED, attempts=MAX_ATTEMPTS, detail="no_topic")
        return "no_topic"
    if stage == "rejected":  # ntfy said no (4xx): final, the notices wait for the next push
        return _carry_over(pk, now, detail)
    if stage not in RETRYABLE:
        log.warning("connection push outcome unknown: %s", detail)
        EgressPushBatch.objects.filter(pk=pk).update(state=AMBIGUOUS, detail=detail[:64])
        return "ambiguous"
    batch = EgressPushBatch.objects.get(pk=pk)
    if batch.attempts >= MAX_ATTEMPTS:
        EgressPushBatch.objects.filter(pk=pk).update(state=FAILED, detail=detail[:64])
        return "failed"
    # From the claim (the tick's time), not the moment of sending: a retry due
    # 15 minutes after a tick is due at the tick 15 minutes later.
    at = _held(batch.claimed_at + RETRY)
    if local_date(at) != batch.send_date:
        # The retry would land on another day: the notices wait for the next push.
        _carry_over(pk, now, detail)
        return "failed"
    EgressPushBatch.objects.filter(pk=pk).update(state=FAILED, due_at=at, detail=detail[:64])
    return "retry"


def _retry(batch, now, skew=timedelta(0)):
    """A failed send's next try: only on its own date, outside quiet hours,
    and while reports are on (all checked again here, not just when it failed)."""
    if local_date(now) != batch.send_date:
        return _carry_over(batch.pk, now, batch.detail)
    held = quiet_hours.held_until(now, ap.CHECK)
    if held:
        if local_date(held) != batch.send_date:
            return _carry_over(batch.pk, now, batch.detail)
        EgressPushBatch.objects.filter(pk=batch.pk).update(due_at=held)
        return "held"
    with transaction.atomic():
        if not EgressState.locked().reporting:
            return "off"
        claimed = EgressPushBatch.objects.filter(pk=batch.pk, state=FAILED).update(state=SENDING, claimed_at=now)
    if not claimed:
        return "raced"
    return _send(batch.pk, skew)
