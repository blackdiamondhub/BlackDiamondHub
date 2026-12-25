"""The rules: an appliance's freshness, source and signals → incidents → verdict.

Deterministic (design §8.1, §8.2). Runs after every applied reading and on the
worker's 30 s tick, in the server process. One live incident per
(appliance, family); the root cause hides what it explains; closing needs
:data:`CLEAR_AFTER` of clear; deliveries go through :mod:`.outbox`.
"""
import ipaddress
import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from appliance_history import store as history_store
from bdh_sdk import appliances as ap
from django.db import transaction
from django.utils import timezone

from .models import LIVE_STATES, OPEN, RESOLVED, ActiveSignal, Appliance, CurrentValue, Incident, Mapping

log = logging.getLogger(__name__)

HISTORY = "history"  # the hub's own family: its history database is unreachable
CLEAR_AFTER = timedelta(minutes=30)
OFFLINE_PROBLEM_AFTER = timedelta(hours=2)
GROUP_WINDOW = timedelta(minutes=2)
MAX_EVIDENCE = 50
# Without an approved mapping (values pushed by the connector only), how fresh its values must be.
PUSH_FRESHNESS = 600

NOUNS = {"water_heater": "heater", "heat_pump": "heat pump", "lights": "light", "pet_feeder": "feeder",
         "generator": "generator"}

#: Families a connector names whose loudness the hub fixes (M5): the connector says what holds, the hub how
#: much it matters. A feeder's desiccant is routine maintenance, so it never pushes, whatever the signal says;
#: a lapsed vendor sign-in and low food are a check, an empty feeder a problem.
LOGIN_EXPIRED, FOOD_LOW, FOOD_EMPTY, DESICCANT = "login_expired", "food_low", "food_empty", "desiccant"
FAMILY_SEVERITY = {LOGIN_EXPIRED: ap.CHECK, FOOD_LOW: ap.CHECK, FOOD_EMPTY: ap.PROBLEM, DESICCANT: ap.MAINTENANCE}

#: Laundry faults are display-only in the hub (#592 plan §3.3): the SmartHQ connector delivers them itself
#: through its own phone and speaker settings. The family is reserved: on a ``laundry/1`` appliance and only with
#: these codes (the SDK's own; it refuses other codes when a Signal is made, and :func:`laundry_fault_allowed`
#: refuses the rest at ingest, a laundry fault on another type included).
LAUNDRY_FAULT = ap.LAUNDRY_FAULT
LAUNDRY_TYPE = "laundry/1"
LAUNDRY_FAULT_CODES = frozenset(ap.LAUNDRY_FAULT_CODES)


def is_muted_laundry_fault(appliance_type, family):
    """Whether an incident of ``family`` on an appliance of ``appliance_type`` is shown but never pushed by the
    hub (no Delivery, no reminder, no weekly-summary line). Matches durable columns only."""
    return appliance_type == LAUNDRY_TYPE and family == LAUNDRY_FAULT


def laundry_fault_allowed(appliance_type, family, code):
    """Whether a Signal may be stored: a ``laundry_fault`` Signal only on a laundry machine with a known code."""
    return family != LAUNDRY_FAULT or (appliance_type == LAUNDRY_TYPE and code in LAUNDRY_FAULT_CODES)


def summary_line(appliance, now=None):
    """``(verdict, headline)`` for the weekly summary of an appliance with a live muted laundry fault: the same
    chain as the verdict, with the muted family removed from the conditions first, so the headline comes only
    from what is reportable."""
    now = now or timezone.now()
    conds, unknown, unknown_headline = conditions(appliance, now)
    conds = {f: c for f, c in conds.items() if not is_muted_laundry_fault(appliance.type, f)}
    return verdict(appliance, conds, hidden_families(conds), unknown, unknown_headline)


# Rules run from the worker, the tick and broker requests: one at a time.
_lock = threading.RLock()


def noun(appliance):
    return NOUNS.get(appliance.type.split("/")[0], "appliance")


