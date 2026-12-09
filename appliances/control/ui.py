"""The Controls section of an appliance card and its Changes list (plan §7).

:func:`section` builds one dict that the page embeds and ``controls.json`` returns, so a reload or a
second screen draws the same thing (UX 3). Every word on it comes from here or from
``bdh_sdk.appliances.result_text`` (through :mod:`.results`); the page's script adds none of its own
beyond the button labels it builds from these values.
"""
import logging
import math
from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from bdh_sdk import units
from bdh_sdk.appliance_contracts import parse_rate

from ..models import Command, Mapping
from . import gate, policy, rate, results
from .common import ACCEPTED, ADMIN, EXECUTE, GUEST, HUB, REFUSED, contract_of, transport_for
from .transport import GRID_EPS, NotSent, climate_grid

log = logging.getLogger(__name__)

#: A settled command still shows on its control this long (§7.1).
RECENT = timedelta(minutes=10)
POLL_OPEN_MS, POLL_IDLE_MS = 2000, 15000
#: Above this the temperature shows the amber scald fact (§7.3).
SCALD_C = 49
PAGE = 20

#: The mode order and the one line under the selected mode (§7.2, UX 8).
MODE_ORDER = ("eco", "heat_pump", "high_demand", "electric", "off")
MODE_LINES = {
    "eco": "Heat pump first, elements when needed. The usual setting.",
    "heat_pump": "Heat pump only. Cheapest, slowest to reheat.",
    "high_demand": "Heat pump and elements. Fastest reheat, uses more power.",
    "electric": "Elements only. Uses the most power.",
    "off": "No heating. The tank cools down.",
}
#: Staging these warns during a stay (UX 9): no heating.
NO_HOT_WATER = {("mode", "off"), ("vacation", True)}

# Section states, in the order they win (§7.2 table).
OK, GATE_CLOSED, NOT_ALLOWED, RENEW, STOPPED, NO_READING, NO_LINK, NOT_READY = (
    "ok", "gate_closed", "not_allowed", "renew", "stopped", "no_reading", "no_link", "not_ready")
# M5 H2 review r1-5: a connector appliance (execute) is sent from its app's page, never from this card, and
# never through the hub's ESPHome gate or link. Its card shows its controls read-only and one of these.
IN_APP, PAUSED = "in_app", "paused"
PAUSED_ADMIN = "Control is paused for maintenance."


clock = results.clock


def when(dt, now=None):
    """"2:05 PM" today, else "Yesterday, 2:05 PM" / "Mon, Nov 30, 9:00 AM" (hub time)."""
    from ..rules import _local_tz

    tz = _local_tz()
    local = timezone.localtime(dt, tz)
    days = (timezone.localtime(now or timezone.now(), tz).date() - local.date()).days
    if days == 0:
        return clock(dt)
    if days == 1:
        return f"Yesterday, {clock(dt)}"
    return f"{local:%a}, {local:%b} {local.day}, {clock(dt)}"


def noun(appliance):
    """The short word for the device in sentences: "heater" for a water heater."""
    contract = contract_of(appliance)
    title = (contract.title if contract is not None else "") or "appliance"
    return title.split()[-1].lower()


def device(appliance):
    """"water heater"."""
    contract = contract_of(appliance)
    return ((contract.title if contract is not None else "") or "appliance").lower()


def value_text(appliance, control, value):
    """The value alone, as the Changes list and the banner say it: "High demand", "55°C", "On"."""
    contract = contract_of(appliance)
    ctl = contract.controls.get(control) if contract is not None else None
    if ctl is not None and ctl.type == "bool":
        return results.ON_OFF.get(bool(value), "Off")
    return results.value_words(appliance, control, value)


def _window_words(seconds):
    if seconds == 3600:
        return "hour"
    if seconds == 86400:
        return "day"
    if seconds % 3600 == 0:
        return f"{seconds // 3600} hours"
    return f"{max(1, seconds // 60)} minutes"


