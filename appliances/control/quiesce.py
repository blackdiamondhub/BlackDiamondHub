"""Pause connector control, then roll back (M5 H2 §11).

``manage.py appliances_quiesce`` sets the pause (:class:`~appliances.models.ControlPause`, one row) and ends
every open execute command, each in its own transaction under its appliance's lock:

- an attempt with no permit (``claimed``/``sending``): ``not_sent``, the command refused
  ``writes_disabled`` (cause ``paused``): "Not sent";
- a permit issued: the attempt ``uncertain``, the command ``timed_out`` now: "Not confirmed". Quiesce
  can't recall a permit: that connector may still make its one vendor write, which is never repeated;
- an accepted command with no attempt: refused ``writes_disabled`` (cause ``paused``).

While paused, execute accepts, claims, hand-offs and preflights all refuse. Only ``--off`` clears it; a hub
start never does (the rollback procedure restarts the hub on purpose).
"""
import logging

from django.db import transaction
from django.utils import timezone

log = logging.getLogger(__name__)

PAUSED = "paused"


def paused_at():
    """When control was paused, or None when it isn't."""
    from ..models import ControlPause

    return ControlPause.objects.filter(pk=1).values_list("paused_at", flat=True).first()


def notice():
    """The admin notice's context (§11): ``{"at": "6:10 AM"}`` while paused (``at`` empty when unknown),
    else None."""
    at = paused_at()
    if at is None:
        return None
    from .results import clock

    try:
        return {"at": clock(at)}
    except Exception:  # noqa: BLE001 - the time is optional; the notice isn't
        return {"at": ""}


def is_paused():
    return paused_at() is not None


def pause(by=""):
    """Set the pause (idempotent; keeps the first time). Returns when it was paused."""
    from ..models import ControlPause

    row, _ = ControlPause.objects.get_or_create(pk=1, defaults={"paused_at": timezone.now(), "by": (by or "")[:80]})
    return row.paused_at


def resume():
    """Clear the pause. Returns whether it was set."""
    from ..models import ControlPause

    return bool(ControlPause.objects.filter(pk=1).delete()[0])


def end_open(now=None):
    """End every open execute command (module docstring). Returns ``{"not_sent", "not_confirmed",
    "refused"}`` counts."""
    from ..models import Command, CommandAttempt
    from . import pipeline
    from .common import EXECUTE, NOT_SENT, OPEN, OUTSTANDING, TIMED_OUT, UNCERTAIN

    counts = {"not_sent": 0, "not_confirmed": 0, "refused": 0}
    rows = list(Command.objects.filter(transport=EXECUTE, state__in=OPEN, settled_at__isnull=True).order_by("appliance_id", "issued_at")
                .values_list("pk", "appliance_id"))
    for pk, appliance_pk in rows:
        with transaction.atomic():
            pipeline._lock_appliance(appliance_pk)
            cmd = Command.objects.filter(pk=pk).first()
            if cmd is None or cmd.settled_at is not None or cmd.state not in OPEN:
                continue
            now = now or timezone.now()
            attempt = CommandAttempt.objects.filter(command_id=pk).order_by("-n").first()
            # The cause first, so the result pushed when it settles already carries it.
            Command.objects.filter(pk=pk, settled_at__isnull=True).update(cause=PAUSED)
            if cmd.permit_attempt is not None or (attempt is not None and attempt.outcome == UNCERTAIN):
                if attempt is not None and attempt.outcome in OUTSTANDING:
                    pipeline._attempt(attempt, UNCERTAIN, "paused")
                if pipeline.settle(pk, TIMED_OUT, "", now):
                    counts["not_confirmed"] += 1
                continue
            if attempt is not None and attempt.outcome in OUTSTANDING:
                pipeline._attempt(attempt, NOT_SENT, "writes_disabled")
                if pipeline._refuse(pk, "writes_disabled", now):
                    counts["not_sent"] += 1
                continue
            if pipeline._refuse(pk, "writes_disabled", now):
                counts["refused"] += 1
    return counts
