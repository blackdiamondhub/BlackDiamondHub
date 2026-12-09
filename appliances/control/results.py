"""Commands as the screens show them (plan §7, UX rule 43): the words come from ``bdh_sdk.appliances.
result_text``, so a state or reason without words can't reach a screen as a code."""
from bdh_sdk import appliances as ap
from bdh_sdk import units

from .common import CONFIRMED, FINAL, contract_of

#: The heater's mode words (§7.2; ``eco`` is the board's "Energy Saver" preset; the hub says "Eco").
MODE_WORDS = {"off": "Off", "eco": "Eco", "heat_pump": "Heat pump", "high_demand": "High demand",
              "electric": "Electric"}
ON_OFF = {True: "On", False: "Off"}


def value_words(appliance, control, value):
    """``value`` of ``control`` in plain words: "Eco", "Vacation On", "55°C" (hub units)."""
    contract = contract_of(appliance)
    ctl = contract.controls.get(control) if contract is not None else None
    label = ctl.label if ctl is not None and ctl.label else "Setting"  # every contract control has a label
    if value is None or isinstance(value, (dict, list)):
        return label  # a structured value (a schedule edit) reads as its control, never as a dict
    if ctl is not None and ctl.type == "enum":
        try:
            return MODE_WORDS.get(value, str(value))  # water_heater/1's values all have words (test_control)
        except TypeError:
            return str(value)
    if ctl is not None and ctl.type == "bool":
        return f"{label} {ON_OFF.get(bool(value))}"
    if ctl is not None and ctl.unit == "°C" and isinstance(value, (int, float)):
        return units.units().temp_text(float(value))
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    unit = unit_words(ctl.unit, value) if ctl is not None else ""
    return f"{value}{(' ' + unit) if unit else ''}"


def unit_words(unit, value):
    """``unit`` as it reads after ``value``: a counted word unit is singular for exactly one ("1 portion",
    "2 portions"); symbols ("%", "°C", "kWh") never change."""
    if not unit:
        return ""
    if unit.isalpha() and unit.islower() and unit.endswith("s") and len(unit) > 2 \
            and not isinstance(value, bool) and isinstance(value, (int, float)) and abs(value) == 1:
        return unit[:-1]
    return unit


def clock(dt):
    """"2:05 PM" in the hub's zone (§7.1: 12-hour, no "Today")."""
    if dt is None:
        return ""
    from django.utils import timezone

    from ..rules import _local_tz

    local = timezone.localtime(dt, _local_tz())
    return f"{local.hour % 12 or 12}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"


_local = clock


def reported(appliance, control):
    """The value ``control`` reads now (its ``observe`` sensor's current value), or None."""
    contract = contract_of(appliance)
    ctl = contract.controls.get(control) if contract is not None else None
    sensor = (ctl.observe or {}).get("sensor") if ctl is not None else None
    if not sensor:
        return None
    from ..models import CurrentValue

    row = CurrentValue.objects.filter(appliance_id=appliance.pk, sensor=sensor).first()
    return row.value if row is not None else None


def state_line(appliance, control, value, device, still=False):
    """What ``control`` is at, as a result's second line (UX): "The water heater is on Eco",
    "Vacation is still Off", "The water heater is still set to 52°C". "" for no value."""
    if value is None:
        return ""
    contract = contract_of(appliance)
    ctl = contract.controls.get(control) if contract is not None else None
    if ctl is not None and ctl.type == "bool":
        return f"{ctl.label or 'It'} is {'still ' if still else ''}{ON_OFF.get(bool(value))}"
    words = value_words(appliance, control, value)
    if ctl is not None and ctl.type == "enum":
        return f"The {device} is on {words}"  # A7's approved words
    return f"The {device} is {'still ' if still else ''}set to {words}"


def _period(seconds):
    return {3600: "hourly", 86400: "daily"}.get(seconds, "")