def _local_tz():
    from bdh_sdk.location import tzinfo

    try:
        return tzinfo()
    except Exception:  # noqa: BLE001 - no location set: UTC
        return dt_timezone.utc


def local_hhmm(dt):
    return timezone.localtime(dt, _local_tz()).strftime("%H:%M")


def local_when(dt, now=None):
    """``dt`` in the hub's time zone: "14:05" today, "yesterday 14:05", else "Tue Dec 1, 14:05"."""
    tz = _local_tz()
    local = timezone.localtime(dt, tz)
    today = timezone.localtime(now or timezone.now(), tz).date()
    hhmm = local.strftime("%H:%M")
    days = (today - local.date()).days
    if days == 0:
        return hhmm
    if days == 1:
        return f"yesterday {hhmm}"
    return f"{local.strftime('%a %b')} {local.day}, {hhmm}"


def role_label(role):
    return role.replace("_", " ")


@dataclass
class Condition:
    family: str
    severity: str
    headline: str
    text: str = ""
    howto: dict | None = None
    codes: list = field(default_factory=list)
    explains: tuple = ()
    source_key: str = ""


def source_key(mapping):
    """What this appliance depends on, as space-separated keys: its ESPHome network and HA instance."""
    keys = []
    host = (mapping.esphome_host or "").strip().lower()
    if host:
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            keys.append(f"host:{host}")
        else:
            keys.append(f"net:{ipaddress.ip_network(f'{ip}/24', strict=False)}" if ip.version == 4
                        else f"host:{ip}")
    if mapping.ha_instance:
        keys.append(f"ha:{mapping.ha_instance}")
    return " ".join(keys)


def _spec(mapping):
    try:
        return ap.MappingSpec.from_dict(mapping.spec)
    except (TypeError, ValueError):
        return None


def stale_roles(mapping, now_ts, since=None):
    """Required, bound roles not current within their freshness: ``[(role, last_current_epoch|None)]``.

    A role was last current when it last changed, or, while a live stream had it, when that stream
    was last alive (an unchanged state is current while the stream is up). Nothing is stale sooner
    than its freshness after the approval or after ``since`` (when the connector reading it now
    started: a reconnect gets the same grace as a fresh approval).
    """
    spec = _spec(mapping)
    if spec is None:
        return []
    approved = mapping.approved_at.timestamp() if mapping.approved_at else 0.0
    if since is not None:
        approved = max(approved, since.timestamp())
    out = []
    for role, r in spec.roles.items():
        if not r.required or role not in (mapping.roles or {}):
            continue
        seen = (mapping.role_seen or {}).get(role) or {}
        last = seen.get("at") or 0.0
        if seen.get("ok") and mapping.alive_at:
            last = max(last, mapping.alive_at)
        if now_ts - max(last, approved) > spec.freshness_for(role):
            out.append((role, last or None))
    return out


def freshness(appliance):
    """How long the live state counts ``appliance``'s values as current, in seconds (what :func:`conditions`
    judges staleness by): with an approved mapping, the shortest freshness of its required, bound roles (any
    one of them going stale makes the appliance stale), else the spec's default; without one, the connector's
    pushed values' :data:`PUSH_FRESHNESS`. Charts hold a value for the same time (M8 plan §2.2)."""
    mapping = Mapping.objects.filter(appliance=appliance).first()
    if mapping is not None and mapping.approved:
        spec = _spec(mapping)
        if spec is not None:
            bound = [spec.freshness_for(role) for role, r in spec.roles.items()
                     if r.required and role in (mapping.roles or {})]
            return float(min(bound) if bound else spec.default_freshness)
    return float(PUSH_FRESHNESS)


def _since(at_ts, fallback):
    if at_ts:
        return datetime.fromtimestamp(at_ts, tz=dt_timezone.utc)
    return fallback


