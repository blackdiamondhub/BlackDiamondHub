"""States, outcomes and small helpers shared by the control modules."""
import hashlib
import json
from datetime import timedelta

from bdh_sdk import appliance_contracts as contracts

# Command states (S2).
ACCEPTED, DISPATCHED, OBSERVED, TIMED_OUT, REFUSED, FAILED = (
    "accepted", "dispatched", "observed", "timed_out", "refused", "failed")
#: M5 H2 §13.4: a class-C command whose connector positively confirmed the write (``execute_results: 2``).
CONFIRMED = "confirmed"
FINAL = (OBSERVED, CONFIRMED, TIMED_OUT, REFUSED, FAILED)
#: Open states. A class-C ``dispatched`` with ``settled_at`` set is final ("Sent", §13.2): every query of
#: open commands also filters ``settled_at__isnull=True``.
OPEN = (ACCEPTED, DISPATCHED)

# Settle classes (§13.1), frozen on the command at accept.
VALUE_MATCH, ATTEMPT_BOUND, NO_SENSOR = "A", "B", "C"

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


class SettleClassError(ValueError):
    """A control whose observe rule fits no settle class (§13.1): rejected, never defaulted."""


def settle_class(ctl):
    """§13.1, one branch per row: state or action with ``equals: "value"`` → A (value match); action with
    ``changes: true`` → B (attempt-bound only); an explicit ``observe=None`` → C (no sensor). Anything
    else (state with ``changes``, both or neither key, unknown keys, no sensor) raises
    :class:`SettleClassError`. Nothing reaches C by falling through."""
    kind = getattr(ctl, "kind", None)
    obs = getattr(ctl, "observe", None)
    if kind not in ("state", "action"):
        raise SettleClassError(f"unknown control kind {kind!r}")
    if obs is None:
        return NO_SENSOR
    if not isinstance(obs, dict) or set(obs) - {"sensor", "equals", "changes", "within", "tolerance"} \
            or not isinstance(obs.get("sensor"), str) or not obs.get("sensor"):
        raise SettleClassError("observe must name a sensor and only known keys")
    equals, changes = obs.get("equals"), obs.get("changes")
    if equals == "value" and changes is None:
        return VALUE_MATCH
    if changes is True and equals is None and kind == "action":
        return ATTEMPT_BOUND
    if changes is True and equals is None and kind == "state":
        raise SettleClassError("a state control can't settle on changes: its result is a value")
    raise SettleClassError('observe needs exactly one of equals: "value" or changes: true')


def check_settle_classes(contract):
    """Every control of ``contract`` has a settle class; raises :class:`SettleClassError` naming the first
    that has none."""
    for name, ctl in sorted((contract.controls or {}).items()) if contract is not None else ():
        try:
            settle_class(ctl)
        except SettleClassError as exc:
            raise SettleClassError(f"control {name!r}: {exc}") from None


def freeze_rule(ctl):
    """The observe rule frozen on a command at accept (§13.5): sensor, ``equals``|``changes``, ``within`` and
    the numeric tolerance (``half_step`` resolved against the control's step). None for class C."""
    obs = getattr(ctl, "observe", None)
    if obs is None:
        return None
    tol = obs.get("tolerance", 0)
    if tol == "half_step":
        tol = float(getattr(ctl, "step", 0) or 0) / 2
    rule = {"sensor": obs["sensor"], "within": obs.get("within"), "tolerance": float(tol or 0)}
    if obs.get("changes") is True:
        rule["changes"] = True
    else:
        rule["equals"] = "value"
    return rule


def rule_matches(rule, target, reading):
    """Whether ``reading`` shows ``target`` under the frozen ``rule`` (``changes``: any reading)."""
    import math

    if reading is None or not rule:
        return False
    if rule.get("changes"):
        return True
    if isinstance(target, bool) or isinstance(reading, bool):
        return target is reading or target == reading
    if isinstance(target, (int, float)) and isinstance(reading, (int, float)):
        if not (math.isfinite(target) and math.isfinite(reading)):
            return False
        return abs(float(reading) - float(target)) <= float(rule.get("tolerance") or 0) + 1e-9
    return target == reading