def _limit_words(appliance, cmd):
    """"Not changed: the hourly limit was reached" (UX), naming the window of the limit it hit."""
    from bdh_sdk.appliance_contracts import parse_rate

    contract = contract_of(appliance)
    ctl = contract.controls.get(cmd.control) if contract is not None else None
    rate = (ctl.rate or {}) if ctl is not None else {}
    if cmd.reason == "cap_reached":
        spec = rate.get("cap") or (getattr(contract, "rate", None) or {}).get("appliance_cap")
    else:
        spec = rate.get(getattr(cmd, "principal_class", "") or "admin")
    try:
        period = _period(parse_rate(spec)[1]) if spec else ""
    except ValueError:
        period = ""
    return f"Not changed: the {period + ' ' if period else ''}limit was reached"


#: The hub's words where they differ from the SDK's generic ones (UX review of the control UI).
_HUB_WORDS = {"control_not_approved": "Not changed: an admin hasn't allowed this control yet"}

#: The hub's second line for every SDK reason. The SDK's ``REASON_WORDS`` stay generic (they serve every
#: app); the hub is the one place a user-facing result line is worded, so every reason in
#: ``bdh_sdk.appliances.REASONS`` must have an entry here (``test_control_ui``), or a new SDK reason would
#: reach a screen in generic words. ``{device}`` is the appliance's name ("water heater").
REASON_WORDS = {
    "invalid_value": "That value isn't allowed.",
    "unknown_control": "This control isn't available.",
    "not_granted": "This app can't control it.",
    "needs_ticket": "Nobody is signed in to approve it.",
    "bad_ticket": "The approval ran out. Try again.",
    "guest_not_allowed": "Guests can't change this.",
    "not_shared": "It isn't shared with guests.",
    "needs_screen": "Hold the button on the hub screen to do this.",
    "rate_limited": "Too many changes. Try again shortly.",
    "cap_reached": "Limit reached for now.",
    "control_not_approved": "An admin hasn't allowed this control yet.",
    "writes_disabled": "Control is off for this hub.",
    "paused": "Control is paused for now. Try again later.",  # P1: PAUSED_GUEST, the guest-safe default
    "local_override": "Someone changed it at the {device}.",
    "request_id_reused": "A different change was already sent.",
    "authority_changed": "Who can change it was updated just now.",
    "no_connector": "No connector is set up for the {device}.",
    "connector_changed": "Its connector changed. Try again.",
    "stale_attempt": "A newer try replaced this one.",
    "not_bound": "Its connector isn't connected.",
    "hub_unreachable": "The connector couldn't reach the hub. Try again.",
    "not_admitted": "Its connector isn't approved.",
    "source_unavailable": "The hub lost its link to the {device}. Try again in a minute.",
    "not_ready": "The connector is starting. Try again shortly.",
    "deadline": "Took too long. Try again.",
    "handoff_timeout": "The hub was busy. Try again.",
    "send_error": "Couldn't send it. Try again.",
    "invalid_translation": "The connector couldn't send that value.",
    "fence_mismatch": "The connector was just updated. Try again.",
    "already_permitted": "It was already sent once.",
    "offline": "The {device} is offline.",
    "busy": "The {device} is busy. Try again shortly.",
    "device_refused": "The {device} refused it.",
    "not_applied": "The {device} shows another value.",
    "superseded": "Replaced by a newer change.",
}


#: §11 quiesce copy (UX). The guest line is also every guest's ``writes_disabled`` line, whatever the cause:
#: no guest string names the hub, maintenance or rollback.
PAUSED_GUEST = "Control is paused for now. Try again later."
PAUSED_ADMIN = "Control is paused for maintenance."
PAUSED_VOICE = "Appliance control is paused right now. Try again later."
#: The wire reason set this hub can speak: 1 is the SDK 0.66 set, 2 adds ``paused`` (P1, SDK 0.67.0b1).
REASONS_LEVEL = 2


def wire_reason(cmd, reasons=1):
    """The reason a consumer sees for ``cmd`` (P1): ``paused`` for a quiesce refusal when the caller said it
    understands reason set 2, else the stored reason (``writes_disabled``). Every consumer op and push goes
    through here (``test_m5_h2``: a static check over the module)."""
    reason = getattr(cmd, "reason", "") or None
    if reason == "writes_disabled" and getattr(cmd, "cause", "") == "paused" and (reasons or 1) >= 2:
        return "paused"
    return reason


def paused_line(cmd):
    """The second line for a command refused because control is paused, else None."""
    if getattr(cmd, "reason", "") == "writes_disabled" and getattr(cmd, "cause", "") == "paused":
        return PAUSED_GUEST
    return None