def maintenance_headline(appliance, text):
    text = " ".join((text or "").split()).rstrip(".")
    if not text:
        text = "Routine maintenance is due"
    if not text.lower().startswith("routine maintenance"):
        text = f"Routine maintenance: {text[0].lower()}{text[1:]}"
    text += "."
    if "working normally" not in text.lower():
        text += f" The {noun(appliance)} is working normally."
    return text


def _signal_condition(appliance, family, signals):
    top = max(signals, key=lambda s: ap.severity_rank(s.severity))
    explains = tuple(sorted({f for s in signals for f in (s.explains or ())}))
    severity = FAMILY_SEVERITY.get(family, top.severity)
    if severity == ap.MAINTENANCE:
        headline = maintenance_headline(appliance, top.text)
    else:
        headline = top.text or f"{appliance.name} reports {top.code}."
    return Condition(family, severity, headline[:400], text=top.text, howto=top.howto,
                     codes=sorted(s.code for s in signals), explains=explains)


#: The sensors that count as a reading of the appliance's own state: measurements (temperatures, power,
#: flow, speeds) and what its parts are doing (compressor, element). A key counts only when it is added here
#: on purpose. Everything else a type has is listed in NOT_READINGS, with why it doesn't count; a test checks
#: the two lists cover each type's sensors exactly, so a new sensor can't count, or fail to, silently.
READINGS = {
    "water_heater/1": frozenset({
        "hot_water_pct", "upper_tank_temp", "lower_tank_temp", "ambient_temp", "evaporator_temp",
        "suction_temp", "discharge_temp", "power_w", "compressor_on", "element_on"}),
    "heat_pump/1": frozenset({
        "compressor_on", "compressor_hz", "supply_temp", "return_temp", "delta_t", "inlet_temp",
        "outlet_temp", "tank_temp", "outdoor_temp", "power_w", "heat_out_w", "cop", "flow_lpm", "fan_rpm",
        "eev_steps"}),
    # What the light or feeder itself reports: on/off and level; feeding now, the food sensor, the last feed.
    "lights/1": frozenset({"on", "brightness_pct"}),
    "pet_feeder/1": frozenset({"feeding", "food_low", "last_fed_at", "last_fed_portions"}),
    # What the generator itself reported at its last check-in: battery, engine hours, whether the engine
    # runs, and when the vendor last heard from it. A null value (unknown) is never a reading.
    "generator/1": frozenset({"battery_v", "run_hours", "running", "last_seen_at"}),
    # What the machine itself reports about the cycle: its name, phase, times and the door.
    "laundry/1": frozenset({"cycle", "phase", "remaining_s", "delay_remaining_s", "door_open", "door_locked",
                             "cycle_started_at", "last_finished_at"}),
}
#: Sensors a decoder emits even with no reading in hand: settings (what someone chose), link flags (the
#: decoder computes them, e.g. online=False with only settings), defaults (operation "unknown", defrost False)
#: and code lists (an empty list when no fault input arrived). For lights/1 and pet_feeder/1 that is only
#: ``online``: a connector reports online=False when the vendor can't be read, with nothing read from the device.
NOT_READINGS = {
    # mode_setting (the mode someone picked, which a decoder reports whatever the tank is doing) and
    # vacation_on (whether someone set vacation) are settings, like mode and setpoint: a change to either
    # is a choice, never the tank reporting in.
    "water_heater/1": frozenset({"online", "mode", "setpoint", "alarm_codes", "mode_setting", "vacation_on"}),
    "heat_pump/1": frozenset({"online", "working_mode", "operation", "setpoint", "cop_source", "defrost_on",
                              "fault_codes"}),
    "lights/1": frozenset({"online"}),
    "pet_feeder/1": frozenset({"online"}),
    # online and state are the connector's link flag and status word (offline or unknown with nothing
    # read); utility_lost is vendor evidence or null; the exercise fields, maintenance_due and fault_codes
    # are the connector's verdicts, its schedule and code lists (an empty list with no fault input).
    "generator/1": frozenset({"online", "state", "utility_lost", "exercise_due_at", "exercise_started_at",
                              "next_exercise_at", "exercise_result", "exercise_minutes", "maintenance_due",
                              "fault_codes"}),
    # online and state are the connector's link flag and status word (state is "unknown" with nothing
    # read), kind is the model's fixed type, fault_codes a code list (empty with no fault input).
    "laundry/1": frozenset({"online", "state", "kind", "fault_codes"}),
}
#: The headline while the hub has no reading to judge by (never heard from it, or every reading is gone).
NO_READINGS = "No readings yet."


