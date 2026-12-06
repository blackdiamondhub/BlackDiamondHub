"""Calls from the hub to a connector app's runtime, signed like every hub → app call."""
from bdh_sdk import appliances as ap

DECODE_PATH = "/_bdh/appliances/decode"
MAPPING_PATH = "/_bdh/appliances/mapping"
TIMEOUT = 15


class ConnectorError(Exception):
    pass


def _call(install, method, path, payload=None):
    import requests

    from broker import remote
    from broker.models import AppInstall

    from . import bindings

    # Read fresh: the caller's copy may predate an update. Only an admitted, verified image is asked
    # (appliances.bindings.admitted): never a replacement whose provenance hasn't been checked.
    fresh = AppInstall.objects.filter(pk=install.pk).first()
    if fresh is None:
        raise ConnectorError(f"{install.app_id} isn't installed")
    install = fresh
    if not install.enabled:
        raise ConnectorError(f"{install.app_id} is disabled")
    if not bindings.admitted(install):
        raise ConnectorError(f"{install.app_id}: its running image isn't admitted yet")
    try:
        response = remote.signed_request(install, method, path, payload, timeout=TIMEOUT)
    except (remote.RemoteError, requests.RequestException) as exc:
        raise ConnectorError(f"{install.app_id}: {type(exc).__name__}") from None
    if response.status_code != 200:
        raise ConnectorError(f"{install.app_id} {path}: HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError:
        raise ConnectorError(f"{install.app_id} {path}: not JSON") from None


def mapping(install):
    """The connector's :class:`~bdh_sdk.appliances.MappingSpec`; raises ConnectorError."""
    try:
        return ap.MappingSpec.from_dict(_call(install, "GET", MAPPING_PATH))
    except ValueError as exc:
        raise ConnectorError(f"{install.app_id}: bad mapping: {exc}") from None


def decode(appliance, snapshot, key=None, install=None):
    """``snapshot`` decoded by ``appliance``'s connector, checked against its type; raises ConnectorError.

    ``install`` pins the call to the connector the work started with (the source worker's ticket);
    None asks the one reading the appliance now. ``key`` replaces the appliance key the connector
    sees, so a replay of old readings keeps its own connector state (``appliances.backfill``).
    """
    from . import bindings

    if install is None:
        install = bindings.connector_of(appliance)
    if install is None:
        raise ConnectorError(f"{appliance.key}: no connector")
    ref = ap.ApplianceRef(key or appliance.key, appliance.type, appliance.name)
    body = _call(install, "POST", DECODE_PATH, {"appliance": ref.to_dict(), "snapshot": snapshot.to_dict()})
    try:
        return ap.Decoded.from_dict(body, type_id=appliance.type)
    except (TypeError, ValueError) as exc:
        raise ConnectorError(f"{install.app_id}: bad decode: {exc}") from None
