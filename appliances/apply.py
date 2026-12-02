"""Applying what a connector decoded: current values, recent events, active signals, then the rules."""
import logging
import time
from datetime import datetime
from datetime import timezone as dt_timezone

from django.db import transaction
from django.utils import timezone

from . import history, identity
from .models import RECENT_EVENTS, ActiveSignal, Appliance, CurrentValue

log = logging.getLogger(__name__)


def _dt(epoch):
    return datetime.fromtimestamp(epoch, tz=dt_timezone.utc)


def apply(appliance, decoded, source, evaluate=True):
    """Store ``decoded`` (a checked ``bdh_sdk.appliances.Decoded``) for ``appliance`` from ``source``."""
    observed = decoded.observed_at or time.time()
    at = _dt(observed)
    now = timezone.now()
    with transaction.atomic():
        for sensor, value in decoded.values.items():
            current = CurrentValue.objects.filter(appliance=appliance, sensor=sensor).first()
            if current is None:
                CurrentValue.objects.create(appliance=appliance, sensor=sensor, value=value, observed_at=at,
                                            source=source)
            elif current.observed_at <= at:
                current.value, current.observed_at, current.source = value, at, source
                current.save(update_fields=["value", "observed_at", "source"])
        if decoded.events:
            locked = Appliance.objects.select_for_update().get(pk=appliance.pk)
            recent = [{"kind": e.kind, "at": e.observed_at, "data": e.data, "source": source}
                      for e in sorted(decoded.events, key=lambda e: -e.observed_at)]
            locked.recent_events = (recent + list(locked.recent_events or []))[:RECENT_EVENTS]
            locked.save(update_fields=["recent_events"])
        reported = getattr(decoded, "identity", None)  # bdh-sdk >= 0.60
        if reported:
            locked = Appliance.objects.select_for_update().get(pk=appliance.pk)
            merged = identity.merge_reported(locked.identity, reported)
            if merged is not None:
                locked.identity = appliance.identity = merged
                locked.save(update_fields=["identity"])
        for s in decoded.signals:
            if not s.active:
                ActiveSignal.objects.filter(appliance=appliance, code=s.code).delete()
                continue
            fields = {"family": s.family, "severity": s.severity, "text": s.text, "guest_text": s.guest_text,
                      "howto": s.howto.to_dict() if s.howto else None, "facts": s.facts,
                      "explains": list(s.explains), "updated": now}
            if not ActiveSignal.objects.filter(appliance=appliance, code=s.code).update(**fields):
                ActiveSignal.objects.create(appliance=appliance, code=s.code, since=now, **fields)
    try:
        if decoded.values:
            history.ingest(appliance, dict(decoded.values), observed, source)
        for e in decoded.events:
            history.ingest_event(appliance, e, source)
    except Exception:  # noqa: BLE001 - history must never lose the live state
        log.exception("appliances: history ingest failed for %s", appliance.key)
    if evaluate:
        from . import rules

        return rules.evaluate(appliance)
    return None
