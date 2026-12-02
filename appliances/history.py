"""The appliances side of history: :mod:`.apply` hands every applied reading and event here.

The store itself (``appliance_history.store``) buffers and writes to the history
database; nothing here may fail the live path.
"""
from appliance_history import store

from .models import Mapping


def ingest(appliance, values, observed_at, source):
    """Record ``values`` (``{sensor: value}``) observed at epoch ``observed_at`` from ``source``."""
    if not store.enabled():
        return
    version = Mapping.objects.filter(appliance_id=appliance.pk).values_list("version", flat=True).first() or 0
    store.ingest(appliance.key, values, observed_at, source, units=store.units_for(appliance.type),
                 mapping_version=version)


def ingest_event(appliance, event, source):
    """Record one ``bdh_sdk.appliances.Event``."""
    store.ingest_event(appliance.key, event.kind, event.observed_at, event.data, source)
