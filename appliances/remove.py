"""Deleting appliances for good: from Settings > Connectors, or when their connector is uninstalled
with "Remove them and their history".

Nothing removes an appliance as a side effect of deleting its install row (``legacy_install`` is
PROTECT and bindings outlive their install). The order, every time:

1. persist the intent (``remove_requested_at``) and end the connector, in one transaction, so every
   ticket in flight is stale and nothing new is written (``appliances.bindings``);
2. delete its history (the only irreversible step that can fail on its own);
3. its ESPHome key in the vault;
4. the row (mapping, values, incidents, deliveries cascade);
5. a late history purge for anything buffered meanwhile.

Each step is idempotent: :func:`finish_pending` (worker housekeeping) retries what failed partway.
"""
import logging
import threading
import time

from django.db import transaction
from django.utils import timezone

from appliance_history import store

from . import worker
from .models import Appliance

log = logging.getLogger(__name__)

BACKOFF = (60, 300, 900, 3600)  # 1, 5, 15, then 60 min between automatic retries
_tries = {}  # appliance pk -> (failures, next attempt monotonic, last reason)
_tries_lock = threading.Lock()

# What the last failure was, for the Connectors page ("…: the history database didn't answer.").
HISTORY_FAILED = "history"
OTHER_FAILED = "other"


class NotRemoved(Exception):
    """Removing failed at ``step`` ("history" before anything was deleted for good, or "other")."""

    def __init__(self, step, appliance_key):
        super().__init__(f"{appliance_key}: {step}")
        self.step = step
        self.key = appliance_key


def mark(appliance, reason="removed", now=None):
    """Step 1: the removal intent plus the end of its connector, committed. Idempotent."""
    from . import bindings, rules

    now = now or timezone.now()
    with rules._lock, transaction.atomic():
        locked = Appliance.objects.select_for_update().filter(pk=appliance.pk).first()
        if locked is None:
            return None
        if locked.remove_requested_at is None:
            locked.remove_requested_at = now
            locked.save(update_fields=["remove_requested_at"])
        bindings._end_locked(locked, reason, now)
        rules.evaluate(locked, now)
    return locked


def _finish(appliance):
    """Steps 2-5 for an appliance already marked. Raises :class:`NotRemoved`."""
    from hub_settings import vault

    from .models import Mapping

    key = appliance.key
    try:
        store.forget(key)
    except Exception as exc:  # noqa: BLE001
        log.warning("appliances: removing %s: history didn't answer: %s", key, exc)
        raise NotRemoved(HISTORY_FAILED, key) from exc
    try:
        secret = Mapping.objects.filter(appliance_id=appliance.pk).values_list("esphome_key_secret", flat=True).first()
        if secret:
            vault.delete_secret(worker.VAULT_OWNER, secret)
        Appliance.objects.filter(pk=appliance.pk).delete()
    except Exception as exc:  # noqa: BLE001
        log.warning("appliances: removing %s failed after its history was deleted", key, exc_info=True)
        raise NotRemoved(OTHER_FAILED, key) from exc
    worker.nudge()
    try:
        store.forget(key)  # anything buffered while the worker was still reading it
    except Exception:  # noqa: BLE001 - the appliance is gone; a stray row is harmless
        log.warning("history: couldn't clear late rows for removed appliance %s", key, exc_info=True)
    with _tries_lock:
        _tries.pop(appliance.pk, None)


def remove(appliance):
    """Delete ``appliance`` and its history (the Connectors hold; "Delete appliance").

    The history database is checked first: when it doesn't answer, nothing changes at all and
    :class:`NotRemoved` ("history") is raised. Any later failure leaves it marked, with no connector,
    and :func:`finish_pending` finishes it."""
    try:
        store.ping()
    except Exception as exc:  # noqa: BLE001
        raise NotRemoved(HISTORY_FAILED, appliance.key) from exc
    marked = mark(appliance)
    if marked is None:
        return
    try:
        _finish(marked)
    except NotRemoved as exc:
        _failed(marked.pk, exc.step)
        raise


def _failed(pk, step):
    with _tries_lock:
        n = _tries.get(pk, (0, 0, ""))[0] + 1
        _tries[pk] = (n, time.monotonic() + BACKOFF[min(n, len(BACKOFF)) - 1], step)


def last_failure(appliance):
    """The step the last attempt failed at (``HISTORY_FAILED``/``OTHER_FAILED``), or ""."""
    with _tries_lock:
        return _tries.get(getattr(appliance, "pk", appliance), (0, 0, ""))[2]


def finish(appliance):
    """One attempt now (the "Retry now" button), ignoring the backoff. Raises :class:`NotRemoved`."""
    try:
        _finish(appliance)
    except NotRemoved as exc:
        _failed(appliance.pk, exc.step)
        raise


def finish_pending(keys=None, force=False):
    """Finish removals that were marked (an uninstall's Remove, a failure partway). Returns
    ``(removed keys, still pending keys)``; never raises."""
    qs = Appliance.objects.filter(remove_requested_at__isnull=False).order_by("pk")
    if keys is not None:
        qs = qs.filter(key__in=list(keys))
    removed, pending = [], []
    now = time.monotonic()
    for appliance in qs:
        with _tries_lock:
            due = force or _tries.get(appliance.pk, (0, 0, ""))[1] <= now
        if not due:
            pending.append(appliance.key)
            continue
        try:
            finish(appliance)
            removed.append(appliance.key)
        except NotRemoved:
            pending.append(appliance.key)
        except Exception:  # noqa: BLE001
            log.exception("appliances: removing %s failed", appliance.key)
            _failed(appliance.pk, OTHER_FAILED)
            pending.append(appliance.key)
    return removed, pending
