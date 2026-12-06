"""Calls from the hub to a connector app's runtime, signed like every hub → app call."""
from bdh_sdk import appliances as ap

DECODE_PATH = "/_bdh/appliances/decode"
MAPPING_PATH = "/_bdh/appliances/mapping"
TIMEOUT = 15


class ConnectorError(Exception):
    pass


ANY = object()  # no particular image: whichever admitted image runs now


def _call(install, method, path, payload=None, image=ANY):
    import requests

    from broker import remote
    from broker.models import AppInstall

    from . import bindings

    # Read fresh: the caller's copy may predate an update. Only an admitted, verified image is asked
    # (appliances.bindings.admitted_now, the supervisor asked now): never a replacement whose
    # provenance hasn't been checked. ``image`` pins the call to the image the work was started for
    # (its ticket): checked before every send (a wake, a retry) and once the answer is in, and every send
    # is pinned to it at the app's end too (the supervisor forwards it only while that build runs, no swap
    # in between: ``broker.remote.signed_request``'s ``image``).
    fresh = AppInstall.objects.filter(pk=install.pk).first()
    if fresh is None:
        raise ConnectorError(f"{install.app_id} isn't installed")
    install = fresh
    if not install.enabled:
        raise ConnectorError(f"{install.app_id} is disabled")
    now = bindings.admitted_now(install)
    if now is None or (image is not ANY and now != image):
        raise ConnectorError(f"{install.app_id}: its running image isn't admitted yet")
    pinned = now

    def guard():
        return bindings.admitted_now(install) == pinned

    try:
        response = remote.signed_request(install, method, path, payload, timeout=TIMEOUT, guard=guard,
                                         image=pinned or None)
    except (remote.RemoteError, requests.RequestException) as exc:
        raise ConnectorError(f"{install.app_id}: {type(exc).__name__}") from None
    if response.status_code != 200:
        raise ConnectorError(f"{install.app_id} {path}: HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError:
        raise ConnectorError(f"{install.app_id} {path}: not JSON") from None


def mapping(install, image=ANY):
    """The connector's :class:`~bdh_sdk.appliances.MappingSpec`; raises ConnectorError."""
    try:
        return ap.MappingSpec.from_dict(_call(install, "GET", MAPPING_PATH, image=image))
    except ValueError as exc:
        raise ConnectorError(f"{install.app_id}: bad mapping: {exc}") from None


def decode(appliance, snapshot, key=None, install=None, image=ANY):
    """``snapshot`` decoded by ``appliance``'s connector, checked against its type; raises ConnectorError.

    ``install`` pins the call to the connector the work started with (the source worker's ticket),
    ``image`` to the image it was admitted for (the ticket's); None asks the one reading the
    appliance now. ``key`` replaces the appliance key the connector sees, so a replay of old readings
    keeps its own connector state (``appliances.backfill``).
    """
    from . import bindings

    if install is None:
        install = bindings.connector_of(appliance)
    if install is None:
        raise ConnectorError(f"{appliance.key}: no connector")
    if image is None:
        raise ConnectorError(f"{appliance.key}: its connector's image isn't admitted")
    ref = ap.ApplianceRef(key or appliance.key, appliance.type, appliance.name)
    body = _call(install, "POST", DECODE_PATH, {"appliance": ref.to_dict(), "snapshot": snapshot.to_dict()},
                 image=image)
    try:
        return ap.Decoded.from_dict(body, type_id=appliance.type)
    except (TypeError, ValueError) as exc:
        raise ConnectorError(f"{install.app_id}: bad decode: {exc}") from None