def has_reading(appliance):
    """Whether a reading of the appliance's own state is stored (a READINGS sensor with a value). Stored
    values survive a hub restart, so a restart never makes this False. A type with no READINGS entry has
    nothing that counts, so it is never judged."""
    return CurrentValue.objects.filter(appliance=appliance, sensor__in=READINGS.get(appliance.type, ()),
                                       value__isnull=False).exists()


def conditions(appliance, now):
    """What holds right now: ``({family: Condition}, verdict_is_unknown, unknown_headline)``."""
    from .models import Binding

    conds, unknown, unknown_headline = {}, False, ""
    mapping = Mapping.objects.filter(appliance=appliance).first()
    # A reconnect (an earlier connector ended) gets the grace of a fresh approval from when the new
    # connector started; an appliance's first connector doesn't (its approval is the start).
    bound_since = (Binding.objects.filter(appliance=appliance, until__isnull=True)
                   .values_list("since", flat=True).first())
    if bound_since is not None and not Binding.objects.filter(appliance=appliance, until__isnull=False).exists():
        bound_since = None
    if mapping is not None and mapping.approved:
        key = source_key(mapping)
        if mapping.source_down_since:
            down = mapping.source_down_since
            severity = ap.PROBLEM if now - down >= OFFLINE_PROBLEM_AFTER else ap.CHECK
            conds[ap.OFFLINE] = Condition(
                ap.OFFLINE, severity,
                f"Offline since {local_when(down, now)}: its board and Home Assistant are both unreachable.",
                source_key=key)
        else:
            stale = stale_roles(mapping, now.timestamp(), bound_since)
            if stale:
                last = [at for _role, at in stale if at]
                since = _since(min(last) if last else None, max(filter(None, [mapping.approved_at, bound_since])))
                conds[ap.STALE] = Condition(
                    ap.STALE, ap.CHECK, f"No fresh readings since {local_when(since, now)}.",
                    text="Not heard from: " + ", ".join(role_label(role) for role, _at in stale) + ".",
                    source_key=key)
    else:
        values = list(CurrentValue.objects.filter(appliance=appliance))
        if not values:
            unknown = True
            from hub import navpath

            where = navpath.settings("Connectors")
            unknown_headline = (f"Not set up yet: map it in {where}." if mapping is None
                                else f"Not set up yet: approve its mapping in {where}.")
        else:
            newest = max(v.observed_at for v in values)
            if bound_since is not None and bound_since > newest:
                newest_for_grace = bound_since
            else:
                newest_for_grace = newest
            if (now - newest_for_grace).total_seconds() > PUSH_FRESHNESS:
                conds[ap.STALE] = Condition(ap.STALE, ap.CHECK,
                                            f"No fresh readings since {local_when(newest, now)}.")
    by_family = {}
    for s in ActiveSignal.objects.filter(appliance=appliance):
        by_family.setdefault(s.family, []).append(s)
    for family, signals in by_family.items():
        if family in conds:
            continue  # the hub's own offline/stale wins over a connector's signal of the same family
        conds[family] = _signal_condition(appliance, family, signals)
    from .control import observe as control_observe

    failed = control_observe.failed_condition(appliance)
    if failed is not None:
        conds[ap.CONTROL_FAILED] = failed
    # Good, Check and Problem need a reading to judge by. Without one it's unknown and says why; offline
    # and stale (above) still come first, and this opens no incident, so it never sends a push.
    if not unknown and not has_reading(appliance):
        unknown, unknown_headline = True, NO_READINGS
    return conds, unknown, unknown_headline


