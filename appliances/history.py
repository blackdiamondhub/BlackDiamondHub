"""Where observations will be written to the history DB (design §7, a later slice).

No-ops for now; :mod:`.apply` calls them for every applied reading and event.
"""


def ingest(appliance, values, observed_at, source):
    """Record ``values`` (``{sensor: value}``) observed at epoch ``observed_at`` from ``source``."""


def ingest_event(appliance, event, source):
    """Record one ``bdh_sdk.appliances.Event``."""
