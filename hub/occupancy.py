"""Occupancy participants: container apps that know what "away", "preparing"
and "home" mean for their devices (``bdh_sdk.occupancy``).

An orchestrator (today the lodge's AppDaemon modes engine, through the MCP
``occupancy`` tools) calls :func:`request` with the new state and then polls
:func:`status` until each app that accepted reports it is there.
"""
import logging

from bdh_sdk.occupancy import BadRequest, check_request, parse_arrival

log = logging.getLogger(__name__)


def participants():
    """Enabled container apps with occupancy hooks, in app order."""
    from hub.modes import plugins

    return [s for s in plugins() if getattr(s, "remote", False) and getattr(s, "occupancy", None)
            and getattr(s, "occupancy_status", None)]


def _select(apps):
    found = participants()
    if apps is None:
        return found, []
    wanted = list(dict.fromkeys(apps))
    by_id = {s.id: s for s in found}
    return [by_id[a] for a in wanted if a in by_id], [a for a in wanted if a not in by_id]


def request(state, request_id, arrival=None, apps=None, source=""):
    """Ask each participant (or just ``apps``) to go to ``state``.

    Returns one ``{"app", "label", "accepted", "error"}`` per app; an unknown
    app in ``apps`` is reported as not accepted. Raises ``BadRequest`` for an
    invalid state, request id or arrival.
    """
    from broker import remote
    from broker.models import AuditEntry

    check_request(state, request_id)
    when = parse_arrival(arrival)
    wire_arrival = when.isoformat() if when else None
    specs, unknown = _select(apps)
    out = []
    for spec in specs:
        error = ""
        try:
            remote.call_hook(spec.id, "occupancy", remote.OCCUPANCY_TIMEOUT, state=state,
                             request_id=request_id, arrival=wire_arrival)
        except remote.Refused as exc:
            error = f"refused: {exc}"
        except remote.RemoteError as exc:
            error = "app not responding"
            log.warning("occupancy %s -> %s: %s", state, spec.id, exc)
        except Exception as exc:  # noqa: BLE001 - one broken app mustn't stop the others
            error = "app not responding"
            log.exception("occupancy %s -> %s failed: %s", state, spec.id, exc)
        AuditEntry.record(spec.id, "occupancy.request", not error,
                          f"{state} {request_id}" + (f" by {source}" if source else "")
                          + (f": {error}" if error else ""))
        out.append({"app": spec.id, "label": spec.occupancy_label, "accepted": not error, "error": error})
    out.extend({"app": a, "label": "", "accepted": False, "error": "not an occupancy app"} for a in unknown)
    return out


def status(apps=None):
    """Each participant's ``occupancy_status``; an app that doesn't answer is
    reported with phase ``"failed"`` and ``reachable`` False."""
    from broker import remote

    specs, unknown = _select(apps)
    out = []
    for spec in specs:
        row = {"app": spec.id, "label": spec.occupancy_label, "reachable": True}
        try:
            value = remote.call_hook(spec.id, "occupancy_status")
            row.update({k: value.get(k) for k in ("state", "phase", "request_id", "detail", "updated")})
        except Exception as exc:  # noqa: BLE001
            log.warning("occupancy status %s: %s", spec.id, exc)
            row.update(state=None, phase="failed", request_id=None, detail="app not responding",
                       updated=None, reachable=False)
        out.append(row)
    out.extend({"app": a, "label": "", "reachable": False, "state": None, "phase": "failed",
                "request_id": None, "detail": "not an occupancy app", "updated": None} for a in unknown)
    return out


__all__ = ["BadRequest", "participants", "request", "status"]