def hidden_families(conds):
    """``{family: the family that explains it}``. ``offline`` hides everything else."""
    hidden = {}
    if ap.OFFLINE in conds:
        return {f: ap.OFFLINE for f in conds if f != ap.OFFLINE}
    for c in sorted(conds.values(), key=lambda c: -ap.severity_rank(c.severity)):
        if c.family in hidden:
            continue
        for f in c.explains:
            if f in conds and f != c.family and f not in hidden:
                hidden[f] = c.family
    return hidden


def verdict(appliance, conds, hidden, unknown, unknown_headline):
    if ap.OFFLINE in conds:
        c = conds[ap.OFFLINE]
        return (ap.PROBLEM if ap.severity_rank(c.severity) >= ap.severity_rank(ap.PROBLEM) else ap.UNKNOWN,
                c.headline)
    if ap.STALE in conds:
        return ap.UNKNOWN, conds[ap.STALE].headline
    if unknown:
        return ap.UNKNOWN, unknown_headline
    visible = [c for f, c in conds.items() if f not in hidden]
    ranked = [c for c in visible if c.severity != ap.MAINTENANCE]
    if ranked:
        top = max(ranked, key=lambda c: ap.severity_rank(c.severity))
        return ap.verdict_for(top.severity), top.headline
    maintenance = [c for c in visible if c.severity == ap.MAINTENANCE]
    if maintenance:
        return ap.GOOD, maintenance[0].headline
    return ap.GOOD, "Working normally."


def _evidence(incident, now, what, text="", **extra):
    entry = {"at": now.isoformat(), "what": what, "text": text[:300], **extra}
    incident.evidence = (list(incident.evidence or []) + [entry])[-MAX_EVIDENCE:]


def evaluate(appliance, now=None):
    """Re-run the rules for one appliance; returns its verdict."""
    from . import outbox

    now = now or timezone.now()
    with _lock, transaction.atomic():
        appliance = Appliance.objects.select_for_update().get(pk=appliance.pk)
        if not Appliance.objects.filter(pk=appliance.pk).bound().exists():
            return _no_connector(appliance, now)
        if appliance.approved_at is None:
            # Added by an older hub image (a rollback) and not connected by an admin yet: its saved
            # readings still show, but nothing is evaluated and no incident opens until Connect.
            return appliance.verdict
        conds, unknown, unknown_headline = conditions(appliance, now)
        hidden = hidden_families(conds)
        live = {i.family: i for i in Incident.objects.filter(appliance=appliance, state__in=LIVE_STATES)}
        opened = []
        for family, c in conds.items():
            is_hidden = family in hidden
            inc = live.get(family)
            if inc is None:
                inc = Incident.objects.create(
                    appliance=appliance, family=family, severity=c.severity, headline=c.headline, text=c.text,
                    howto=c.howto, hidden=is_hidden, hidden_by=hidden.get(family, ""), opened_at=now,
                    source_key=c.source_key,
                    evidence=[{"at": now.isoformat(), "what": "opened", "text": c.headline[:300],
                               "severity": c.severity, "codes": c.codes}])
                live[family] = inc
                opened.append(inc)
                continue
            was_hidden, old_rank, new_rank = inc.hidden, ap.severity_rank(inc.severity), ap.severity_rank(c.severity)
            if inc.clear_since is not None:
                inc.clear_since = None
                _evidence(inc, now, "back", c.headline)
            inc.headline, inc.text, inc.howto, inc.source_key = c.headline, c.text, c.howto, c.source_key
            inc.hidden, inc.hidden_by = is_hidden, hidden.get(family, "")
            if is_hidden and not was_hidden:
                _evidence(inc, now, "explained", f"Explained by {inc.hidden_by}", by=inc.hidden_by)
            worse = new_rank > old_rank
            if worse:
                inc.severity = c.severity
                _evidence(inc, now, "worse", c.headline, severity=c.severity)
                if inc.state != OPEN:
                    inc.state, inc.acknowledged_at = OPEN, None
            elif new_rank < old_rank:
                inc.severity = c.severity
                _evidence(inc, now, "better", c.headline, severity=c.severity)
            inc.save()
            if worse and not is_hidden:
                outbox.on_worse(inc, now)
            elif was_hidden and not is_hidden and not inc.deliveries.exists():
                outbox.on_open(inc, now)
        for inc in opened:
            if inc.family == ap.OFFLINE:
                group(inc, now)
            if not inc.hidden:
                outbox.on_open(inc, now)
        # Root causes keep the symptoms they hide in their timeline.
        for family, by in hidden.items():
            root = live.get(by)
            if root is not None and not any(e.get("what") == "absorbed" and e.get("family") == family
                                            for e in root.evidence or []):
                _evidence(root, now, "absorbed", conds[family].headline, family=family)
                root.save(update_fields=["evidence"])
        for family, inc in live.items():
            if family in conds:
                continue
            if inc.clear_since is None:
                inc.clear_since = now
                _evidence(inc, now, "clear")
                inc.save()
            elif now - inc.clear_since >= CLEAR_AFTER:
                inc.state, inc.resolved_at = RESOLVED, now
                _evidence(inc, now, "resolved")
                inc.save()
                outbox.cancel_pending(inc)
        appliance.verdict, appliance.headline = verdict(appliance, conds, hidden, unknown, unknown_headline)
        appliance.headline = appliance.headline[:400]
        appliance.verdict_at = now
        appliance.save(update_fields=["verdict", "headline", "verdict_at"])
        _settle_parents(now)
    return appliance.verdict


