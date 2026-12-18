"""What an app can control in Home Assistant, in plain words (UX spec rev 2).

Builds the Manage card ("What it can control in Home Assistant"), the
install and update-review lines, the Choose page's list and the findings
rows from an install's ``ha.call`` grants, its picks and scene approvals,
and Home Assistant's own names and rooms. Never shows entity ids, service
names or permission strings as visible text, except under "Details for
support".
"""
import hashlib
import logging
import math
import re
import time
import unicodedata
from datetime import timedelta, timezone as dt_timezone
from fnmatch import fnmatchcase

from django.urls import reverse
from django.utils import timezone

from broker import ha_policy, names as app_names, services

log = logging.getLogger(__name__)

NAMES_TTL = 30.0      # seconds Home Assistant's names are reused across page loads
USED_DAYS = 30        # "Used in the last 30 days" for apps that aren't limited yet
FINDINGS_DAYS = 7     # "Blocked 3 times in the last 7 days"
FINDINGS_SHOWN = 5
PREVIEW = 6           # names shown on a chosen line ("24 chosen: …")
FLAT_BELOW = 12       # Choose lists shorter than this have no search or rooms
USE_CAP = 1000        # counts past this show as "1,000+"

OUTDOOR = ("deck", "lower deck", "exterior", "garage", "patio", "outside", "outdoor", "yard", "garden")

# Reasons in words (UX §5); never the codes.
REASONS = {
    "out_of_scope": "Not on its list",
    "not_reviewed": "Not allowed for any app",
    "template": "Used a template",
    "changed": "A scene that changed since you allowed it",
    "legacy_grant": "Waiting for you to check its list",
    "not_ready": "While it was being updated",
    "conflicting_target": "Asked for a whole room or device",
    "malformed": "Sent something the hub can't check",
    "unknown_field": "Sent something the hub can't check",
    "ambiguous_grant": "Not on its list",
}

# (rank, icon) per kind of thing; rank orders the card's lines (UX §2.1 rule 4).
_RANK = {"climate": 0, "water_heater": 0, "cover": 1, "switch": 2, "light": 2, "input_boolean": 2,
         "number": 3, "scene": 4, "script": 4, "media_player": 5, "notify": 6}
_ICON = {"climate": "fa-temperature-half", "water_heater": "fa-temperature-half", "cover": "fa-up-down",
         "switch": "fa-power-off", "light": "fa-lightbulb", "input_boolean": "fa-toggle-on",
         "number": "fa-sliders", "scene": "fa-clapperboard", "media_player": "fa-tv",
         "notify": "fa-mobile-screen-button"}
_NOUN = {"switch": "switches", "light": "lights", "climate": "thermostats", "water_heater": "water heaters",
         "media_player": "speakers and TVs", "scene": "scenes", "notify": "phones", "number": "settings",
         "input_boolean": "helpers", "cover": "covers"}
_NOUN_ONE = {"switch": "switch", "light": "light", "climate": "thermostat", "water_heater": "water heater",
             "media_player": "speaker or TV", "scene": "scene", "notify": "phone", "number": "setting",
             "input_boolean": "helper", "cover": "cover"}
_COVER_SHADES = {"shade", "blind", "curtain", "awning", "shutter", "window"}
_COVER_OUTSIDE = {"garage", "gate", "door"}


# --- names -----------------------------------------------------------------------

def humanise(value):
    """"garage_main_lights" (or "switch.garage_main_lights") -> "Garage main lights"."""
    tail = str(value or "").split(".", 1)[-1].replace("_", " ").strip()
    return tail[:1].upper() + tail[1:] if tail else ""


def _slug(text):
    text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9]+", "_", text)).strip("_")


def fold(text):
    """Case- and accent-free text for search."""
    return unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()


class Names:
    """Home Assistant's names, rooms and device classes for one instance.

    Each list carries its own flag: ``things_ok`` (states and the registry)
    and ``phones_ok`` (the notify services). A list whose lookup failed is
    empty with its flag False, never an empty list that reads as "none":
    a save checks the flag of the list it validates against
    (:meth:`ok_for`). ``ok`` is every list read."""

    def __init__(self, ok, things=None, phones=None, phones_ok=None):
        self.things_ok = bool(ok)
        self.phones_ok = self.things_ok if phones_ok is None else bool(phones_ok)
        self.things = things or {}
        self.phones = phones or {}

    @property
    def ok(self):
        return self.things_ok and self.phones_ok

    def ok_for(self, pattern):
        """Whether the list ``pattern`` (an entity id or glob) is matched
        against was read."""
        return self.phones_ok if pattern.startswith("notify.") else self.things_ok

    def has(self, eid):
        if eid.startswith("notify."):
            return eid in self.phones
        return eid in self.things

    def get(self, eid):
        if eid.startswith("notify."):
            name = self.phones.get(eid) or humanise(eid.split(".", 1)[1].removeprefix("mobile_app_"))
            return {"id": eid, "name": name, "room": "", "device_id": "", "device_class": "",
                    "domain": "notify", "found": eid in self.phones or not self.phones_ok}
        t = self.things.get(eid)
        if t is None:
            return {"id": eid, "name": humanise(eid), "room": "", "device_id": "", "device_class": "",
                    "domain": eid.split(".", 1)[0], "found": not self.things_ok}
        return t

    def matching(self, pattern):
        if pattern.startswith("notify."):
            return [self.get(e) for e in sorted(self.phones) if fnmatchcase(e, pattern)]
        return [t for e, t in sorted(self.things.items()) if fnmatchcase(e, pattern)]

    def heating_devices(self):
        return {t["device_id"] for t in self.things.values()
                if t["domain"] in ("climate", "water_heater") and t["device_id"]}


_names_cache = {}


def names_for(instance, fresh=False):
    """:class:`Names` for ``instance`` (reused for NAMES_TTL seconds)."""
    hit = _names_cache.get(instance)
    if hit and not fresh and time.monotonic() - hit[0] < NAMES_TTL:
        return hit[1]
    value = _load_names(instance)
    if value.ok:  # only a complete read is reused
        _names_cache[instance] = (time.monotonic(), value)
    return value


def cached_names(instance):
    """The cached :class:`Names` for ``instance`` if still fresh, else None
    (never reads Home Assistant)."""
    hit = _names_cache.get(instance)
    if hit and time.monotonic() - hit[0] < NAMES_TTL:
        return hit[1]
    return None


