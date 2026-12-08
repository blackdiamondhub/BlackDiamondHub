"""States, outcomes and small helpers shared by the control modules."""
import hashlib
import json
from datetime import timedelta

from bdh_sdk import appliance_contracts as contracts

# Command states (S2).
ACCEPTED, DISPATCHED, OBSERVED, TIMED_OUT, REFUSED, FAILED = (
    "accepted", "dispatched", "observed", "timed_out", "refused", "failed")
FINAL = (OBSERVED, TIMED_OUT, REFUSED, FAILED)
OPEN = (ACCEPTED, DISPATCHED)

# Attempt outcomes (the physical-send ledger, §5.3).
CLAIMED, SENDING, SENT, NOT_SENT, UNCERTAIN = "claimed", "sending", "sent", "not_sent", "uncertain"
OUTSTANDING = (CLAIMED, SENDING)

# Transports.
INHUB = "inhub_esphome"
EXECUTE = "execute"

# Principal classes and how a command came in.
ADMIN, GUEST, HUB = "admin", "guest", "hub"

#: How long a caller may take to reach the device (the send deadline), by default.
SEND_WITHIN = timedelta(seconds=15)
#: S16.5: an open command with a sent or uncertain attempt ends this long after ``observe_by``.
OBSERVE_GRACE = timedelta(seconds=5)
#: The connector's clock-skew margin for an execute attempt's latest possible send (§5.3).
EXECUTE_SKEW = timedelta(seconds=5)
#: A fenced reading this long after the send that shows another value can end ``not_applied`` (§5.6).
SETTLE = timedelta(seconds=10)
#: The handoff to the Runner's loop: how long the dispatcher waits (§5.4).
HANDOFF_WAIT = 1.0
#: An intent lasts this long (§5.8).
INTENT_FOR = timedelta(hours=24)
#: Request ids are remembered this long (§5.7).
REQUEST_FOR = timedelta(hours=24)


def contract_of(appliance):
    """``appliance``'s :class:`~bdh_sdk.appliance_contracts.Contract`, or None. The hub's contract
    registry (M5) takes over extensions; base types come from the SDK."""
    type_id = getattr(appliance, "type", appliance)
    try:
        from appliances import registry  # M5's hub registry, when present
    except ImportError:
        registry = None
    if registry is not None and hasattr(registry, "get"):
        try:
            # An appliance: the contract its connector was bound with (an extension id or its base type).
            got = registry.get(appliance)
        except Exception:  # noqa: BLE001 - an unknown or broken registration: no controls
            got = None
        if got is not None:
            return got
    return contracts.BASE.get(type_id)


def spec_digest(spec):
    """SHA-256 of a mapping's approved spec, canonical JSON."""
    raw = json.dumps(spec or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def payload_digest(key, control, value, forced):
    raw = json.dumps({"key": key, "control": control, "value": value, "forced": bool(forced)},
                     sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def command_roles(spec):
    """The mapping spec's ``command=True`` roles, sorted."""
    roles = (spec or {}).get("roles") or {}
    return sorted(r for r, d in roles.items() if isinstance(d, dict) and d.get("command"))


def transport_for(appliance):
    """M5 H2 §1, the one server-side rule: how the hub may command ``appliance`` (re-derived from its row
    at every decision, never trusted from a stored value). ``execute`` for an appliance a connector
    registered (``source_app`` and ``local_id``) with no Mapping, ``inhub_esphome`` for one with a Mapping
    and no registration, else None (both at once fails closed too)."""
    from ..models import Appliance, Mapping

    pk = getattr(appliance, "pk", appliance)
    row = appliance if isinstance(appliance, Appliance) else Appliance.objects.filter(pk=pk).first()
    if row is None:
        return None
    registered = bool((row.source_app or "").strip() and (row.local_id or "").strip())
    mapped = Mapping.objects.filter(appliance_id=row.pk).exists()
    if registered and not mapped:
        return EXECUTE
    if mapped and not registered:
        return INHUB
    return None


# What an execute approval covers (M5 H2 §2.2): every field of a control that changes what may be sent or by
# whom, and the contract-wide rate and sensitivity. Titles, units, sensors and readback rules don't.
_AUTHORITY_FIELDS = ("type", "kind", "min", "max", "step", "values", "fields", "rate", "guest", "confirm")


def authority_digest(contract):
    """SHA-256 of the authority part of an **effective** contract (base merged with its approved
    extension): two builds with the same contract id but a wider range, a new control or a looser rate
    differ. "" for None."""
    if contract is None:
        return ""
    controls = {}
    for name, c in sorted((contract.controls or {}).items()):
        d = c.to_dict() if hasattr(c, "to_dict") else dict(c)
        controls[name] = {k: d.get(k) for k in _AUTHORITY_FIELDS if d.get(k) not in (None, {}, [], False)}
    body = {"controls": controls, "rate": contract.rate or {}, "sensitivity": contract.sensitivity or "normal"}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def control_names(contract):
    """The control names an execute approval of ``contract`` covers, sorted."""
    return sorted((contract.controls or {}).keys()) if contract is not None else []