def _no_connector(appliance, now):
    """An appliance no connector reads: unknown, "No connector.", no incidents and no pushes (any left
    live are resolved; ending the binding normally did that already). Caller holds the row lock."""
    from . import outbox
    from .bindings import NO_CONNECTOR, UNBOUND_EVIDENCE

    stray = list(Incident.objects.select_for_update().filter(appliance=appliance, state__in=LIVE_STATES))
    for inc in stray:
        inc.state, inc.resolved_at = RESOLVED, now
        _evidence(inc, now, UNBOUND_EVIDENCE, "No connector")
        inc.save(update_fields=["state", "resolved_at", "evidence"])
        outbox.cancel_pending(inc)
    if stray:
        _settle_parents(now)
    appliance.verdict, appliance.headline, appliance.verdict_at = ap.UNKNOWN, NO_CONNECTOR, now
    appliance.save(update_fields=["verdict", "headline", "verdict_at"])
    return appliance.verdict


def group(incident, now):
    """Link offline incidents that opened together and share a source under one parent."""
    from . import outbox
    from .bindings import active_for

    keys = set(incident.source_key.split())
    if not keys:
        return None
    others = Incident.objects.filter(
        active_for("appliance_id"),
        family=ap.OFFLINE, state__in=LIVE_STATES, appliance__isnull=False,
        opened_at__gte=incident.opened_at - GROUP_WINDOW).exclude(pk=incident.pk).select_related("appliance")
    shared = [o for o in others if keys & set(o.source_key.split())]
    if not shared:
        return None
    common = set.intersection(keys, *(set(o.source_key.split()) for o in shared))
    parent = next((o.parent for o in shared if o.parent_id and o.parent.live), None)
    if parent is None:
        parent = Incident.objects.create(appliance=None, family=ap.OFFLINE, severity=ap.CHECK, headline="",
                                         opened_at=now, source_key=" ".join(sorted(common or keys)))
        fresh = True
    else:
        fresh = False
    for child in shared + [incident]:
        if child.parent_id != parent.pk:
            child.parent = parent
            child.save(update_fields=["parent"])
            outbox.cancel_pending(child)
    children = list(parent.children.filter(state__in=LIVE_STATES).select_related("appliance"))
    parent.headline = parent_headline(children, parent.source_key)[:400]
    _evidence(parent, now, "child", incident.appliance.name if incident.appliance else "")
    parent.save()
    if fresh:
        outbox.on_open(parent, now)
    return parent


