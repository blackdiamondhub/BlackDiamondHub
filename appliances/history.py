"""The appliances side of history: :mod:`.apply` hands every applied reading and event here.

The store itself (``appliance_history.store``) buffers and writes to the history database; nothing
here may fail the live path. With a ``ticket`` (``appliances.bindings``) the rows go into the buffer
only while the appliance's connector and mapping are still the ones the work started under.
"""
from appliance_history import store

from .models import Mapping


def _fenced(ticket, write):
    if ticket is None:
        write()
        return
    from . import bindings

    store.append_if(lambda: bindings.still(ticket), write)


def ingest(appliance, values, observed_at, source, ticket=None):
    """Record ``values`` (``{sensor: value}``) observed at epoch ``observed_at`` from ``source``."""
    if not store.enabled():
        return
    version = (ticket[2] if ticket is not None else
               Mapping.objects.filter(appliance_id=appliance.pk).values_list("version", flat=True).first() or 0)
    _fenced(ticket, lambda: store.ingest(appliance.key, values, observed_at, source,
                                         units=store.units_for(appliance.type), mapping_version=version))


def ingest_event(appliance, event, source, ticket=None):
    """Record one ``bdh_sdk.appliances.Event``."""
    _fenced(ticket, lambda: store.ingest_event(appliance.key, event.kind, event.observed_at, event.data, source))
