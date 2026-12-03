"""Deleting appliances for good: from Settings > Connectors, or when their connector is uninstalled.

``Appliance.install`` is PROTECT, so this is the only way an appliance goes: nothing removes one as a
side effect of deleting its install row.
"""
import logging

from appliance_history import store

from . import worker

log = logging.getLogger(__name__)


def remove(appliance):
    """Delete ``appliance`` with its mapping, values, incidents, ESPHome key and history.

    History goes first, so an unreachable history database leaves everything in place.
    """
    from hub_settings import vault

    key = appliance.key
    store.forget(key)
    mapping = getattr(appliance, "mapping", None)
    if mapping is not None and mapping.esphome_key_secret:
        vault.delete_secret(worker.VAULT_OWNER, mapping.esphome_key_secret)
    appliance.delete()
    worker.nudge()
    try:
        store.forget(key)  # anything recorded while the worker was still reading it
    except Exception:  # noqa: BLE001 - the appliance is gone; a stray row is harmless
        log.warning("history: couldn't clear late rows for removed appliance %s", key, exc_info=True)


def remove_all(install):
    """Remove every appliance ``install`` serves (its connector is being uninstalled)."""
    for appliance in list(install.appliances.all()):
        remove(appliance)