def forget_names():
    _names_cache.clear()


FRESH_TIMEOUT = 5  # seconds: every fresh read Choose does, before it offers Save (GET) and before it saves (POST)
_fresh_pool = None


def _fresh_load(instance):
    from django.db import connection

    try:
        return _load_names(instance)
    finally:
        connection.close()  # a worker thread's own connection, if the provider opened one


def fresh_names(instance):
    """:class:`Names` read from Home Assistant now, from the same sources as
    every list (states and registry for things, ``get_services`` for phones),
    never the cache. A read that doesn't finish within FRESH_TIMEOUT is
    ``Names(False)``: nothing is read, so nothing can be saved. A complete
    read refreshes the cache."""
    global _fresh_pool
    from concurrent.futures import ThreadPoolExecutor

    if _fresh_pool is None:
        _fresh_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ha-fresh")
    future = _fresh_pool.submit(_fresh_load, instance)
    try:
        value = future.result(timeout=FRESH_TIMEOUT)
    except Exception as exc:  # timed out, or the read itself failed
        future.cancel()
        log.info("Home Assistant %s: no fresh read for Choose: %r", instance, exc)
        return Names(False)
    if value.ok:
        _names_cache[instance] = (time.monotonic(), value)
    return value


def _load_names(instance):
    from bdh_sdk import ha

    try:
        states = ha.get_all_states(instance=instance) or []
        reg = ha.get_registry(instance=instance) or {}
    except Exception as exc:  # HA down, not set up, a bad reply
        log.info("Home Assistant names for %s unavailable: %s", instance, exc)
        return Names(False)
    # The phones list has its own flag: a failed get_services is "not read",
    # never "no phones" (a save of the phone list is refused as a whole then).
    try:
        services_ = (ha.ws_commands({"type": "get_services"}, instance=instance) or [None])[0]
        phones_ok = isinstance(services_, dict)
    except Exception as exc:
        log.info("Home Assistant services for %s unavailable: %s", instance, exc)
        services_, phones_ok = None, False
    if not phones_ok:
        services_ = {}
    areas = {a.get("area_id"): a.get("name") or "" for a in reg.get("areas") or () if isinstance(a, dict)}
    devices = {d.get("id"): d for d in reg.get("devices") or () if isinstance(d, dict)}
    entities = {e.get("entity_id"): e for e in reg.get("entities") or () if isinstance(e, dict)}
    things = {}
    for st in states:
        if not isinstance(st, dict) or not isinstance(st.get("entity_id"), str):
            continue
        eid = st["entity_id"]
        attrs = st.get("attributes") if isinstance(st.get("attributes"), dict) else {}
        ent = entities.get(eid) or {}
        dev = devices.get(ent.get("device_id")) or {}
        area = ent.get("area_id") or dev.get("area_id")
        dev_name = dev.get("name_by_user") or dev.get("name") or ""
        name = attrs.get("friendly_name") or ent.get("name") or ent.get("original_name") or dev_name or humanise(eid)
        things[eid] = {"id": eid, "name": str(name), "room": areas.get(area, "") if area else "",
                       "device_id": ent.get("device_id") or "", "device_class": str(attrs.get("device_class") or ""),
                       "domain": eid.split(".", 1)[0], "found": True}
    phones = {}
    notify = services_.get("notify") if isinstance(services_, dict) else None
    by_slug = {_slug(d.get("name_by_user") or d.get("name")): (d.get("name_by_user") or d.get("name"))
               for d in devices.values() if d.get("name") or d.get("name_by_user")}
    for svc in (notify or {}):
        if isinstance(svc, str) and svc.startswith("mobile_app_"):
            phones[f"notify.{svc}"] = by_slug.get(svc[len("mobile_app_"):]) or humanise(svc[len("mobile_app_"):])
    return Names(True, things, phones, phones_ok=phones_ok)


# --- words -------------------------------------------------------------------------

def noun(domain, things=(), one=False):
    """The kind's noun ("switches"); covers by device class (UX §2.2)."""
    if domain == "cover":
        classes = {t.get("device_class") for t in things}
        if classes and classes <= _COVER_SHADES:
            return "blind or shade" if one else "blinds and shades"
        if classes and classes <= _COVER_OUTSIDE:
            return "garage door or gate" if one else "garage doors and gates"
    table = _NOUN_ONE if one else _NOUN
    return table.get(domain) or ("thing" if one else "things")


def phrase(domain, services_):
    """"Can turn on and off" for a set of services on one kind (UX §2.2)."""
    s = set(services_)
    if domain == "notify":
        return "Can send Home Assistant notifications to"
    if domain == "scene":
        return "Can run the scene"
    if domain == "script":
        return "Can run the script"
    if domain == "media_player":
        return "Can play on and control"
    if domain == "climate":
        temp, mode = "set_temperature" in s, bool(s & {"set_preset_mode", "set_hvac_mode"})
        if temp and mode:
            return "Can set the temperature and change the mode of"
        if temp:
            return "Can set the temperature of"
        if mode:
            return "Can change the mode of"
    if domain == "cover":
        if s <= {"open_cover"}:
            return "Can open"
        if s <= {"close_cover"}:
            return "Can close"
        return "Can open, close and move"
    if domain in ("number", "input_number", "input_select"):
        return "Can change the setting"
    if domain in ("switch", "light", "input_boolean", "fan"):
        on, off = bool(s & {"turn_on", "toggle"}), bool(s & {"turn_off", "toggle"})
        if on and off:
            return "Can turn on, off and dim" if domain == "light" and "turn_on" in s else "Can turn on and off"
        if on:
            return "Can turn on"
        if off:
            return "Can turn off"
    if len(s) == 1:
        return f"Can use \u201c{humanise(next(iter(s)))}\u201d on"
    return "Can control"


_DANGLING = (" of", " to", " on")


def bare(text):
    """The phrase without a trailing preposition: "Can set the temperature"."""
    for end in _DANGLING:
        if text.endswith(end):
            return text[:-len(end)]
    return text


def heading(text):
    """A fixed line's heading, whose names follow on their own line: "Can set
    the temperature:" rather than "Can set the temperature of" (UX S1)."""
    b = bare(text)
    return b + ":" if b != text else text


