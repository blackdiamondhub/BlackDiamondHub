"""Deleting appliances for good: from Settings > Connectors, or when their connector is uninstalled
with "Remove them and their history".

Nothing removes an appliance as a side effect of deleting its install row (``legacy_install`` is
PROTECT and bindings outlive their install). The order, every time:

1. persist the intent (``remove_requested_at``) and end the connector, in one transaction (locks:
   install, appliance, binding), so every ticket in flight is stale and nothing new is written
   (``appliances.bindings``). The permission to delete history (``remove_confirmed_at``) is given at
   once for "Delete appliance", and for an uninstall's "Remove them" only after the supervisor
   confirmed the app is gone (:func:`confirm`; a refused uninstall cancels it: :func:`cancel_prepared`);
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


def mark(appliance, reason="removed", now=None, confirmed=True):
    """Step 1: the removal intent plus the end of its connector, committed. Idempotent. Locks in the
    hub's order: the connector's install, then the appliance, then its binding; under the key's
    exclusive history fence, so a buffered heartbeat or a backfill checked before it can't land after.

    ``confirmed`` False (an uninstall's "Remove them", before the supervisor confirmed the app is
    gone) only prepares it: fenced and silent, but nothing is deleted until :func:`confirm`;
    :func:`cancel_prepared` (the uninstall was refused) leaves it with no connector instead."""
    from broker.models import AppInstall

    from . import bindings, rules
    from .models import Binding

    now = now or timezone.now()
    for _attempt in range(5):
        with bindings.history_fence([appliance.key]), rules._lock, transaction.atomic():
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
            fields = []
            if locked.remove_requested_at is None:
                locked.remove_requested_at = now
                fields.append("remove_requested_at")
            if confirmed and locked.remove_confirmed_at is None:
                locked.remove_confirmed_at = now
                fields.append("remove_confirmed_at")
            if fields:
                locked.save(update_fields=fields)
            bindings._end_locked(locked, reason, now)
            rules.evaluate(locked, now)
            return locked
    raise NotRemoved(OTHER_FAILED, appliance.key)


def confirm(pks, now=None):
    """Let the prepared removals of ``pks`` delete history (the supervisor confirmed the app is gone).
    Returns the pks confirmed."""
    now = now or timezone.now()
    pks = list(pks or ())
    with transaction.atomic():
        rows = list(Appliance.objects.select_for_update().filter(
            pk__in=pks, remove_requested_at__isnull=False, remove_confirmed_at__isnull=True)
            .order_by("pk").values_list("pk", flat=True))
        Appliance.objects.filter(pk__in=rows).update(remove_confirmed_at=now)
    return rows


def cancel_prepared(pks):
    """The uninstall these removals were prepared for didn't happen: they stay, with no connector
    (like Keep). Confirmed removals are never cancelled. Returns the keys kept."""
    from broker.models import AuditEntry

    pks = list(pks or ())
    with transaction.atomic():
        rows = list(Appliance.objects.select_for_update().filter(
            pk__in=pks, remove_requested_at__isnull=False, remove_confirmed_at__isnull=True)
            .order_by("pk").values_list("pk", "key"))
        Appliance.objects.filter(pk__in=[pk for pk, _k in rows]).update(remove_requested_at=None)
        for _pk, key in rows:
            AuditEntry.record("appliances", "appliance_remove", False, f"{key}: kept, the uninstall didn't happen")
    transaction.on_commit(worker.nudge)
    return [k for _pk, k in rows]


def prepared(pks=None):
    """Appliances whose removal is prepared but not confirmed, pk order."""
    qs = Appliance.objects.filter(remove_requested_at__isnull=False, remove_confirmed_at__isnull=True).order_by("pk")
    if pks is not None:
        qs = qs.filter(pk__in=list(pks))
    return qs


def resolve_prepared(pks=None):
    """Worker housekeeping (and "Retry now"): decide prepared removals whose uninstall was interrupted.

    Per appliance, the connector install its last binding named: its row gone (the uninstall
    finished) confirms it. Otherwise, under that app's lease (busy: an uninstall is still running, so
    it is skipped), the supervisor is asked: it doesn't know the app (the container is gone) confirms;
    it still runs it, or the install isn't a container, cancels (the uninstall didn't happen); no
    answer leaves it prepared. Never raises. Returns ``(confirmed pks, cancelled keys)``."""
    from broker import leases, supervisor
    from broker.models import AppInstall

    from .models import Binding

    confirmed, cancelled = [], []
    for a in list(prepared(pks)):
        last = Binding.objects.filter(appliance=a).order_by("-since", "-pk").values_list("install_id", "app_id").first()
        install_id, app_id = last if last else (None, "")
        try:
            if install_id is None or not AppInstall.objects.filter(pk=install_id).exists():
                confirmed += confirm([a.pk])
                continue
            with leases.held(app_id, "resolve"):
                row = AppInstall.objects.filter(pk=install_id).first()
                if row is None:
                    confirmed += confirm([a.pk])
                    continue
                if not row.is_container or not supervisor.enabled():
                    cancelled += cancel_prepared([a.pk])
                    continue
                try:
                    supervisor.get_app(app_id)
                except supervisor.NotFound:
                    confirmed += confirm([a.pk])
                    continue
                except supervisor.SupervisorError as exc:
                    log.info("appliances: %s: removal still prepared (%s)", a.key, exc)
                    continue
                cancelled += cancel_prepared([a.pk])
        except leases.Busy:
            continue
        except Exception:  # noqa: BLE001 - housekeeping
            log.exception("appliances: resolving the removal of %s failed", a.key)
    return confirmed, cancelled


def _finish(pk):
    """Step 2 for the appliance with ``pk``, already marked; False when it was gone already (another
    finisher removed it). Raises :class:`NotRemoved`."""
    from hub_settings import vault

    from . import bindings
    from .models import Mapping

    key = Appliance.objects.filter(pk=pk).values_list("key", flat=True).first()
    if key is None:
        with _tries_lock:
            _tries.pop(pk, None)
        return False
    # The key's exclusive history fence before the row lock (the order every connector change uses).
    with bindings.history_fence([key]), transaction.atomic():
        locked = (Appliance.objects.select_for_update()
                  .filter(pk=pk, remove_requested_at__isnull=False, remove_confirmed_at__isnull=False).first())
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
    """Finish confirmed removals (an uninstall's Remove once the app is gone, a failure partway), by
    appliance pk. Prepared ones (not confirmed) are left alone. Returns ``(removed keys, still pending
    keys)``; never raises."""
    qs = Appliance.objects.filter(remove_requested_at__isnull=False, remove_confirmed_at__isnull=False).order_by("pk")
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