def _budget_text(ctl, name, nxt):
    """UX 13: what used the budget and when the next normal change is."""
    count, seconds = parse_rate((ctl.rate or {})[ADMIN]) if ADMIN in (ctl.rate or {}) else (0, 0)
    label = (ctl.label or name).lower()
    if count and ctl.type == "bool":
        did = f"You've turned {label} on or off {count} times in the last {_window_words(seconds)}."
    elif count:
        did = f"You've changed the {label} {count} times in the last {_window_words(seconds)}."
    else:
        did = f"You changed the {label} a moment ago."
    return f"{did} The next normal change is at {clock(nxt)}."


def force_text(appliance, contract):
    """UX 14: the Send anyway confirm."""
    wear = f"Frequent changes wear the {noun(appliance)}'s memory."
    cap = (getattr(contract, "rate", None) or {}).get("appliance_cap")
    if not cap:
        return wear
    count, seconds = parse_rate(cap)
    per = "an hour" if seconds == 3600 else f"every {_window_words(seconds)}"
    return f"{wear} The hub allows up to {count} {per}, even this way."


def stay_text(now=None):
    """UX 9: "Guests are staying until Sunday. They'll have no hot water." ("" with no stay)."""
    try:
        from hub.status import current_stay

        stay = current_stay()
    except Exception:  # noqa: BLE001 - a broken stay hook never blocks control
        log.exception("appliances: the stay for the control warning failed")
        return ""
    if not stay:
        return ""
    checkout = stay.get("checkout") if isinstance(stay, dict) else None
    if checkout is None:
        return "Guests are staying. They'll have no hot water."
    from ..rules import _local_tz

    tz = _local_tz()
    day = timezone.localtime(checkout, tz).date()
    days = (day - timezone.localtime(now or timezone.now(), tz).date()).days
    if days <= 0:
        until = "today"
    elif days == 1:
        until = "tomorrow"
    elif days < 7:
        until = f"{day:%A}"
    else:
        until = f"{day:%B} {day.day}"
    return f"Guests are staying until {until}. They'll have no hot water."


# -- the link -----------------------------------------------------------------------------------------

def climate_role(mapping):
    roles = ((mapping.spec or {}).get("roles") or {}) if mapping is not None else {}
    return next((r for r, d in sorted(roles.items())
                 if isinstance(d, dict) and d.get("command") and d.get("domain") == "climate"), None)


def link(appliance, role):
    """``(status, the climate role's entity info)``: :data:`OK` when the hub's own ESPHome link to
    the appliance is up (the only way M3 sends), else :data:`NO_LINK`. Asks the Runner on its loop
    (it runs in this process); never waits more than a second."""
    from .. import worker

    runner = worker.runner_for(appliance.pk)
    if runner is None:
        return NO_LINK, None
    try:
        session, active, info = runner.call(lambda: runner.command_info(role), timeout=1.0)
    except NotSent:
        return NO_LINK, None
    if session is None or active != "esphome":
        return NO_LINK, None
    return OK, info


def links(pairs, timeout=1.0):
    """``{appliance pk: (status, info)}`` for ``[(appliance, climate role)]``, as :func:`link` would say,
    but every runner is asked at once and the lot shares one deadline (M8 r1 M5: a list never waits a
    second per appliance). Anything that hasn't answered by then is :data:`NO_LINK`. Never call it
    inside a database snapshot."""
    import asyncio
    import concurrent.futures as cf
    import time

    from .. import worker

    out, pending = {}, {}
    for appliance, role in pairs:
        out[appliance.pk] = (NO_LINK, None)
        runner = worker.runner_for(appliance.pk)
        loop = getattr(runner, "loop", None) if runner is not None else None
        if loop is None or loop.is_closed():
            continue

        async def ask(r=runner, role=role):
            return r.command_info(role)

        try:
            pending[asyncio.run_coroutine_threadsafe(ask(), loop)] = appliance.pk
        except Exception:  # noqa: BLE001 - its loop went away: no link
            continue
    deadline = time.monotonic() + timeout
    done, late = cf.wait(list(pending), timeout=max(0.0, deadline - time.monotonic()))
    for f in late:
        f.cancel()
    for f in done:
        try:
            session, active, info = f.result()
        except Exception:  # noqa: BLE001 - busy, or gone
            continue
        if session is not None and active == "esphome":
            out[pending[f]] = (OK, info)
    return out