def last_used(dt, now=None):
    """"Today, 6:15 PM", "Yesterday, 9:42 PM", "Fri 2:00 PM", "Dec 7, 2:00 PM" (rule 16)."""
    from wallscreens.views import _tz, when

    if dt is None:
        return "Not used yet"
    now = now or timezone.now()
    tz = _tz()
    text = when(dt, now=now, tz=tz)
    if text == "just now":
        return text
    if (now.astimezone(tz).date() - dt.astimezone(tz).date()).days == 0:
        return "Today, " + text
    return text


def stamp(dt, now=None):
    """When something was done, as a clock time ("Today, 2:14 PM"), never
    "just now": a record of who did what reads the same a minute later."""
    from wallscreens.views import _clock, _tz

    now = now or timezone.now()
    text = last_used(dt, now)
    return "Today, " + _clock(dt, _tz()) if text == "just now" else text


def dropped_note(record, now=None):
    """What Manage says when the hub turned the app's Home Assistant control
    off itself (``ha_dropped``, services.reconcile_running) and nothing is in
    force since, or None: ``text`` leads with what stopped working (UX),
    ``detail`` (when and which version) goes under Details for support,
    ``unlimited`` whether unlimited access was among what was turned off.
    Plain words: no digests (#584)."""
    from django.utils.dateparse import parse_datetime

    info = record.ha_dropped if isinstance(record.ha_dropped, dict) else None
    if not info or ha_policy.current_grants(record):
        return None
    at = parse_datetime(str(info.get("at") or ""))
    to = str(info.get("to") or record.version or "")
    what = (f"a build of v{to} you hadn't approved" if info.get("build")
            else f"v{to}, which you hadn't approved")
    when = f" ({stamp(at, now)})" if at else ""
    name = app_names.install_name(record)
    legacy = _legacy([s for s in info.get("strings") or () if isinstance(s, str)])
    return {"text": f"The hub turned off Home Assistant control for {name} after the app changed.",
            "detail": f"Turned off{when}: {name} started running {what}.",
            "unlimited": bool(legacy),
            # What the Permissions switch can turn back on: only what was turned
            # off that this version still asks for (services.set_permissions).
            "restorable": bool(set(legacy) & set(_legacy(record.requested_permissions or ())))}


def paused_note(record):
    """What Manage says while the hub has paused the app's Home Assistant
    writes (``ha_paused``: it can't verify the build that runs yet, its access
    stays stored), or None: a neutral note, nothing to do (UX, #584)."""
    info = record.ha_paused if isinstance(record.ha_paused, dict) else None
    if not info or not ha_policy.current_grants(record) or dropped_note(record) is not None:
        return None
    name = app_names.install_name(record)
    return {"text": f"Home Assistant control is paused for {name}. Your choices are saved. "
                    "The hub will check the running version again.",
            # The Apps list says so only once a later check still finds it paused.
            "listed": int(info.get("checks") or 0) >= 1}


def _hub_time(dt):
    """``dt`` in the hub's own zone, the one :func:`tz_note` names."""
    from wallscreens.views import _tz

    return dt.astimezone(_tz())


def tz_note():
    from wallscreens.views import tz_note as note

    return note()


def count_text(n):
    return f"{USE_CAP:,}+" if n > USE_CAP else f"{n:,}"


def is_outdoor(room):
    r = (room or "").lower()
    return any(r == o or r.startswith(o + " ") or r.endswith(" " + o) for o in OUTDOOR)


def _order_key(thing, heating_devices):
    heat = thing["domain"] in ("climate", "water_heater") or thing["id"] in ha_policy.HEAT_RISK \
        or (thing["domain"] == "number" and thing.get("device_id") in heating_devices)
    return (0 if heat else 1 if is_outdoor(thing.get("room")) else 2, fold(thing["name"]))


def label(thing, dupes):
    """One-line name: "Channel 1 Socket (Living room tv socket 1)" for a
    name another thing in the same list shares."""
    if thing["name"] in dupes:
        return f"{thing['name']} ({humanise(thing['id'])})"
    return thing["name"]


def second_line(thing, dupes):
    """The muted second line: room, plus the humanised id for a shared name."""
    if not thing.get("found", True):
        return "Not found in Home Assistant"
    room = thing.get("room") or "No room"
    return f"{room} \u00b7 {humanise(thing['id'])}" if thing["name"] in dupes else room


def _dupes(things):
    seen, dupes = set(), set()
    for t in things:
        (dupes if t["name"] in seen else seen).add(t["name"])
    return dupes


# --- the install's access ----------------------------------------------------------

def _calls(perms):
    return [p for p in perms or () if isinstance(p, str) and p.startswith("ha.call:")]


def _grant(p):
    from bdh_sdk import ha_scope

    g = ha_scope.parse_call_grant(p)
    if g is None or g.kind == "legacy" or ha_scope.call_grant_problem(p) is not None:
        return None
    return g


def _legacy(perms):
    from bdh_sdk import ha_scope

    return [p for p in _calls(perms) if ha_scope.is_legacy_call(p)]


def slug(instance, cap):
    """The Choose page's ``<kind>`` for a list: "switch" for ``pick:switch.*``
    on the hub's own Home Assistant."""
    if cap == "approve:scene":
        body = "scene"
    else:
        glob = cap[5:]
        body = glob[:-2] if glob.endswith(".*") and glob.count("*") == 1 else glob.replace("*", "all")
    return body if instance == ha_policy.default_instance() else f"{instance}~{body}"


def line_id(perms):
    return hashlib.sha1("\n".join(sorted(perms)).encode()).hexdigest()[:12]


def _uses(app_id, since=None):
    from broker.models import HaTargetUse

    qs = HaTargetUse.objects.filter(app_id=app_id).exclude(target=ha_policy.OVERFLOW)
    if since is not None:
        qs = qs.filter(last_seen__gte=since)
    return list(qs)


def used_text(dt, now=None):
    """"Last used Today, 6:15 PM" or "Not used yet"."""
    return "Last used " + last_used(dt, now) if dt is not None else "Not used yet"


def _last_seen(uses, ids):
    """When the app last changed one of ``ids`` (a call that went through:
    allowed, or made under its unlimited access)."""
    times = [u.last_seen for u in uses if u.target in ids and (not u.would_refuse or u.reason == "legacy_grant")]
    return max(times) if times else None


