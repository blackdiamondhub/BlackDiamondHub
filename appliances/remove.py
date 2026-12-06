"""Deleting appliances for good: from Settings > Connectors, or when their connector is uninstalled
with "Remove them and their history".

Nothing removes an appliance as a side effect of deleting its install row (``legacy_install`` is
PROTECT and bindings outlive their install). The order, every time:

1. persist the intent (``remove_requested_at``) and end the connector, in one transaction (locks:
   install, appliance, binding), so every ticket in flight is stale and nothing new is written
   (``appliances.bindings``);
2. then, in one hub transaction holding the appliance row (identified by its pk, never by a key that
   could be reused): delete its history under the key's exclusive history fence (every process's
   writers wait for it and then see the removal: ``appliance_history.store``), its ESPHome key in
   the vault, and the row (mapping, values, incidents, deliveries cascade).

The key stays taken until the row is gone, so no new appliance can reuse it while its old history is
deleted. Each step is idempotent: :func:`finish_pending` (worker housekeeping) retries what failed
partway, and concurrent finishers (two processes, a retry and the worker) remove it once.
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
    """Step 1: the removal intent plus the end of its connector, committed. Idempotent. Locks in the
    hub's order: the connector's install, then the appliance, then its binding."""
    from broker.models import AppInstall

    from . import bindings, rules
    from .models import Binding

    now = now or timezone.now()
    for _attempt in range(5):
        with rules._lock, transaction.atomic():
            install_id = (Binding.objects.filter(appliance_id=appliance.pk, until__isnull=True)
                          .values_list("install_id", flat=True).first())
            if install_id is not None:
                AppInstall.objects.select_for_update().filter(pk=install_id).first()
            locked = Appliance.objects.select_for_update().filter(pk=appliance.pk).first()
            if locked is None:
                return None
            now_install = (Binding.objects.select_for_update().filter(appliance=locked, until__isnull=True)
                           .values_list("install_id", flat=True).first())
            if now_install is not None and now_install != install_id:
                continue  # it moved to another connector before the locks: take them again
            if locked.remove_requested_at is None:
                locked.remove_requested_at = now
                locked.save(update_fields=["remove_requested_at"])
            bindings._end_locked(locked, reason, now)
            rules.evaluate(locked, now)
            return locked
    raise NotRemoved(OTHER_FAILED, appliance.key)


def _finish(pk):
    """Step 2 for the appliance with ``pk``, already marked; False when it was gone already (another
    finisher removed it). Raises :class:`NotRemoved`."""
    from hub_settings import vault

    from .models import Mapping

    with transaction.atomic():
        locked = Appliance.objects.select_for_update().filter(pk=pk, remove_requested_at__isnull=False).first()
        if locked is None:
            with _tries_lock:
                _tries.pop(pk, None)
            return False
        key = locked.key
        try:
            store.forget(key)
        except Exception as exc:  # noqa: BLE001
            log.warning("appliances: removing %s: history didn't answer: %s", key, exc)
            raise NotRemoved(HISTORY_FAILED, key) from exc
        try:
            secret = Mapping.objects.filter(appliance_id=pk).values_list("esphome_key_secret", flat=True).first()
            if secret:
                vault.delete_secret(worker.VAULT_OWNER, secret)
            locked.delete()
        except Exception as exc:  # noqa: BLE001
            log.warning("appliances: removing %s failed after its history was deleted", key, exc_info=True)
            raise NotRemoved(OTHER_FAILED, key) from exc
    transaction.on_commit(worker.nudge)
    with _tries_lock:
        _tries.pop(pk, None)
    return True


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
    finish(marked.pk, marked.key)


def _failed(pk, step):
    with _tries_lock:
        n = _tries.get(pk, (0, 0, ""))[0] + 1
        _tries[pk] = (n, time.monotonic() + BACKOFF[min(n, len(BACKOFF)) - 1], step)


def last_failure(appliance):
    """The step the last attempt in this process failed at (``HISTORY_FAILED``/``OTHER_FAILED``), or ""."""
    with _tries_lock:
        return _tries.get(getattr(appliance, "pk", appliance), (0, 0, ""))[2]


def finish(pk, key=""):
    """One attempt now (the "Retry now" button), ignoring the backoff, for the appliance with ``pk``.
    Returns False when it was gone already. Raises :class:`NotRemoved`."""
    try:
        return _finish(pk)
    except NotRemoved as exc:
        _failed(pk, exc.step)
        raise


def finish_pending(pks=None, force=False):
    """Finish removals that were marked (an uninstall's Remove, a failure partway), by appliance pk.
    Returns ``(removed keys, still pending keys)``; never raises."""
    qs = Appliance.objects.filter(remove_requested_at__isnull=False).order_by("pk")
    if pks is not None:
        qs = qs.filter(pk__in=list(pks))
    removed, pending = [], []
    now = time.monotonic()
    for pk, key in qs.values_list("pk", "key"):
        with _tries_lock:
            due = force or _tries.get(pk, (0, 0, ""))[1] <= now
        if not due:
            pending.append(key)
            continue
        try:
            if finish(pk, key):
                removed.append(key)
        except NotRemoved:
            pending.append(key)
        except Exception:  # noqa: BLE001
            log.exception("appliances: removing %s failed", key)
            _failed(pk, OTHER_FAILED)
            pending.append(key)
    return removed, pending