def grid_for(ctl, info):
    """The board's temperature grid clamped to the contract's range, as ``{lo, hi, step}`` in °C, or
    None for no usable grid. Never lists the points: the page steps through them arithmetically."""
    if info is None:
        return None
    try:
        lo, hi, step = climate_grid(info)
    except NotSent:
        return None
    if ctl.min is not None and lo < ctl.min - GRID_EPS:
        lo = round(math.ceil((ctl.min - GRID_EPS) / step) * step, 6)
    if ctl.max is not None and hi > ctl.max + GRID_EPS:
        hi = round(math.floor((ctl.max + GRID_EPS) / step) * step, 6)
    if lo > hi + GRID_EPS:
        return None
    return {"lo": lo, "hi": hi, "step": step}


# -- the section --------------------------------------------------------------------------------------

def _note(state, appliance, install):
    from hub import navpath

    settings_url = reverse("appliances_connectors") + f"#appliance-{appliance.key}"
    if state == GATE_CLOSED:
        return {"text": "Control is off for this hub."}
    if state == NOT_ALLOWED:
        return {"text": "Control is off.", "link": f"Allow it in {navpath.settings('Connectors')}",
                "url": settings_url}
    if state == RENEW:
        return {"text": "Control is off until you", "link": f"allow it again in {navpath.settings('Connectors')}",
                "url": settings_url}
    if state == STOPPED:
        from broker.names import install_name

        return {"text": f"The {install_name(install)} connector isn't running.", "link": navpath.settings("Apps"),
                "url": reverse("hub_settings_apps")}
    if state == NO_READING:
        return {"text": "Waiting for its first reading."}
    if state == NO_LINK:
        return {"text": f"Can't change it right now: the hub has no direct link to the {noun(appliance)}."}
    if state == NOT_READY:
        return {"text": f"Waiting for the {noun(appliance)} to report its settings."}
    if state == PAUSED:
        # A plain amber line above the dimmed controls, not a box (the PetKit disabled-Feed pattern).
        return {"text": PAUSED_ADMIN, "kind": "paused"}
    if state == IN_APP:
        from broker.names import install_name

        name = install_name(install)
        return {"text": f"Change it from {name}.", "link": navpath.after(f"Open {name}"), "url": f"/apps/{install.app_id}/"}
    return None


def _execute_section(appliance, binding, now):
    """The read-only section of a connector appliance (``execute``): its admitted effective contract's
    controls with their labels, and its state. Never asks the ESPHome gate or link: neither sends it."""
    from . import execute_path, quiesce

    contract = execute_path.effective_contract(appliance)
    if contract is None or not contract.controls:
        return None
    install = binding.install
    approval = policy.approval_state(appliance.pk, binding.pk, None, transport=EXECUTE)
    if quiesce.is_paused():
        state = PAUSED  # first: while paused nothing is sent, whatever else is true
    elif approval == "none":
        state = NOT_ALLOWED
    elif approval == "renew":
        state = RENEW
    elif install is None or not install.enabled:
        state = STOPPED
    else:
        state = IN_APP
    controls = []
    for name, ctl in contract.controls.items():
        c = {"name": name, "label": ctl.label or name, "type": ctl.type, "reported": None,
             "reported_text": "", "source": "", "budget": "", "cap": "", "cap_short": "", "locked": True}
        cmd = _command(appliance, name, now)
        c["command"] = cmd
        controls.append(c)
    return {
        "key": appliance.key, "state": state, "enabled": False, "readonly": True,
        "note": _note(state, appliance, install), "clock": False, "controls": controls, "overrides": [],
        "stay": "", "warn_on": [], "force_text": "", "poll_ms": POLL_IDLE_MS,
        "urls": {"json": reverse("appliances_controls", args=[appliance.key]),
                 "send": reverse("appliances_controls_send", args=[appliance.key]),
                 "keep": reverse("appliances_controls_keep", args=[appliance.key])},
    }


def _command(appliance, name, now):
    cmd = Command.objects.filter(appliance_id=appliance.pk, control=name).order_by("-issued_at").first()
    if cmd is None or (cmd.settled_at is not None and cmd.settled_at < now - RECENT):
        return None
    out = results.to_dict(cmd, appliance, device=device(appliance), now=now)
    out["forced"] = cmd.forced
    return out