def _instance_label(instance):
    from . import ha as instances

    rows = instances.instances()
    if len(rows) < 2:
        return ""
    row = next((r for r in rows if r["id"] == instance), None)
    return (row or {}).get("name") or instance


def scene_rows(record, inst, scene_ids, *, perm_for=None, on_for=None, names, reach=None):
    """Rows for scenes (UX §2.10): name, members, changed/unknown state."""
    from broker.models import HaSceneApproval

    reach = reach or ha_policy.scene_reach
    approved = {a.scene: a for a in HaSceneApproval.objects.filter(install=record, instance=inst)} \
        if record is not None and record.pk else {}
    rows = []
    for sid in scene_ids:
        t = names.get(sid)
        try:
            members, digest = reach(inst, sid)
            unknown = False
        except Exception:
            members, digest, unknown = [], None, True
        appr = approved.get(sid)
        changed = None
        if appr is not None and not unknown and digest != appr.members_hash:
            old = set(appr.members or ())
            changed = {"new": [names.get(m)["name"] for m in sorted(set(members) - old)],
                       "gone": [names.get(m)["name"] for m in sorted(old - set(members))]}
        elif appr is not None and unknown:
            changed = {"new": [], "gone": []}
        on = on_for(sid) if on_for else True
        rows.append({"id": sid, "key": f"{inst}|{sid}", "name": t["name"],
                     "members": [names.get(m)["name"] for m in members], "unknown": unknown,
                     "changed": changed, "perm": perm_for(sid) if perm_for else "",
                     "on": on, "approved": appr is not None,
                     # What the admin is shown, posted back with the form: Save
                     # approves this exact reach or nothing (scene_seen).
                     "hash": digest or "",
                     # Allowed but never approved (e.g. installed before its reach
                     # was stored): it can't run until Save stores what it changes.
                     "awaiting": appr is None and not unknown and on})
    rows.sort(key=lambda r: fold(r["name"]))
    return rows


def describe_lines(perms, record=None, *, on=None, names_of=names_for, uses=(), picks=None, proposal=None,
                   seeded=None, missing=None, reach=None, app_id=""):
    """The grouped lines for ``perms`` (limited ``ha.call`` strings).

    ``on(p)``: whether ``p`` is ticked. ``picks``/``proposal``/``seeded``/
    ``missing``: per ``(instance, cap)`` (Manage; the install screen passes
    none). Returns ``{"fixed": [...], "chosen": [...], "scenes": [...]}``
    in the card's order."""
    default = ha_policy.default_instance()
    on = on or (lambda p: True)
    picks, proposal, seeded, missing = picks or {}, proposal or {}, seeded or {}, missing or {}
    fixed = {}      # (instance, id) -> {"services": set, "perms": set}
    chosen = {}     # (instance, cap) -> {"services": set, "perms": set, "domain"}
    scenes = {}     # instance -> {"exact": {scene: perm}, "approve": [perms]}
    for p in perms:
        g = _grant(p)
        if g is None:
            continue
        inst = g.instance or default
        if g.domain == "scene" and g.kind == "exact":
            scenes.setdefault(inst, {"exact": {}, "approve": []})["exact"][g.target] = p
        elif g.kind == "approve":
            scenes.setdefault(inst, {"exact": {}, "approve": []})["approve"].append(p)
        elif g.kind == "pick":
            c = chosen.setdefault((inst, g.cap), {"services": set(), "perms": set(),
                                                   "domain": g.target.split(".", 1)[0]})
            c["services"].add(g.service)
            c["perms"].add(p)
        else:
            target = g.target if g.kind == "exact" else f"{g.domain}.{g.service}"
            f = fixed.setdefault((inst, target), {"services": set(), "perms": set()})
            f["services"].add(g.service if g.kind == "exact" else "notify")
            f["perms"].add(p)
    nm = {}

    def names_at(inst):
        if inst not in nm:
            nm[inst] = names_of(inst)
        return nm[inst]

    out_fixed = {}
    for (inst, target), f in fixed.items():
        names = names_at(inst)
        t = names.get(target)
        domain = target.split(".", 1)[0]
        key = (inst, domain if domain != "cover" else f"cover:{noun('cover', [t])}", frozenset(f["services"]))
        line = out_fixed.setdefault(key, {"instance": inst, "domain": domain, "services": set(f["services"]),
                                          "things": [], "perms": set()})
        line["things"].append(t)
        line["perms"] |= f["perms"]
    lines = []
    for (inst, _k, _s), line in out_fixed.items():
        names = names_at(inst)
        heat_devs = names.heating_devices()
        things = sorted(line["things"], key=lambda t: _order_key(t, heat_devs))
        dupes = _dupes(things)
        ids = {t["id"] for t in things}
        # A line groups several strings; it shows what is granted of them:
        # all (on), none (off) or some (mixed). Save keeps a mixed line's
        # exact subset unless the admin changes the toggle (selection).
        granted_here = sorted(p for p in line["perms"] if on(p))
        lines.append({
            "kind": "fixed", "id": line_id(line["perms"]), "instance": inst, "where": _instance_label(inst),
            "granted": granted_here, "mixed": 0 < len(granted_here) < len(line["perms"]),
            "domain": line["domain"], "icon": _ICON.get(line["domain"], "fa-house"),
            "phrase": heading(phrase(line["domain"], line["services"])),
            "things": [{**t, "label": label(t, dupes)} for t in things],
            "missing": [label(t, dupes) for t in things if not t.get("found", True)],
            "perms": sorted(line["perms"]), "on": len(granted_here) == len(line["perms"]),
            "last_used": _last_seen(uses, ids), "used": used_text(_last_seen(uses, ids)),
            **_extras(line["domain"], things, heat_devs),
            "rank": _RANK.get(line["domain"], 3),
        })
    for (inst, cap), c in chosen.items():
        names = names_at(inst)
        heat_devs = names.heating_devices()
        saved = picks.get((inst, cap))
        prop = proposal.get((inst, cap)) or []
        is_seeded = bool(seeded.get((inst, cap)))
        ids = sorted(saved if saved is not None and not is_seeded else prop if is_seeded else saved or ())
        things = sorted((names.get(i) for i in ids), key=lambda t: _order_key(t, heat_devs))
        dupes = _dupes(things)
        domain = c["domain"]
        kind_things = things or names.matching(cap[5:])[:50]
        lines.append({
            "kind": "chosen", "id": line_id(c["perms"]), "instance": inst, "where": _instance_label(inst),
            "domain": domain, "cap": cap, "slug": slug(inst, cap), "icon": _ICON.get(domain, "fa-house"),
            "phrase": phrase(domain, c["services"]), "noun": noun(domain, kind_things),
            "count": len(things), "preview": [label(t, dupes) for t in things[:PREVIEW]],
            "more": max(0, len(things) - PREVIEW), "seeded": is_seeded,
            "missing": [humanise(m) for m in missing.get((inst, cap)) or ()],
            "perms": sorted(c["perms"]), "on": True, "last_used": _last_seen(uses, set(ids)),
            "used": used_text(_last_seen(uses, set(ids))),
            "url": reverse("hub_settings_app_choose", args=[app_id, slug(inst, cap)]) if app_id else "",
            **_extras(domain, things, heat_devs),
            "rank": _RANK.get(domain, 3),
        })
    out_scenes = []
    for inst, s in scenes.items():
        names = names_at(inst)
        ids = list(s["exact"])
        approve_ids = []
        if s["approve"]:
            saved = picks.get((inst, "approve:scene"))
            is_seeded = bool(seeded.get((inst, "approve:scene")))
            approve_ids = sorted(proposal.get((inst, "approve:scene")) or ()) if is_seeded else sorted(saved or ())
        rows = scene_rows(record, inst, sorted(set(ids) | set(approve_ids)), names=names, reach=reach,
                          perm_for=lambda sid: s["exact"].get(sid, ""),
                          on_for=lambda sid: on(s["exact"][sid]) if sid in s["exact"] else True)
        out_scenes.append({"kind": "scenes", "instance": inst, "where": _instance_label(inst),
                           "icon": _ICON["scene"],
                           "phrase": "Can run the scene" if len(rows) == 1 else "Can run these scenes", "rows": rows,
                           # An empty list says why (UX item 6): Home Assistant has none, or none is allowed yet.
                           "none_text": "" if rows else (
                               "None allowed yet." if names.ok_for("scene.*") and names.matching("scene.*")
                               else "No scenes in Home Assistant yet."),
                           "approve_perms": sorted(s["approve"]),
                           "changed": sum(1 for r in rows if r["changed"] is not None),
                           "used": used_text(_last_seen(uses, {r["id"] for r in rows})), "rank": _RANK["scene"]})
    lines.sort(key=lambda ln: (ln["rank"], ln["kind"] != "fixed", ln["phrase"], ln["where"]))
    return {"lines": [ln for ln in lines if ln["rank"] < _RANK["scene"]],
            "scenes": out_scenes,
            "after": [ln for ln in lines if ln["rank"] >= _RANK["scene"]],
            "all": lines}


