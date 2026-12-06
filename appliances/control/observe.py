"""Matching readings to commands, readback expiry, local overrides and the control_failed condition
(plan §5.5, §5.6, §5.8; seam S16 for the in-hub transport).

- **Fence:** a reading counts for a command only if it comes through the attempt's binding and mapping
  version, from the same link session with a frame of the written role after the one current at the
  send (``seq > seq_at_send``) or from a later session, and no later than ``observe_by``.
- **equals:** numbers within the control's tolerance (the heater's setpoint: 0.5 °C), others exactly.
- ``failed(not_applied)``: at ``observe_by`` (+ grace) the last fenced reading, taken after the settle
  time, showed another value. With no fenced reading, or for an uncertain attempt: ``timed_out``.
- An unexplained change against an active intent raises a :class:`ControlOverride` (the banner).
"""
import logging
import math
from datetime import datetime
from datetime import timezone as dt_timezone

from django.db import transaction
from django.utils import timezone

from ..models import Appliance, Command, CommandAttempt, ControlOverride, Intent
from .common import (DISPATCHED, FAILED, OBSERVE_GRACE, OBSERVED, OPEN, SENT, SETTLE, TIMED_OUT, UNCERTAIN,
                     contract_of)

log = logging.getLogger(__name__)

#: Results on one control that count towards control_failed (link refusals, not policy ones).
FAILING_IN_A_ROW = 3


def _dt(ts):
    return datetime.fromtimestamp(ts, tz=dt_timezone.utc)


def tolerance(ctl):
    """The readback tolerance: ``observe.tolerance`` (``"half_step"``: half the control's step), else 0."""
    tol = (ctl.observe or {}).get("tolerance", 0)
    if tol == "half_step":
        return float(ctl.step or 0) / 2
    return float(tol or 0)


def matches(ctl, target, reading):
    """Whether ``reading`` shows ``target`` for control ``ctl`` (a ControlDef)."""
    if reading is None:
        return False
    obs = ctl.observe or {}
    if obs.get("changes"):
        return True
    if isinstance(target, bool) or isinstance(reading, bool):
        return target is reading or target == reading
    if isinstance(target, (int, float)) and isinstance(reading, (int, float)):
        if not (math.isfinite(target) and math.isfinite(reading)):
            return False
        return abs(float(reading) - float(target)) <= tolerance(ctl) + 1e-9
    return target == reading


def _current_attempt(cmd_id):
    return (CommandAttempt.objects.filter(command_id=cmd_id, outcome__in=(SENT, UNCERTAIN))
            .order_by("-n").first())


def fenced(attempt, fence, at):
    """Whether a reading taken with ``fence`` (role -> (session, seq)) at ``at`` may count for ``attempt``."""
    got = (fence or {}).get(attempt.role)
    if not got:
        return False
    session, seq = got
    if attempt.link_session is None:
        # Possibly sent by a process that died (no record of where): a later frame of the role only.
        return at > attempt.claimed_at and attempt.outcome == UNCERTAIN
    return session > attempt.link_session or (session == attempt.link_session and seq > (attempt.seq_at_send or 0))


def on_readings(ticket, decoded, fence, now_ts=None):
    """Readings the source worker just applied, with the frames they came from: settle the commands they
    show, record mismatches, raise overrides. Under the appliance's lock, fenced by the ticket."""
    from .. import bindings
    from . import pipeline

    values = decoded.values or {}
    at = _dt(decoded.observed_at or now_ts or timezone.now().timestamp())
    with transaction.atomic():
        appliance = pipeline._lock_appliance(ticket.appliance)
        if appliance is None or not bindings.still(ticket):
            return
        contract = contract_of(appliance)
        if contract is None:
            return
        busy = set()
        for cmd in Command.objects.filter(appliance_id=appliance.pk, state__in=OPEN).order_by("issued_at"):
            ctl = contract.controls.get(cmd.control)
            busy.add(cmd.control)
            sensor = (ctl.observe or {}).get("sensor") if ctl is not None else None
            if not sensor or sensor not in values:
                continue
            attempt = _current_attempt(cmd.pk)
            if attempt is None or attempt.binding_id != ticket.binding or attempt.mapping_version != ticket.version:
                continue
            if at > cmd.observe_by + OBSERVE_GRACE or not fenced(attempt, fence, at):
                continue
            reading = values[sensor]
            if matches(ctl, cmd.value, reading):
                pipeline.settle(cmd.pk, OBSERVED, "", timezone.now(), value_observed=reading, observed_at=at)
                busy.discard(cmd.control)
            elif attempt.outcome == SENT and attempt.sent_at and at >= attempt.sent_at + SETTLE:
                Command.objects.filter(pk=cmd.pk, settled_at__isnull=True).update(value_observed=reading,
                                                                                    observed_at=at)
        _classify(appliance, contract, values, at, busy)


