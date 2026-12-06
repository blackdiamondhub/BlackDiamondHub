"""The appliances side of history: :mod:`.apply` hands every applied reading and event here, after the
hub transaction that accepted them committed.

The store itself (``appliance_history.store``) buffers and writes to the history database; nothing
here may fail the live path. The rows carry the appliance's pk: the store writes them only while that
appliance still owns its key and isn't being removed (checked across processes when it flushes), so
an observation accepted before a Keep or a change of connector is kept, and nothing lands after a
removal.
"""
from appliance_history import store

from .models import Mapping


def ingest(appliance, values, observed_at, source, version=None):
    """Record ``values`` (``{sensor: value}``) observed at epoch ``observed_at`` from ``source``, under
    mapping ``version`` (the one the reading was accepted under; None reads the current one)."""
    if not store.enabled():
        return
    if version is None:
        version = Mapping.objects.filter(appliance_id=appliance.pk).values_list("version", flat=True).first() or 0
    store.ingest(appliance.key, values, observed_at, source, units=store.units_for(appliance.type),
                 mapping_version=version, appliance_pk=appliance.pk)


def ingest_event(appliance, event, source):
    """Record one ``bdh_sdk.appliances.Event``."""
    store.ingest_event(appliance.key, event.kind, event.observed_at, event.data, source, appliance_pk=appliance.pk)