def _extras(domain, things, heat_devs):
    """The heating, outside and automations lines (UX §2.4)."""
    heat = any(t["domain"] in ("climate", "water_heater") or t["id"] in ha_policy.HEAT_RISK
               or (t["domain"] == "number" and t.get("device_id") in heat_devs) for t in things)
    if domain in ("climate", "water_heater"):
        heat = True
    outside = domain == "cover" and any(t.get("device_class") in _COVER_OUTSIDE for t in things)
    helper = domain == "input_boolean"
    return {"heat": heat, "outside": outside, "helper": helper}


def _thing_count(desc):
    n = sum(len(ln.get("things", ())) if ln["kind"] == "fixed" else ln.get("count", 0)
            for ln in desc["lines"] + desc["after"])
    return n + sum(len(s["rows"]) for s in desc["scenes"])


# --- the Manage card -------------------------------------------------------------

def card(record, *, limiting_update=False, names_of=names_for, reach=None, now=None):
    """The Manage card for ``record``, or None when it asks for no Home
    Assistant control. ``state``: "limited", "waiting", "unlimited" or
    "rollback"."""
    from broker.models import HaPickState, HaSceneApproval, HaTargetPick

    requested = list(record.requested_permissions or ())
    calls = _calls(requested)
    if not calls:
        return None
    now = now or timezone.now()
    name = app_names.install_name(record)
    granted = set(record.granted_permissions or ())
    legacy_req = _legacy(requested)
    scoped_req = [p for p in calls if p not in legacy_req and _grant(p) is not None]
    in_force = ha_policy.current_grants(record)
    legacy_in_force = bool(_legacy(in_force))
    log_mode = ha_policy.mode() != "enforce" and ha_policy.legacy_accept()
    pick_states = {(s.instance, s.cap): s for s in HaPickState.objects.filter(install=record)}
    pick_map = ha_policy.picks(record)
    uses = _uses(record.app_id, since=now - timedelta(days=USED_DAYS))
    found = findings(record, now=now, names_of=names_of)
    dropped = dropped_note(record, now)
    if dropped and dropped["restorable"] and log_mode:
        # What the Permissions form carries: this drop and the build the
        # supervisor says runs now (services.restore_token), re-checked at Save.
        dropped["token"] = services.restore_token(record)
    out = {"name": name, "app_id": record.app_id, "log_mode": log_mode, "mode": ha_policy.mode(),
           # The time zone note only where the card shows a time: a use or a finding.
           "support": ([dropped["detail"]] if dropped else []) + sorted(calls),
           "tz_note": tz_note() if uses or found or dropped else "", "findings": found,
           "status": services.ha_access_status(record) if record.pending_access else None,
           # Unlimited access the hub turned off can be turned back on (the Permissions
           # switch, services.set_permissions) only while the hub accepts it.
           "dropped": dropped and dict(dropped, restore=dropped["restorable"] and log_mode),
           "paused": paused_note(record)}
    if not scoped_req:
        saved_before = bool(pick_map) or HaSceneApproval.objects.filter(install=record).exists() \
            or any(s.confirmed_at for s in pick_states.values())
        rolled = saved_before or bool(pick_states)
        used = used_lines(uses, names_of=names_of)
        if rolled:
            kept = kept_lines(record, pick_map, names_of=names_of)
            out.update(state="rollback", still_can=legacy_in_force and log_mode and not saved_before,
                       kept=kept, update=limiting_update, used=used)
        else:
            out.update(state="unlimited", can=legacy_in_force and log_mode, refused=legacy_in_force and not log_mode,
                       off=not legacy_in_force, update=limiting_update, used=used)
        return out
    declined = services._ha_declined(record)
    waiting = bool(record.ha_held)

    def on(p):
        if p in declined:
            return False
        return p in granted or waiting or record.pk is None

    picks_conf = {k: v for k, v in pick_map.items()}
    proposal, seeded, missing = {}, {}, {}
    for (inst, cap), st in pick_states.items():
        if st.confirmed_at is None:
            proposal[(inst, cap)] = list(st.proposed or ())
            seeded[(inst, cap)] = bool(st.proposed)
            missing[(inst, cap)] = list(st.missing or ())
    desc = describe_lines(scoped_req, record, on=on, names_of=names_of, uses=uses, picks=picks_conf,
                          proposal=proposal, seeded=seeded, missing=missing, reach=reach, app_id=record.app_id)
    asked_caps = set(ha_policy.caps(scoped_req))
    unused = []
    for (inst, cap), targets in pick_map.items():
        if (inst, cap) not in asked_caps and targets:
            names = names_of(inst)
            domain = "scene" if cap == "approve:scene" else cap[5:].split(".", 1)[0]
            things = [names.get(t) for t in sorted(targets)]
            unused.append({"text": f"{len(things)} {noun(domain, things, one=len(things) == 1)}",
                           "names": [t["name"] for t in things]})
    unconfirmed = [ln for ln in desc["lines"] + desc["after"] if ln["kind"] == "chosen"
                   and not ha_policy.picks_confirmed(record, ln["cap"], ln["instance"])]
    out.update(state="waiting" if waiting else "limited", desc=desc, unused=unused,
               count=_thing_count(desc), changed=sum(s["changed"] for s in desc["scenes"]),
               needs_save=waiting or any(ln["seeded"] for ln in unconfirmed)
               or any(r["changed"] is not None or r["awaiting"] for s in desc["scenes"] for r in s["rows"]))
    return out


