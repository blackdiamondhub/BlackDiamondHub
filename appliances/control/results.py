"""Commands as the screens show them (plan §7, UX rule 43): the words come from ``bdh_sdk.appliances.
result_text``, so a state or reason without words can't reach a screen as a code."""
from bdh_sdk import appliances as ap
from bdh_sdk import units

from .common import contract_of

#: The heater's mode words (§7.2; ``eco`` is the board's "Energy Saver").
MODE_WORDS = {"off": "Off", "eco": "Energy Saver", "heat_pump": "Heat pump", "high_demand": "High demand",
              "electric": "Electric"}
ON_OFF = {True: "On", False: "Off"}


def value_words(appliance, control, value):
    """``value`` of ``control`` in plain words: "Energy Saver", "Vacation On", "55°C" (hub units)."""
    contract = contract_of(appliance)
    ctl = contract.controls.get(control) if contract is not None else None
    label = ctl.label if ctl is not None and ctl.label else "Setting"  # every contract control has a label
    if value is None:
        return label
    if ctl is not None and ctl.type == "enum":
        return MODE_WORDS.get(value, str(value))  # water_heater/1's values all have words (test_control)
    if ctl is not None and ctl.type == "bool":
        return f"{label} {ON_OFF.get(bool(value))}"
    if ctl is not None and ctl.unit == "°C" and isinstance(value, (int, float)):
        return units.units().temp_text(float(value))
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return f"{value}{(' ' + ctl.unit) if ctl is not None and ctl.unit else ''}"


def clock(dt):
    """"2:05 PM" in the hub's zone (§7.1: 12-hour, no "Today")."""
    if dt is None:
        return ""
    from django.utils import timezone

    from ..rules import _local_tz

    local = timezone.localtime(dt, _local_tz())
    return f"{local.hour % 12 or 12}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"


_local = clock


def checking(cmd, now=None):
    """An ``accepted`` command the hub can't place (§7.1 "Checking"): its write may have left (an
    ``uncertain`` attempt) or its send deadline passed with nothing confirmed. It stays locked and ends
    as "Set" or "Not confirmed", never "Sent"."""
    from django.utils import timezone

    from ..models import CommandAttempt
    from .common import UNCERTAIN

    if cmd.state != "accepted":
        return False
    now = now or timezone.now()
    if getattr(cmd, "send_by", None) is not None and now > cmd.send_by:
        return True
    if not getattr(cmd, "pk", None):
        return False
    return CommandAttempt.objects.filter(command_id=cmd.pk, outcome=UNCERTAIN).exists()


def to_dict(cmd, appliance=None, device="water heater", now=None):
    """A command (or the ``_Reused`` stand-in) for the JSON the admin page and apps read."""
    state, reason = cmd.state, (cmd.reason or None)
    observed = ""
    if state == "observed" and appliance is not None and cmd.value_observed is not None:
        observed = f"{value_words(appliance, cmd.control, cmd.value_observed)} · {_local(cmd.observed_at)}"
    elif state == "failed" and reason == "not_applied" and appliance is not None and cmd.value_observed is not None:
        observed = f"The {device} is on {value_words(appliance, cmd.control, cmd.value_observed)}"
    waiting = f"Waiting for the {device}" if state == "dispatched" else ""
    if checking(cmd, now):
        words = ap.ResultText("spinner", "Checking", "pending", f"Waiting to hear from the {device}")
    else:
        words = ap.result_text(state, reason, waiting=waiting, observed=observed, device=device)
    out = {
        "command_id": str(cmd.command_id) if cmd.command_id else None,
        "state": state,
        "reason": reason,
        "final": state in ap.FINAL_STATES,
        "icon": words.icon, "words": words.words, "tone": words.tone, "detail": words.detail,
    }
    if getattr(cmd, "control", None):
        out.update(control=cmd.control, value=cmd.value, value_observed=cmd.value_observed,
                   who=cmd.label or "", via=cmd.via,
                   issued_at=cmd.issued_at.isoformat() if cmd.issued_at else None,
                   settled_at=cmd.settled_at.isoformat() if cmd.settled_at else None)
        if appliance is not None:
            out["value_text"] = value_words(appliance, cmd.control, cmd.value)
    return out
