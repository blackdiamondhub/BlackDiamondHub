"""Applying what a connector decoded: current values, recent events, active signals, then the rules.

Every write is fenced by a ticket (``appliances.bindings``): taken when the work started, compared
under the appliance's row lock here, :class:`~.bindings.Stale` when the appliance's connector or
mapping changed since. History is handed over only after the transaction commits, tagged with the
appliance pk (``appliance_history.store`` writes it only while that appliance exists and isn't being
removed).
"""
import logging
import time
from datetime import datetime
from datetime import timezone as dt_timezone

from django.db import transaction
from django.utils import timezone

from . import bindings, history, identity
from .bindings import Stale
from .models import RECENT_EVENTS, ActiveSignal, Appliance, CurrentValue, Mapping

log = logging.getLogger(__name__)

__all__ = ["Stale", "apply", "write_status"]


def _dt(epoch):
    return datetime.fromtimestamp(epoch, tz=dt_timezone.utc)


def _lock(appliance_id, ticket, served=None, auth=None):
    """Lock the appliance and check ``ticket`` (None: whatever is current, if it has a connector).
    Returns ``(appliance, ticket)``; raises :class:`Stale`.

    Every change of an appliance's binding or mapping version locks the appliance row first (lock
    order: install → appliance → binding → mapping → incident/delivery), so the ticket read here,
    under that lock, can't change before this transaction commits.

    ``served`` (who answered the connector calls that produced what is written:
    ``connector.answered_by``) is checked against the identity approved for the connector under the
    binding's row lock (``bindings.served_ok``), which every change of that identity takes first, so
    the commit can't race one. Without it (a report the app sent itself, a status) the supervisor is
    asked whether the admitted build still runs.

    ``auth`` (a write the connector sent itself, through the broker: ``(generation, fingerprint)`` of
    the token it was signed with) is checked the same way, under the binding's row lock: the token
    must still be one the install may run (``bindings.auth_ok``); retired meanwhile, it is refused."""
    locked = Appliance.objects.select_for_update().filter(pk=appliance_id).first()
    if locked is None:
        raise Stale(f"appliance {appliance_id} is gone")
    now = bindings.ticket(locked)
    if now[1] is None or locked.remove_requested_at is not None:
        raise Stale(f"{locked.key} has no connector")
    if now[4] is None:
        raise Stale(f"{locked.key}: its connector's running image isn't admitted")
    if ticket is not None and tuple(ticket) != tuple(now):
        raise Stale(f"{locked.key}: its connector or mapping changed")
    if served is not None:
        if now[4] and not served:
            raise Stale(f"{locked.key}: no record of who answered")
        if not bindings.served_ok(now[1], served):
            raise Stale(f"{locked.key}: answered by another build or token than the one approved")
        return locked, now
    if auth is not None and not bindings.auth_ok(now[1], auth):
        if bindings.auth_ok(now[1], auth, build=False):  # a token it may run, minted for another build
            raise Stale(f"{locked.key}: its connector's running image changed")
        raise Stale(f"{locked.key}: sent with a token that was retired")
    # The rows match; the build that produced this must also still be the one running, the supervisor
    # asked now (it may have swapped it after answering, before this commit).
    if not bindings.live(now[2], now[4]):
        raise Stale(f"{locked.key}: its connector's running image changed")
    return locked, now


def apply(appliance, decoded, source, evaluate=True, ticket=None, served=None, auth=None, evidence=None):
    """Store ``decoded`` (a checked ``bdh_sdk.appliances.Decoded``) for ``appliance`` from ``source``.

    ``ticket`` is what the work was started under (``bindings.ticket``); None checks only that the
    appliance has a connector now. ``served``: who answered the decode; ``auth``: the token a write
    the connector sent itself was signed with (:func:`_lock`). Raises :class:`Stale` (nothing
    written).

    ``evidence`` (M5 H2, S16.3): ``callable(locked, held)`` run in the same transaction after the values
    are written, under the same lock and binding/token re-check, so the report, its evidence and any
    reconciliation commit together or not at all."""
    observed = decoded.observed_at or time.time()
    at = _dt(observed)
    now = timezone.now()
    with transaction.atomic():
        locked, held = _lock(appliance.pk, ticket, served, auth)
        for sensor, value in decoded.values.items():
            current = CurrentValue.objects.filter(appliance=appliance, sensor=sensor).first()
            if current is None:
                CurrentValue.objects.create(appliance=appliance, sensor=sensor, value=value, observed_at=at,
                                            source=source)
            elif current.observed_at <= at:
                current.value, current.observed_at, current.source = value, at, source
                current.save(update_fields=["value", "observed_at", "source"])
        if decoded.events:
            recent = [{"kind": e.kind, "at": e.observed_at, "data": e.data, "source": source}
                      for e in sorted(decoded.events, key=lambda e: -e.observed_at)]
            locked.recent_events = (recent + list(locked.recent_events or []))[:RECENT_EVENTS]
            locked.save(update_fields=["recent_events"])
        reported = getattr(decoded, "identity", None)  # bdh-sdk >= 0.60
        if reported:
            merged = identity.merge_reported(locked.identity, reported)
            if merged is not None:
                locked.identity = appliance.identity = merged
                locked.save(update_fields=["identity"])
        for s in decoded.signals:
            if s.active and not rules_laundry_ok(locked.type, s):
                log.warning("appliances: %s: refused a %s signal with code %s (reserved for laundry machines)",
                            locked.key, s.family, s.code)
                continue
            if not s.active:
                ActiveSignal.objects.filter(appliance=appliance, code=s.code).delete()
                continue
            fields = {"family": s.family, "severity": s.severity, "text": s.text, "guest_text": s.guest_text,
                      "howto": s.howto.to_dict() if s.howto else None, "facts": s.facts,
                      "explains": list(s.explains), "updated": now}
            if not ActiveSignal.objects.filter(appliance=appliance, code=s.code).update(**fields):
                ActiveSignal.objects.create(appliance=appliance, code=s.code, since=now, **fields)
        if evidence is not None:
            evidence(locked, held)
        _history_on_commit(locked, held, dict(decoded.values), observed, list(decoded.events), source)
    if evaluate:
        from . import rules

        return rules.evaluate(appliance)
    return None


def _history_on_commit(appliance, held, values, observed, events, source):
    if not values and not events:
        return

    def write():
        try:
            if values:
                history.ingest(appliance, values, observed, source, version=held.version)
            for e in events:
                history.ingest_event(appliance, e, source)
        except Exception:  # noqa: BLE001 - history must never lose the live state
            log.exception("appliances: history ingest failed for %s", appliance.key)

    # Only once committed: a rolled-back reading never reaches history. Not checked against the
    # binding again: it was accepted under it (a Keep or a rebind keeps it); the store drops it only
    # if the appliance itself is removed (appliance_history.store.flush).
    transaction.on_commit(write)


def write_status(ticket, fields, evaluate):
    """The source worker's status for the mapping it reads (``Mapping`` fields), fenced like a
    reading. Raises :class:`Stale` (nothing written)."""
    from . import rules

    with transaction.atomic():
        locked, _held = _lock(ticket[0], ticket)
        Mapping.objects.filter(appliance=locked, version=ticket[3]).update(**fields)
    if evaluate:
        rules.evaluate(locked)


def rules_laundry_ok(appliance_type, s):
    from .rules import laundry_fault_allowed

    return laundry_fault_allowed(appliance_type, s.family, s.code)