#: §13.6 voice line for a ``confirmed`` result (UX): "<App> confirmed it."
CONFIRMED_VOICE = "{app} confirmed it."


def _final_dispatched(cmd):
    """A class-C ``dispatched`` the sweep closed (§13.2): "Sent", terminal."""
    return getattr(cmd, "state", "") == "dispatched" and getattr(cmd, "settled_at", None) is not None


def is_final(cmd):
    """Whether ``cmd``'s result is final: a final state, or a terminal ``dispatched``."""
    return getattr(cmd, "state", "") in FINAL or _final_dispatched(cmd)


def wire_state(cmd, reasons=1):
    """The state a consumer at level ``reasons`` sees: ``confirmed`` needs level 2 (SDK 0.67); a level-1
    reader gets ``dispatched`` with ``final: true`` ("Sent"). Never ``observed`` for class C."""
    state = getattr(cmd, "state", "")
    if state == CONFIRMED and (reasons or 1) < 2:
        return "dispatched"
    return state


def confirmer(cmd, appliance=None):
    """The name of the app that confirmed ``cmd`` (its connector), from ``broker.names`` only."""
    from broker.names import name_for

    from ..models import Appliance

    if appliance is None:
        appliance = Appliance.objects.filter(pk=getattr(cmd, "appliance_id", None)).first()
    app_id = getattr(appliance, "source_app", "") or ""
    return name_for(app_id) if app_id else "its app"


def confirmed_voice(cmd, appliance=None):
    """What the voice assistant says for a ``confirmed`` result."""
    return CONFIRMED_VOICE.format(app=confirmer(cmd, appliance))


def reason_line(reason, device):
    """The hub's second line for ``reason`` (:data:`REASON_WORDS`), naming the device. A reason the hub
    hasn't worded yet (a newer SDK) falls back to the SDK's words; ``test_control_ui`` fails on that in CI."""
    words = REASON_WORDS.get(reason)
    return words.format(device=device) if words else ap.REASON_WORDS.get(reason, "")


def _hub_detail(words, reason, device):
    """``words.detail`` with the SDK's generic reason line swapped for the hub's. A detail
    :func:`~bdh_sdk.appliances.result_text` built itself (the value read back, "Waiting for …") is kept."""
    if reason and words.detail == ap.REASON_WORDS.get(reason):
        return reason_line(reason, device)
    return words.detail


def _named(text, device):
    """No line the hub shows says "the device": it names the device (UX)."""
    if not text:
        return text
    return text.replace("the device", f"the {device}").replace("The device", f"The {device}")


def _hub_words(cmd, words, appliance, device):
    """The hub's result words: :func:`bdh_sdk.appliances.result_text`'s (which refuses any code without
    words), with the device named, the limit and approval wording UX set, and the current state as the
    second line of every "Not changed" result."""
    head, detail = words.words, _hub_detail(words, cmd.reason, device)
    if cmd.state == "refused":
        if cmd.reason in ("rate_limited", "cap_reached"):
            head = _limit_words(appliance, cmd)
        elif cmd.reason in _HUB_WORDS:
            head = _HUB_WORDS[cmd.reason]
        if head.startswith("Not changed"):
            control = getattr(cmd, "control", None)
            now_is = reported(appliance, control) if control else None
            detail = state_line(appliance, control, now_is, device) or detail
    return ap.ResultText(words.icon, _named(head, device), words.tone, _named(detail, device))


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