def _classify(appliance, contract, values, at, busy):
    """An unexplained change on a control with an active intent (and no open command): an override."""
    now = timezone.now()
    for intent in Intent.objects.filter(appliance_id=appliance.pk, ended_at__isnull=True, until__gt=now):
        ctl = contract.controls.get(intent.control)
        sensor = (ctl.observe or {}).get("sensor") if ctl is not None else None
        if not sensor or sensor not in values or intent.control in busy or not (ctl.observe or {}).get("equals"):
            continue
        if at <= intent.start:
            continue
        reading = values[sensor]
        if reading is None or matches(ctl, intent.value, reading):
            continue
        live = ControlOverride.objects.filter(appliance_id=appliance.pk, control=intent.control,
                                              cleared_at__isnull=True).first()
        if not ctl.alert_external:
            Intent.objects.filter(pk=intent.pk).update(ended_at=now, ended_how="external")
        elif live is None:
            ControlOverride.objects.create(appliance_id=appliance.pk, control=intent.control, value_reported=reading,
                                           value_intended=intent.value, since=at)
        elif live.value_reported != reading:
            ControlOverride.objects.filter(pk=live.pk).update(value_reported=reading)


def expire(now=None):
    """Open commands past ``observe_by`` (+ the S16.5 grace) end: ``not_applied`` when a fenced reading
    after the settle time showed another value, else ``timed_out`` (always for an uncertain attempt)."""
    from . import pipeline

    now = now or timezone.now()
    due = (Command.objects.filter(state__in=OPEN, observe_by__lt=now - OBSERVE_GRACE)
           .values_list("pk", "appliance_id"))
    for pk, appliance_pk in list(due):
        with transaction.atomic():
            pipeline._lock_appliance(appliance_pk)
            cmd = Command.objects.filter(pk=pk, settled_at__isnull=True).first()
            if cmd is None:
                continue
            attempt = _current_attempt(pk)
            if attempt is None:
                if CommandAttempt.objects.filter(command_id=pk, outcome__in=("claimed", "sending")).exists():
                    continue  # in flight in this process: its final check decides
                pipeline._refuse(pk, "deadline", now)
            elif cmd.state == DISPATCHED and attempt.outcome == SENT and cmd.value_observed is not None:
                pipeline.settle(pk, FAILED, "not_applied", now)
            else:
                pipeline.settle(pk, TIMED_OUT, "", now)


def failing(appliance, control):
    """Whether the last :data:`FAILING_IN_A_ROW` final results on ``control`` all failed to set it."""
    from bdh_sdk.appliances import LINK_REASONS

    last = list(Command.objects.filter(appliance_id=appliance.pk, control=control, settled_at__isnull=False)
                .order_by("-settled_at")[:FAILING_IN_A_ROW].values_list("state", "reason"))
    if len(last) < FAILING_IN_A_ROW:
        return False
    return all(s in (FAILED, TIMED_OUT) and r != "superseded" or (s == "refused" and r in LINK_REASONS)
               for s, r in last)


def failed_condition(appliance):
    """The ``control_failed`` condition for the rules (``appliances.rules.conditions``), or None."""
    from bdh_sdk import appliances as ap

    from ..rules import Condition
    from . import results

    controls = list(Command.objects.filter(appliance_id=appliance.pk).values_list("control", flat=True)
                    .distinct())
    for control in sorted(controls):
        if failing(appliance, control):
            value = (Command.objects.filter(appliance_id=appliance.pk, control=control)
                     .order_by("-issued_at").values_list("value", flat=True).first())
            what = results.value_words(appliance, control, value)
            return Condition(ap.CONTROL_FAILED, ap.CHECK, f"{appliance.name}: couldn't set {what}"[:400],
                             text="The last three changes didn't take.")
    return None