def list_flag(record):
    """The Apps list flag for ``record`` (UX §2.10, §2.9, §3.1) as ``(text, warn)``,
    or None. A warning flag is drawn with the shared warning icon, so the text
    carries no symbol of its own.
    Cheap: no Home Assistant names, only changed scenes read their reach."""
    from broker.models import HaPickState, HaSceneApproval

    requested = list(record.requested_permissions or ())
    calls = _calls(requested)
    if not calls:
        return None
    if dropped_note(record) is not None:
        return ("Home Assistant control turned off", True)
    paused = paused_note(record)
    if paused and paused["listed"]:
        return ("Home Assistant control paused", False)
    legacy_req = _legacy(requested)
    if len(legacy_req) == len(calls):
        saved = HaPickState.objects.filter(install=record).exists() \
            or HaSceneApproval.objects.filter(install=record).exists()
        legacy_in_force = bool(_legacy(ha_policy.current_grants(record)))
        log_mode = ha_policy.mode() != "enforce" and ha_policy.legacy_accept()
        confirmed = HaPickState.objects.filter(install=record, confirmed_at__isnull=False).exists() \
            or HaSceneApproval.objects.filter(install=record).exists()
        if saved and (confirmed or not (legacy_in_force and log_mode)):
            return ("Can't control Home Assistant", True)
        return ("Asks for unlimited access", True)
    if record.ha_held:
        return ("Waiting for you", False)
    try:
        if ha_policy.changed_scenes(record):
            return ("A scene needs a check", True)
    except Exception:
        log.exception("Changed scenes for %s", record.app_id)
    return None


def kept_lines(record, pick_map, *, names_of=names_for):
    """The saved lists a rolled-back (unlimited) version doesn't use, greyed (UX §3.1)."""
    out = []
    for (inst, cap), targets in sorted(pick_map.items()):
        names = names_of(inst)
        domain = "scene" if cap == "approve:scene" else cap[5:].split(".", 1)[0]
        things = [names.get(t) for t in sorted(targets)]
        dupes = _dupes(things)
        out.append({"noun": noun(domain, things), "count": len(things),
                    "names": [label(t, dupes) for t in things]})
    return out


def used_lines(uses, *, names_of=names_for):
    """"Used in the last 30 days" for an app that isn't limited yet (UX §3)."""
    by_thing = {}
    for u in uses:
        if "." not in u.target or u.domain in ("", ha_policy.INVALID):
            continue
        k = (u.instance, u.target)
        e = by_thing.setdefault(k, {"services": set(), "last": u.last_seen})
        e["services"].add(u.service)
        e["last"] = max(e["last"], u.last_seen)
    groups = {}
    for (inst, target), e in by_thing.items():
        t = names_of(inst).get(target)
        domain = target.split(".", 1)[0]
        g = groups.setdefault((domain, frozenset(e["services"])), {"domain": domain, "services": e["services"],
                                                                     "things": [], "last": e["last"]})
        g["things"].append(t)
        g["last"] = max(g["last"], e["last"])
    out = []
    for g in groups.values():
        things = sorted(g["things"], key=lambda t: _order_key(t, set()))
        dupes = _dupes(things)
        out.append({"phrase": bare(phrase(g["domain"], g["services"])), "names": [label(t, dupes) for t in things],
                    "used": used_text(g["last"]), "rank": _RANK.get(g["domain"], 3)})
    out.sort(key=lambda x: (x["rank"], x["phrase"]))
    return out


# --- findings (UX §5) --------------------------------------------------------------