def _override(appliance, name):
    o = policy.live_override(appliance.pk, name)
    if o is None:
        return None
    was, now_is = results.value_words(appliance, name, o.value_intended), results.value_words(
        appliance, name, o.value_reported)
    return {"control": name, "value": o.value_intended, "id": o.pk, "reported": o.value_reported,
            "text": f"Changed at the {noun(appliance)} to {now_is} at {clock(o.since)}. "
                    f"It was set to {was} from the hub.",
            "set_back": f"Set back to {was}", "keep": f"Keep {now_is}"}


def section(appliance, now=None, link_fn=None, stay=None):
    """The Controls section for ``appliance``'s card, or None (no controls, or no connector). ``link_fn``
    and ``stay`` (the stay words) let a caller ask those once, outside its snapshot."""
    from .. import bindings

    now = now or timezone.now()
    if appliance.remove_requested_at is not None:
        return None
    transport = transport_for(appliance)
    if transport == EXECUTE:
        binding = bindings.active(appliance)
        return None if binding is None else _execute_section(appliance, binding, now)
    contract = contract_of(appliance)
    if contract is None or not contract.controls:
        return None
    binding = bindings.active(appliance)
    if binding is None:
        return None
    install = binding.install
    mapping = Mapping.objects.filter(appliance_id=appliance.pk).first()
    reported = {v.sensor: v for v in appliance.values.all()}
    u = units.units()

    approval = policy.approval_state(appliance.pk, binding.pk, mapping)
    sensors = [(ctl.observe or {}).get("sensor") for ctl in contract.controls.values()]
    info, grid_ctl = None, None
    if not gate.is_open():
        state = GATE_CLOSED
    elif approval == "none":
        state = NOT_ALLOWED
    elif approval == "renew":
        state = RENEW
    elif install is None or not install.enabled:
        state = STOPPED
    elif not any(s in reported and reported[s].value is not None for s in sensors):
        state = NO_READING
    else:
        state, info = (link_fn or link)(appliance, climate_role(mapping))

    controls, open_cmd = [], False
    for name, ctl in contract.controls.items():
        sensor = (ctl.observe or {}).get("sensor")
        row = reported.get(sensor)
        value = row.value if row is not None else None
        c = {"name": name, "label": ctl.label or name, "type": ctl.type, "reported": value,
             "reported_text": value_text(appliance, name, value) if value is not None else "—",
             "source": row.source if row is not None else ""}
        if ctl.type == "enum":
            order = [v for v in MODE_ORDER if v in ctl.values] + [v for v in ctl.values if v not in MODE_ORDER]
            c["options"] = [{"value": v, "label": results.MODE_WORDS.get(v, v), "line": MODE_LINES.get(v, "")}
                            for v in order]
        elif ctl.type == "num":
            c.update(unit=ctl.unit or "", grid=None)
            if ctl.unit == "°C":
                c.update(imperial=u.imperial, temp_unit=u.temp_unit, scald_c=SCALD_C,
                         scald=f"Scald risk above {u.temp_text(SCALD_C)}")
            if state == OK:
                c["grid"] = grid_for(ctl, info)
                if c["grid"] is None:
                    grid_ctl = name
        cmd = _command(appliance, name, now)
        c["command"] = cmd
        c["locked"] = bool(cmd and cmd["state"] == ACCEPTED)
        open_cmd = open_cmd or bool(cmd and not cmd["final"])
        c["budget"], c["cap"], c["cap_short"] = "", "", ""
        if state == OK:
            ok, nxt = rate.class_quota(appliance.pk, name, ctl, ADMIN, now)
            if not ok:
                c["budget"] = _budget_text(ctl, name, nxt)
            ok, until = rate.caps(appliance.pk, name, ctl, contract, now)
            if not ok:
                c["cap"] = f"Limit reached · try at {clock(until)}"
                c["cap_short"] = f"Limit · {clock(until)}"
        controls.append(c)
    if grid_ctl is not None:
        state = NOT_READY
    overrides = [o for o in (_override(appliance, n) for n in contract.controls) if o is not None]
    return {
        "key": appliance.key, "state": state, "enabled": state == OK, "note": _note(state, appliance, install),
        "clock": state == NO_LINK, "controls": controls, "overrides": overrides if state == OK else [],
        "stay": (stay_text(now) if stay is None else stay) if state == OK else "", "warn_on": [list(x) for x in sorted(NO_HOT_WATER, key=str)],
        "force_text": force_text(appliance, contract), "poll_ms": POLL_OPEN_MS if open_cmd else POLL_IDLE_MS,
        "urls": {"json": reverse("appliances_controls", args=[appliance.key]),
                 "send": reverse("appliances_controls_send", args=[appliance.key]),
                 "keep": reverse("appliances_controls_keep", args=[appliance.key])},
    }