def to_dict(cmd, appliance=None, device="water heater", now=None, guest=False):
    """A command (or the ``_Reused`` stand-in) for the JSON the admin page and apps read. ``guest``: the
    reader is a guest, so a ``writes_disabled`` line never names the hub (§11)."""
    state, reason = cmd.state, (cmd.reason or None)
    observed = ""
    if state == "observed" and appliance is not None and cmd.value_observed is not None:
        observed = f"{value_words(appliance, cmd.control, cmd.value_observed)} · {_local(cmd.observed_at)}"
    elif state == "failed" and reason == "not_applied" and appliance is not None:
        # What it is instead (A7, UX): the value read back, else what it reads now.
        seen = cmd.value_observed if cmd.value_observed is not None else reported(appliance, cmd.control)
        observed = state_line(appliance, cmd.control, seen, device, still=True)
    waiting = f"Waiting for the {device}" if state == "dispatched" and not _final_dispatched(cmd) else ""
    detail_time = ""
    mark = ""
    if checking(cmd, now):
        words = ap.ResultText("spinner", "Checking", "pending", f"Waiting to hear from the {device}")
    elif state == CONFIRMED:
        # §13.6: the hub's own words (the 0.66 SDK has no ``confirmed``): green check, "Confirmed by <App>",
        # the time on the wall only (controls.js/CSS drop ``detail_time`` on phones).
        # "Done" with an outlined check: the app says it did it; the hub didn't see it (an observed result
        # keeps its own words and the solid check).
        words = ap.ResultText("check", "Done", "good", f"Confirmed by {confirmer(cmd, appliance)}")
        detail_time = clock(cmd.settled_at)
        mark = "outline"
    else:
        words = ap.result_text(state, reason, waiting=waiting, observed=observed, device=device)
        if appliance is not None:
            words = _hub_words(cmd, words, appliance, device)
        else:
            words = ap.ResultText(words.icon, _named(words.words, device), words.tone,
                                  _named(_hub_detail(words, reason, device), device))
        if state == "refused" and reason == "writes_disabled" and (guest or paused_line(cmd)):
            # §11 UX: red "Not sent" + the guest line. The SDK's head for writes_disabled ("Not allowed: Control
            # is off for this hub") names the hub, so the head is replaced too, not only the second line.
            words = ap.ResultText("x", "Not sent", "bad", PAUSED_GUEST)
    out = {
        "command_id": str(cmd.command_id) if cmd.command_id else None,
        "state": state,
        "reason": reason,
        "final": is_final(cmd),
        "icon": words.icon, "words": words.words, "tone": words.tone, "detail": words.detail,
    }
    if detail_time:
        out["detail_time"] = detail_time
    if mark:
        out["mark"] = mark  # "outline": the outlined check (confirmed by the app), not the solid one
    if getattr(cmd, "request_id", None):
        # S2: the caller's request id, and whether this is the recorded outcome of it (a replay) rather than
        # a fresh decision. The SDK settles a retry after a maybe-sent attempt only on replayed + same id.
        out.update(request_id=cmd.request_id, replayed=getattr(cmd, "replayed", False) is True)
    if getattr(cmd, "control", None):
        out.update(control=cmd.control, value=cmd.value, value_observed=cmd.value_observed,
                   who=cmd.label or "", via=cmd.via,
                   issued_at=cmd.issued_at.isoformat() if cmd.issued_at else None,
                   settled_at=cmd.settled_at.isoformat() if cmd.settled_at else None)
        if appliance is not None:
            out["value_text"] = value_words(appliance, cmd.control, cmd.value)
    return out


def wire(cmd, reasons=1):
    """A command (or the ``_Reused`` stand-in) as the broker's S9 ``CommandResult``: exactly
    ``{command_id, state, reason, at, value_observed}``, plus ``replayed`` and the caller's ``request_id``
    when a request id was given, and ``final: true`` for a terminal ``dispatched`` (§13.2). Every state but
    ``refused`` has a command id (the stand-in is refused). ``reasons``: the level the caller negotiated
    (:func:`wire_reason`; level 2 also knows ``confirmed``, level 1 reads it as a terminal ``dispatched``)."""
    at = cmd.settled_at or getattr(cmd, "dispatched_at", None) or cmd.issued_at
    state = wire_state(cmd, reasons)
    out = {"command_id": str(cmd.command_id) if cmd.command_id else None, "state": state,
           "reason": wire_reason(cmd, reasons), "at": at.timestamp() if at else None,
           "value_observed": cmd.value_observed if cmd.state == "observed" else None}
    if state == "dispatched" and is_final(cmd):
        out["final"] = True
    if out["command_id"] is None and out["state"] != "refused":
        raise AssertionError("a command result without a command id")
    if getattr(cmd, "request_id", None):
        out.update(request_id=cmd.request_id, replayed=getattr(cmd, "replayed", False) is True)
    return out