def findings(record, *, now=None, names_of=names_for):
    """``{"count", "would", "items"}`` for the last 7 days, or None."""
    from broker.models import HaShadowCount, HaTargetUse

    now = now or timezone.now()
    since_day = ha_policy.today() - timedelta(days=FINDINGS_DAYS - 1)
    count = sum(HaShadowCount.objects.filter(app_id=record.app_id, day__gte=since_day,
                                             kind__in=("legacy", "scoped")).values_list("would_refuse", flat=True))
    if not count:
        return None
    since = now - timedelta(days=FINDINGS_DAYS)
    rows = list(HaTargetUse.objects.filter(app_id=record.app_id, would_refuse=True, last_seen__gte=since)
                .order_by("-last_seen")[:FINDINGS_SHOWN])
    # While it still runs on unlimited access nothing it did was blocked:
    # the hub only recorded what would have been (UX §5).
    would = bool(_legacy(ha_policy.current_grants(record))) and ha_policy.mode() != "enforce"
    items = []
    caps = ha_policy.caps(ha_policy.scoped(record.requested_permissions))
    for u in rows:
        entity = "." in u.target and u.target.split(".", 1)[0] == u.domain and u.target != f"{u.domain}.{u.service}"
        t = names_of(u.instance).get(u.target) if entity else None
        reason = REASONS.get(u.reason, "Not on its list")
        if u.reason == "indirect_target":
            reason = "Changes things through another device" if entity else "Asked for a whole room or device"
        choose = ""
        if entity:
            for (inst, cap) in caps:
                if inst == u.instance and cap.startswith("pick:") and fnmatchcase(u.target, cap[5:]):
                    choose = reverse("hub_settings_app_choose", args=[record.app_id, slug(inst, cap)]) \
                        + "?q=" + _q(t["name"]) + "&mark=" + _q(u.target)
                    break
        items.append({"verb": humanise(u.service) if u.service not in ("", ha_policy.INVALID) else "Control",
                      "thing": t["name"] if t else "", "when": last_used(u.last_seen, now), "reason": reason,
                      "choose": choose, "noun": noun(u.domain) if choose else ""})
    return {"count": count, "count_text": count_text(count), "would": would, "items": items,
            "times": "time" if count == 1 else "times"}


def _q(text):
    from urllib.parse import quote

    return quote(str(text or ""), safe="")


# --- the install and update screens -----------------------------------------------

def install_lines(perms, *, names_of=names_for):
    """The install screen's Home Assistant lines (UX §2.7): fixed lines with
    a toggle (their strings), chosen lines with "You choose them after
    installing." Legacy strings: one "anything" line."""
    legacy = _legacy(perms)
    scoped = [p for p in _calls(perms) if p not in legacy]
    desc = describe_lines(scoped, None, names_of=names_of, reach=_no_reach)
    return {"desc": desc, "legacy": legacy, "count": _thing_count(desc)}


def _no_reach(inst, scene):
    return ha_policy.scene_reach(inst, scene)


def update_lines(record, entry, *, new=None, names_of=names_for):
    """The update review's Home Assistant part (UX §2.8): what's new
    (``new``: the limited strings the update adds; default every one the
    installed version doesn't ask for), and things used lately the new
    version can't control."""
    want = [p for p in entry.get("permissions") or () if isinstance(p, str)]
    old_calls = set(_calls(record.requested_permissions))
    new_calls = [p for p in (new if new is not None else _calls(want))
                 if p not in old_calls and _grant(p) is not None]
    from_unlimited = bool(_legacy(ha_policy.current_grants(record))) and not _legacy(want)
    desc = describe_lines(new_calls, record, names_of=names_of, app_id="") if new_calls else None
    # Used lately (scoped successes or legacy calls) but outside the new grants.
    lost = []
    if not from_unlimited:
        from bdh_sdk import ha_scope

        default = ha_policy.default_instance()
        keep = [p for p in _calls(want)]
        pick_map = ha_policy.picks(record)
        for u in _uses(record.app_id, since=timezone.now() - timedelta(days=USED_DAYS)):
            if u.would_refuse or "." not in u.target or u.target.split(".", 1)[0] != u.domain:
                continue
            inst = None if u.instance == default else u.instance
            try:
                ok = ha_scope.allowed(keep, u.domain, u.service, u.target, instance=inst, default=default,
                                      picks=pick_map) in ("scoped", "legacy")
            except Exception:
                ok = False
            if not ok:
                lost.append(names_of(u.instance).get(u.target)["name"])
    return {"desc": desc, "from_unlimited": from_unlimited, "lost": sorted(set(lost), key=fold)}


# --- the Choose page --------------------------------------------------------------

def choose_line(record, kind):
    """``(instance, cap, line)`` for the Choose page's ``kind``, or None."""
    for (inst, cap), grants in ha_policy.caps(ha_policy.scoped(record.requested_permissions)).items():
        if cap.startswith("pick:") and slug(inst, cap) == kind:
            return inst, cap, grants
    return None


def choose_items(record, inst, cap, *, names_of=names_for, now=None, live=True):
    """The Choose page's rows: ``{"groups", "chosen", "total", "flat", "seeded", "names_ok"}``.
    ``names_ok``: the list this page validates against was read and
    Home Assistant answers now (``live``); only then can it be saved."""
    from broker.models import HaPickState

    now = now or timezone.now()
    names = names_of(inst)
    listed = names.ok_for(cap[5:])
    names_ok = listed and live
    st = HaPickState.objects.filter(install=record, instance=inst, cap=cap).first()
    seeded = st is not None and st.confirmed_at is None and bool(st.proposed)
    current = set(ha_policy.picks(record).get((inst, cap), ()))
    chosen = set(st.proposed or ()) if seeded else current
    available = names.matching(cap[5:])
    ids = {t["id"] for t in available}
    # While Home Assistant is silent the saved picks still show (by id), so the
    # page never reads as if nothing were chosen; it offers no Save then.
    gone = [dict(names.get(t)) for t in sorted(chosen - ids)]
    for t in gone:
        t["found"] = not listed
    uses = _uses(record.app_id)
    last = {}
    for u in uses:
        if not u.would_refuse or u.reason == "legacy_grant":
            last[u.target] = max(last.get(u.target, u.last_seen), u.last_seen)
    every = available + gone
    dupes = _dupes(every)
    rows = []
    for t in every:
        lu = last.get(t["id"])
        rows.append({**t, "label": t["name"], "second": second_line(t, dupes),
                     "last": last_used(lu, now) if lu else "", "on": t["id"] in chosen,
                     "search": fold(" ".join((t["name"], t.get("room") or "", humanise(t["id"])))),
                     "heat": t["id"] in ha_policy.HEAT_RISK or t["domain"] in ("climate", "water_heater"),
                     "outdoor": is_outdoor(t.get("room")),
                     # A heater outside (the patio heaters): the save bar says "(outdoor heating)" (UX §4.3).
                     "outdoor_heat": is_outdoor(t.get("room")) and "heat" in fold(t["name"] + " " + t["id"])})
    flat = len(rows) < FLAT_BELOW
    groups = []
    if flat:
        groups = [{"room": "", "rows": sorted(rows, key=lambda r: fold(r["name"]))}]
    else:
        by_room = {}
        for r in rows:
            room = "Not found in Home Assistant" if not r.get("found", True) else (r.get("room") or "No room")
            by_room.setdefault(room, []).append(r)
        order = sorted((k for k in by_room if k not in ("No room", "Not found in Home Assistant")), key=fold)
        order += [k for k in ("No room", "Not found in Home Assistant") if k in by_room]
        groups = [{"room": k, "rows": sorted(by_room[k], key=lambda r: fold(r["name"])),
                   "missing": k == "Not found in Home Assistant"} for k in order]
    return {"groups": groups, "chosen": len(chosen & (ids | set(t["id"] for t in gone))) if listed else len(chosen),
            "total": len(rows), "flat": flat, "seeded": seeded, "names_ok": names_ok,
            "missing_seeds": [humanise(m) for m in (st.missing or ())] if seeded and st else [],
            "valid": ids | chosen}