def _describe(source_key):
    parts = []
    for key in source_key.split():
        kind, _, value = key.partition(":")
        parts.append({"net": f"the network {value}", "host": f"the board at {value}",
                      "ha": f"Home Assistant ({value})"}.get(kind, value))
    return " and ".join(parts) or "an unknown cause"


def parent_headline(children, source_key):
    names = sorted({c.appliance.name for c in children if c.appliance})
    if len(names) == 1:  # the others recovered or lost their connector
        return f"{names[0]} stopped reporting. It uses {_describe(source_key)}."
    return (f"{len(names)} appliances stopped reporting together ({', '.join(names)}). "
            f"They share {_describe(source_key)}.")


def _settle_parents(now):
    from . import outbox

    for parent in Incident.objects.filter(appliance__isnull=True, family=ap.OFFLINE, state__in=LIVE_STATES):
        children = list(parent.children.filter(state__in=LIVE_STATES).select_related("appliance"))
        if not children:
            parent.state, parent.resolved_at = RESOLVED, now
            _evidence(parent, now, "resolved")
            parent.save()
            outbox.cancel_pending(parent)
            continue
        headline = parent_headline(children, parent.source_key)[:400]
        if headline != parent.headline:
            parent.headline = headline  # a child left (no connector, resolved): the next push says so
            parent.save(update_fields=["headline"])
        top = max(children, key=lambda c: ap.severity_rank(c.severity)).severity
        if ap.severity_rank(top) > ap.severity_rank(parent.severity):
            parent.severity = top
            if parent.state != OPEN:
                parent.state, parent.acknowledged_at = OPEN, None
            _evidence(parent, now, "worse", severity=top)
            parent.save()
            outbox.on_worse(parent, now)


def history_headline(down):
    return (f"Not recording appliance history since {local_when(down)}: its database is unreachable. "
            f"Live status is unaffected.")


def settle_history(now=None):
    """One hub-level check incident while the history database is unreachable (design §7.1)."""
    from . import outbox

    now = now or timezone.now()
    down = history_store.down_since(now.timestamp())
    with _lock, transaction.atomic():
        inc = Incident.objects.filter(appliance__isnull=True, family=HISTORY, state__in=LIVE_STATES).first()
        if down is not None:
            headline = history_headline(down)
            if inc is None:
                inc = Incident.objects.create(appliance=None, family=HISTORY, severity=ap.CHECK, headline=headline,
                                              opened_at=now, evidence=[{"at": now.isoformat(), "what": "opened",
                                                                        "text": headline, "severity": ap.CHECK}])
                outbox.on_open(inc, now)
            elif inc.clear_since is not None:
                inc.clear_since, inc.headline = None, headline
                _evidence(inc, now, "back", headline)
                inc.save()
            return inc
        if inc is None:
            return None
        if inc.clear_since is None:
            inc.clear_since = now
            _evidence(inc, now, "clear")
            inc.save()
        elif now - inc.clear_since >= CLEAR_AFTER:
            inc.state, inc.resolved_at = RESOLVED, now
            _evidence(inc, now, "resolved")
            inc.save()
            outbox.cancel_pending(inc)
        return inc


def tick(now=None):
    """Re-run every appliance's rules; never raises."""
    for appliance in Appliance.objects.all():
        try:
            evaluate(appliance, now)
        except Exception:  # noqa: BLE001 - one bad appliance mustn't stop the others
            log.exception("appliances: rules failed for %s", appliance.key)
    try:
        settle_history(now)
    except Exception:  # noqa: BLE001
        log.exception("appliances: history incident failed")