# -- Changes ------------------------------------------------------------------------------------------

def _who(cmd):
    """The Who column (UX): "Stefan", "Guest", "Schedule"; through an app "Stefan via <App>", "Guest via
    <App>" or "Someone via <App>" (an admin with no first name). The app name is the one stored on the
    command at accept, so it survives a rename or an uninstall."""
    via = getattr(cmd, "app_name", "") or ""
    if cmd.principal_class == GUEST:
        who = "Guest"  # never a guest's name (UX 19)
    elif cmd.principal_class == HUB:
        return "Schedule"
    else:
        who = cmd.label or "Someone"
    return f"{who} via {via}" if via and getattr(cmd, "install_id", None) is not None else who


def _external(appliance, limit):
    """External changes, newest first: from history, or the appliance's recent events if history
    doesn't answer."""
    from appliance_history import store

    from .observe import EXTERNAL_CHANGE

    try:
        rows = store.latest_events(appliance.key, [EXTERNAL_CHANGE], limit)
        return [(r["observed_at"], r["data"]) for r in rows]
    except Exception:  # noqa: BLE001 - history down: the recent events still have the latest
        log.exception("appliances: history of changes failed for %s", appliance.key)
    from datetime import datetime, timezone as dt_tz

    out = []
    for e in appliance.recent_events or []:
        if isinstance(e, dict) and e.get("kind") == EXTERNAL_CHANGE and isinstance(e.get("at"), (int, float)):
            out.append((datetime.fromtimestamp(e["at"], tz=dt_tz.utc), e.get("data") or {}))
    return out[:limit]


def changes(appliance, offset=0, limit=PAGE, now=None):
    """``(rows, more)``: the appliance's Changes list (UX 19–20), newest first, ``limit`` rows from
    ``offset``. Commands and changes made at the device, in one list."""
    now = now or timezone.now()
    contract = contract_of(appliance)
    need = offset + limit + 1
    rows = []
    # A refused app command adds no row (UX): it changed nothing and nobody at the hub asked for it.
    for cmd in (Command.objects.filter(appliance_id=appliance.pk)
                .exclude(install_id__isnull=False, state=REFUSED).order_by("-issued_at")[:need]):
        label = (contract.controls[cmd.control].label if contract is not None and cmd.control in contract.controls
                 else cmd.control)
        words = results.to_dict(cmd, appliance, device=device(appliance), now=now)
        rows.append({"at": cmd.issued_at, "what": f"{label} → {value_text(appliance, cmd.control, cmd.value)}",
                     "who": _who(cmd), "words": words["words"], "tone": words["tone"],
                     "final": words["final"], "forced": cmd.forced})
    for at, data in _external(appliance, need):
        for ch in (data or {}).get("changes") or ():
            control = ch.get("control", "")
            label = (contract.controls[control].label if contract is not None and control in contract.controls
                     else control)
            rows.append({"at": at, "what": f"{label} → {value_text(appliance, control, ch.get('to'))}",
                         "who": f"At the {noun(appliance)}", "words": f"Changed at the {noun(appliance)}",
                         "tone": "neutral", "final": True, "forced": False})
    rows.sort(key=lambda r: r["at"], reverse=True)
    page = rows[offset:offset + limit]
    for r in page:
        r["when"] = when(r.pop("at"), now)
    return page, len(rows) > offset + limit