# --- Settings → Home Assistant: the mode and its evidence (UX §6, §6.1) ------------

def _join_names(names):
    names = list(names)
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def _day_text(day):
    return f"{day:%a}, {day:%b} {day.day}"


def days_left(g, now):
    """Whole days until Block can be chosen, rounded up (a real ceiling):
    the gate opens at :func:`ha_policy.gate_opens_at` (midnight, hub time,
    after the clean days), so "1 more day" from 24 hours away down to the
    moment it opens, and exactly 48 hours is "2 more days".
    None once it has opened (no count). Counted in elapsed time, so a
    23- or 25-hour day around an offset change counts as it really is."""
    clean = g.get("clean_since")
    if clean is None:
        return None
    opens = ha_policy.gate_opens_at(clean)
    # In UTC: two datetimes in the same ZoneInfo subtract by wall clock.
    left = (opens.astimezone(dt_timezone.utc) - now.astimezone(dt_timezone.utc)).total_seconds()
    if left <= 0:
        return None
    return math.ceil(left / 86400)


def mode_view(now=None):
    """Everything the mode row and its evidence block show."""
    from broker.models import AppInstall, HaShadowCount

    now = now or timezone.now()
    mode = ha_policy.mode()
    g = ha_policy.gate()
    since = g.get("log_since")
    since_day = timezone.localtime(since).date() if since else None
    unlimited, would, rows = [], [], []
    for a in g["apps"]:
        install = AppInstall.objects.filter(app_id=a["app_id"]).first()
        if install is None:
            continue
        name = app_names.install_name(install)
        rev = ha_policy.revision(install)
        refused = 0
        if since_day is not None:
            refused = sum(r.would_refuse for r in HaShadowCount.objects.filter(
                app_id=a["app_id"], revision=rev, day__gte=since_day)
                if not r.kind.startswith("path:") and r.kind != "migration")
        calls = a["calls"]
        calls_text = ("1,000+ calls" if calls >= USE_CAP else
                      f"{calls:,} call{'' if calls == 1 else 's'}")
        if a["legacy"]:
            unlimited.append(name)
        if refused:
            would.append(f"{name} would be blocked from doing {refused} thing{'' if refused == 1 else 's'} "
                         f"it did this week.")
        if not calls and not a["waived"]:
            text, ok = f"No calls in the last {GATE_WORD}.", None
        elif not calls:
            text, ok = (f"No calls in the last {GATE_WORD}. Counted as ready by {a['waived_by'] or 'an admin'}, "
                        f"{stamp(a['waived_at'], now)}."), True
        elif refused:
            text, ok = f"{calls_text} · {refused} would have been blocked", False
        elif a["missing_paths"] and not a["waived"]:
            text, ok = f"{calls_text} · some of what it does hasn't been used yet", None
        else:
            text, ok = f"{calls_text} in the last {GATE_WORD} · none would have been blocked", True
        rows.append({"app_id": a["app_id"], "name": name, "icon": app_names.install_icon(install),
                     "text": text, "ok": ok and not a["legacy"], "legacy": a["legacy"],
                     # An unlimited app keeps the gate shut whatever its calls, so a
                     # waiver can't make it ready: don't offer one.
                     "waive": not a["legacy"] and not a["waived"] and (not calls or bool(a["missing_paths"])),
                     "unwaive": a["waived"], "refused": refused,
                     "url": reverse("hub_settings_app_manage", args=[a["app_id"]]) + "#ha"})
    rows.sort(key=lambda r: fold(r["name"]))
    kinds = {p["kind"] for p in g["problems"]}
    if g["ok"]:
        gate_text = f"Yes: every app has been used for {GATE_WORD} with nothing that would have been blocked."
    elif "not_logging" in kinds:
        gate_text = ""
    else:
        parts = []
        n = sum(1 for r in rows if r["refused"])
        if n:
            parts.append(f"{n} app{'' if n == 1 else 's'} would have been blocked")
        n = sum(1 for r in rows if r["waive"] and not r["refused"])
        if n:
            parts.append(f"{n} app{' has' if n == 1 else 's have'}n't been used")
        n = len(unlimited)
        if n:
            parts.append(f"{n} app{' is' if n == 1 else 's are'} still unlimited")
        if kinds & {"telemetry_gap", "in_flight"}:
            parts.append("some calls haven't been counted yet")
        left = days_left(g, now) if "too_new" in kinds else None
        if left:
            parts.append(f"recording for {left} more day{'' if left == 1 else 's'}")
        gate_text = "Not yet: " + (", ".join(parts) if parts else "still recording") + "."
    return {"mode": mode, "gate": g, "ready": g["ok"], "gate_text": gate_text, "rows": rows,
            "since": (f"Recording since {_day_text(_hub_time(since))}, "
                      f"{_hub_time(since):%-I:%M %p}." if since else ""),
            "unlimited_note": (f"{_join_names(unlimited)} can't control anything in Home Assistant until "
                               f"{'it updates' if len(unlimited) == 1 else 'they update'}.") if unlimited else "",
            "would_note": " ".join(would), "tz_note": tz_note()}


GATE_WORD = f"{ha_policy.GATE_DAYS} days"
