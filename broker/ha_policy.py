"""Scoped Home Assistant writes: what an app's ``ha.call`` grants let it reach.

The grammar, the reviewed service table and the payload check are the SDK's
(:mod:`bdh_sdk.ha_scope`), one source for the hub, ``FakeBroker`` and the
catalog. This module adds what only the hub knows: the admin's picks and
scene approvals, the swap fence, indirect reach (groups, scenes, speaker
groups), the hub's mode, telemetry and the gate to Block.

Modes (``HaPolicyState.mode``): a confirmed scoped grant is enforced in every
mode. ``log`` (the default) runs calls under a legacy (unscoped) grant
exactly as before and records what the policy would have said; ``enforce``
refuses them; ``off`` runs them without recording. No admin path ever grants
a legacy string.
"""
import atexit
import datetime
import hashlib
import json
import logging
import threading
from fnmatch import fnmatchcase
from pathlib import Path

from bdh_sdk import ha_scope
from bdh_sdk.ha_scope import POLICY_VERSION, ScopeError
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

log = logging.getLogger(__name__)

MODES = ("off", "log", "enforce")
DEFAULT_MODE = "log"

# Usage rows kept (HaTargetUse): past these only an overflow row counts.
USE_CAP_PER_APP = 500
USE_CAP_PER_HUB = 5000
OVERFLOW = "(other)"

MAX_DEPTH = 4
# Platforms whose reach the hub can't see: a target on one is refused.
OPAQUE_PLATFORMS = frozenset({"switch_as_x", "template", "universal"})
GATE_DAYS = 7

# Entities no seed may include, for any app, whatever SEEDS says.
NEVER_SEED = frozenset({
    "switch.smart_outlet_2_socket_2",  # SP: Basement Master Gecko Hot Tub Controller
})
# Entities that heat although their domain doesn't say so: a picker row or
# Manage line for one carries the heating warning.
HEAT_RISK = frozenset({
    "switch.smart_outlet_2_socket_2",
})

# The reviewed per-app seeds (plan §6.2), keyed by app and cap. Applied once
# per (install, cap), only for entities that exist on the hub's default
# instance; the admin confirms them on Manage. Never from traffic.
SEEDS = {
    "device_control": {
        "pick:switch.*": (
            "switch.basement_master_ensuite_bathroom_exhaust_fan", "switch.basement_master_tv_socket_1",
            "switch.exterior_lower_deck_sconces", "switch.garage_main_lights",
            "switch.kids_bathroom_toilet_exhaust_fan", "switch.kids_bathroom_tub_exhaust_fan",
            "switch.living_room_tv_socket_1", "switch.living_room_tv_socket_2",
            "switch.master_bathroom_exhaust_fan", "switch.master_bedroom_tv_socket_1",
            "switch.master_bedroom_tv_socket_2", "switch.media_room_tv_socket_1",
            "switch.media_room_tv_socket_2", "switch.office_tv_socket_1", "switch.office_tv_socket_2",
            "switch.patio_deck_heaters", "switch.pdu_audio_rack_basement_master_en_suite",
            "switch.pdu_audio_rack_deck_sonos", "switch.pdu_audio_rack_dining_room_sonos",
            "switch.pdu_audio_rack_master_en_suite", "switch.pdu_audio_rack_outlet_10",
            "switch.pdu_audio_rack_outlet_9", "switch.powder_room_exhaust_fan",
            "switch.ski_room_exhaust_fan"
        ),
        "pick:light.*": (
            "light.bar_main_lights", "light.bar_shelf_lights", "light.basement_game_area_main_lights",
            "light.basement_master_bedroom_accent_lights",
            "light.basement_master_bedroom_left_reading_light",
            "light.basement_master_bedroom_main_lights",
            "light.basement_master_bedroom_right_reading_light",
            "light.basement_master_ensuite_bathroom_main_lights",
            "light.basement_master_ensuite_bathroom_vanity_lights",
            "light.bunk_with_queen_bedroom_main_lights", "light.dining_room_chandelier",
            "light.double_bunk_bedroom_main_lights", "light.downstairs_hallway_main_lights",
            "light.exterior_deck_ceiling_lights", "light.exterior_deck_sconce_lights",
            "light.exterior_front_sconces", "light.front_foyer_chandelier",
            "light.garage_storage_room_main_lights", "light.hallway_main_lights", "light.hot_tub_light",
            "light.kids_bathroom_main_lights", "light.kids_bathroom_toilet_room_lights",
            "light.kids_bathroom_tub_lights", "light.kids_bathroom_vanity_lights",
            "light.kitchen_island_pendants", "light.kitchen_main_lights", "light.kitchen_shelf_lights",
            "light.living_room_main_lights", "light.master_bathroom_main_lights",
            "light.master_bathroom_vanity_lights", "light.master_bedroom_accent_lights",
            "light.master_bedroom_chandelier", "light.master_bedroom_closet_light",
            "light.master_bedroom_left_reading_light", "light.master_bedroom_main_lights",
            "light.master_bedroom_right_reading_light", "light.office_main_lights",
            "light.office_table_lamp", "light.powder_room_main_lights",
            "light.powder_room_vanity_lights", "light.ski_room_main_lights",
            "light.stairs_downstairs_sconce_lights", "light.stairs_lower_step_lights",
            "light.stairs_screen_accent_lights", "light.stairs_upper_step_lights",
            "light.stairs_upstairs_hanging_lights", "light.under_stairs_storage_room_main_lights"
        ),
        "pick:cover.*": (
            "cover.all_deck_roller_shades", "cover.basement_game_area_small_window",
            "cover.basement_master_bedroom_large_window_shade",
            "cover.basement_master_bedroom_small_shades", "cover.bbq_deck_roller_shade",
            "cover.double_bunk_room_bedroom_shades", "cover.kitchen_left_window",
            "cover.kitchen_right_window", "cover.left_deck_roller_shade",
            "cover.living_room_large_window_shade", "cover.living_room_small_window",
            "cover.master_bedroom_large_window_shade", "cover.master_bedroom_window_24",
            "cover.master_bedroom_window_24_1", "cover.master_bedroom_window_25",
            "cover.master_bedroom_window_25_1", "cover.master_bedroom_window_26",
            "cover.office_large_window_shades", "cover.office_small_window",
            "cover.queen_and_bunk_bedroom_window_shade", "cover.right_deck_roller_shade",
            "cover.side_deck_roller_shade"
        ),
        "approve:scene": ("scene.cooking", "scene.dinner", "scene.living_room_entertaining", "scene.movie"),
    },
    "frame": {
        "pick:switch.*": (
            "switch.basement_master_tv_socket_1", "switch.living_room_tv_socket_1",
            "switch.master_bedroom_tv_socket_1", "switch.media_room_tv_socket_1",
            "switch.office_tv_socket_1",
        ),
    },
    "sentinel": {"pick:notify.*": ("notify.mobile_app_stefan",)},
    "unifi_screens": {"pick:notify.*": ("notify.mobile_app_stefan",)},
}


# --- the hub's mode -------------------------------------------------------------

def state():
    from .models import HaPolicyState

    row = HaPolicyState.objects.filter(pk=1).first()
    return row or HaPolicyState(pk=1)


def mode():
    value = state().mode
    return value if value in MODES else DEFAULT_MODE


def legacy_accept():
    return bool(state().legacy_accept)


def set_mode(value, *, by=""):
    from .models import AuditEntry, HaPolicyState

    if value not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}")
    row, _ = HaPolicyState.objects.get_or_create(pk=1)
    before = row.mode
    row.mode, row.changed_by, row.changed_at = value, by, timezone.now()
    row.save()
    AuditEntry.record("hub", "ha.scope_mode", True, json.dumps({"from": before, "to": value, "by": by}))
    return row


def set_legacy_accept(on, *, by=""):
    from .models import AuditEntry, HaPolicyState

    row, _ = HaPolicyState.objects.get_or_create(pk=1)
    row.legacy_accept, row.changed_by, row.changed_at = bool(on), by, timezone.now()
    row.save()
    AuditEntry.record("hub", "ha.legacy_accept", True, json.dumps({"on": row.legacy_accept, "by": by}))
    return row


# --- instance -------------------------------------------------------------------

def default_instance():
    from hub_settings import ha as instances

    return instances.default_id() or "ha"


def resolve_instance(value):
    """The instance id a call names (its ``instance``, or the hub's default),
    resolved once and used for the check, the reads, the dispatch, the picks
    and the usage row. Raises ValueError for an unknown one."""
    from hub_settings import ha as instances

    if value is None:
        return default_instance()
    if not isinstance(value, str) or not instances.exists(value):
        raise ValueError(f"unknown Home Assistant instance {value!r}")
    return value


# --- an install's HA write grants ------------------------------------------------

def _calls(perms):
    return [p for p in perms or () if isinstance(p, str) and p.startswith("ha.call:")]


def current_grants(install):
    """The ``ha.call`` strings in force for ``install`` outside a swap:
    granted ∩ requested, plus legacy strings held until the admin saves."""
    requested = set(install.requested_permissions or ())
    granted = [p for p in _calls(install.granted_permissions) if p in requested]
    return sorted(set(granted) | set(_calls(install.ha_held)))


def grants_for_call(install, generation=None):
    """The ``ha.call`` strings in force for a call authenticated with
    ``generation``'s token (None: unknown, treated as the current access).

    During an update that changes HA access the old container keeps the old
    access and the new one has none until it is healthy (``not_ready``);
    after it, the replaced token has none."""
    pending = install.pending_access
    if pending:
        if generation is not None and generation == pending.get("generation"):
            raise ScopeError("not_ready", f"{install.app_id} is being updated; Home Assistant "
                             "access starts once the new version is running")
        return sorted(set(_calls(pending.get("old"))))
    if install.ha_generation and generation is not None and generation < install.ha_generation:
        raise ScopeError("not_ready", f"{install.app_id}'s Home Assistant access moved to its new version")
    return current_grants(install)


def picks(install):
    """``{(instance, cap): {target, ...}}`` from the DB (no cache: a change on
    Manage applies to the next call)."""
    from .models import HaTargetPick

    out = {}
    for inst, cap, target in HaTargetPick.objects.filter(install=install).values_list(
            "instance", "cap", "target"):
        out.setdefault((inst, cap), set()).add(target)
    return out


def has_legacy(perms):
    return any(ha_scope.is_legacy_call(p) for p in perms or ())


def scoped(perms):
    return [p for p in _calls(perms) if not ha_scope.is_legacy_call(p)]


# --- reach: what a target really changes ----------------------------------------

class Reader:
    """Hub-side reads of one HA instance for one call (states and the entity
    registry's platforms). Nothing is cached across calls."""

    def __init__(self, instance):
        self.instance = instance
        self._platforms = None
        self._states = {}

    def platform(self, eid):
        if self._platforms is None:
            from bdh_sdk import ha

            reply = ha.ws_commands({"type": "config/entity_registry/list_for_display"},
                                   instance=self.instance)
            entities = (reply[0] or {}).get("entities") if reply and isinstance(reply[0], dict) else None
            if not isinstance(entities, list):
                raise ScopeError("indirect_target", "Home Assistant's entity registry couldn't be read")
            self._platforms = {e.get("ei"): e.get("pl") for e in entities if isinstance(e, dict)}
        return self._platforms.get(eid)

    def state(self, eid):
        if eid not in self._states:
            from bdh_sdk import ha

            try:
                self._states[eid] = ha.get_entity_state(eid, instance=self.instance)
            except ha.HAError:
                self._states[eid] = None
        return self._states[eid]


def _members(reader, eid):
    """The entities ``eid`` passes a call on to (empty for a plain entity).
    Raises ScopeError (``indirect_target``) when that can't be known."""
    st = reader.state(eid)
    if not isinstance(st, dict):
        raise ScopeError("indirect_target", f"{eid}'s state can't be read", eid)
    attrs = st.get("attributes") if isinstance(st.get("attributes"), dict) else {}
    platform = reader.platform(eid)
    if platform in OPAQUE_PLATFORMS:
        raise ScopeError("indirect_target", f"{eid} passes calls on to entities the hub can't see", eid)
    listed = attrs.get("entity_id")
    members = []
    if listed is not None:
        if not isinstance(listed, list) or not all(isinstance(m, str) for m in listed):
            raise ScopeError("indirect_target", f"{eid}'s members can't be read", eid)
        members += listed
    elif platform == "group":
        raise ScopeError("indirect_target", f"{eid} is a group whose members can't be read", eid)
    elif platform is None and eid.split(".", 1)[0] not in ("notify",):
        raise ScopeError("indirect_target", f"{eid} isn't in Home Assistant's registry, so what it "
                         "changes can't be checked", eid)
    if eid.startswith("media_player."):
        grouped = attrs.get("group_members")
        if grouped is not None:
            if not isinstance(grouped, list) or not all(isinstance(m, str) for m in grouped):
                raise ScopeError("indirect_target", f"{eid}'s speaker group can't be read", eid)
            members += [m for m in grouped if m != eid]
    return members


def reach(reader, eid):
    """Every entity a call on ``eid`` changes besides ``eid``, expanded
    through groups, scenes and speaker groups (depth <= 4, cycles refused)."""
    out = set()

    def walk(node, depth, path):
        for m in _members(reader, node):
            if m in path:
                raise ScopeError("indirect_target", f"{eid}'s members loop back on themselves", m)
            if depth >= MAX_DEPTH:
                raise ScopeError("indirect_target", f"{eid}'s members nest too deep to check", m)
            out.add(m)
            walk(m, depth + 1, path | {m})

    walk(eid, 1, {eid})
    out.discard(eid)
    return out


def members_hash(members):
    return hashlib.sha256(json.dumps(sorted(members)).encode()).hexdigest()


def check_reach(install, grants, checked, instance, pick_map, reader=None, scene_hash=True):
    """Refuse ``checked`` when a target reaches something the grants don't
    cover (groups, speaker groups) or a scene changed since it was allowed."""
    from .models import HaSceneApproval

    if checked.domain == "notify":
        return
    reader = reader or Reader(instance)
    default = default_instance()
    inst = None if instance == default else instance
    for eid in (*checked.targets, *checked.extra_targets):
        members = reach(reader, eid)
        if checked.domain == "scene":
            if not scene_hash:  # the shadow, before Save stores the approval
                continue
            row = HaSceneApproval.objects.filter(install=install, instance=instance, scene=eid).first()
            if row is None or row.members_hash != members_hash(members):
                raise ScopeError("changed", f"{eid} has changed since it was allowed", eid)
            continue
        for m in sorted(members):
            d = m.split(".", 1)[0]
            if ha_scope.allowed(grants, d, checked.service, m, instance=inst, default=default,
                                picks=pick_map) != "scoped":
                raise ScopeError("indirect_target", f"{eid} also changes {m}, which isn't allowed", m)


def scene_reach(instance, scene):
    """``(members, hash)`` of ``scene`` now, for an approval."""
    members = sorted(reach(Reader(instance), scene))
    return members, members_hash(members)


# --- the decision ---------------------------------------------------------------

def decide(install, domain, service, entity_id, extra, instance, generation=None, reader=None):
    """Decide a ``call_service``. Returns ``("legacy", grants)`` for a call
    only legacy grants name (the caller handles it by mode) or
    ``("scoped", CheckedCall)``, or raises ScopeError."""
    grants = grants_for_call(install, generation)
    default = default_instance()
    inst = None if instance == default else instance
    mode_ = ha_scope.governing(grants, domain, service, instance=inst, default=default)
    if mode_ is None:
        raise ScopeError("out_of_scope", f"may not call {domain}.{service}", f"{domain}.{service}")
    if mode_ == "legacy":
        return "legacy", grants
    checked = ha_scope.check_call(domain, service, entity_id, extra)
    pick_map = picks(install)
    ha_scope.authorize(grants, checked, instance=inst, default=default, picks=pick_map)
    check_reach(install, grants, checked, instance, pick_map, reader)
    return "scoped", checked


def shadow(install, domain, service, entity_id, extra, instance):
    """For a call run under a legacy grant: would the app's requested scoped
    grants (with its picks) have allowed it? ``(would_refuse, reason, targets)``."""
    pending = scoped(install.requested_permissions)
    default = default_instance()
    inst = None if instance == default else instance
    try:
        checked = ha_scope.check_call(domain, service, entity_id, extra)
        targets = (*checked.targets, *checked.extra_targets)
        if not pending:
            return True, "legacy_grant", targets
        pick_map = picks(install)
        ha_scope.authorize(pending, checked, instance=inst, default=default, picks=pick_map)
        # What the target really reaches too (groups, unregistered entities):
        # otherwise the gate passes and the app breaks on Save.
        check_reach(install, pending, checked, instance, pick_map, scene_hash=False)
        return False, "", targets
    except ScopeError as exc:
        return True, exc.reason, (exc.entity,) if exc.entity else ()


# --- telemetry ------------------------------------------------------------------

_lock = threading.Lock()
_gaps = {}  # app_id -> writes that failed and weren't counted yet


def _gap_file():
    from . import catalog

    try:
        return Path(catalog.cache_dir()) / "ha_telemetry_gaps.json"
    except Exception:
        return None


def _save_gaps_at_exit():
    with _lock:
        pending = {k: v for k, v in _gaps.items() if v}
    path = _gap_file()
    if not pending or path is None:
        return
    try:
        old = json.loads(path.read_text()) if path.exists() else {}
        for k, v in pending.items():
            old[k] = old.get(k, 0) + v
        path.write_text(json.dumps(old))
    except Exception:
        log.warning("HA telemetry: %s unrecorded writes lost at exit", sum(pending.values()))


atexit.register(_save_gaps_at_exit)


def _take_gaps(app_id):
    with _lock:
        n = _gaps.pop(app_id, 0)
    path = _gap_file()
    if path is not None and path.exists():
        try:
            saved = json.loads(path.read_text())
            n += int(saved.pop(app_id, 0))
            path.write_text(json.dumps(saved))
        except Exception:
            log.warning("HA telemetry: couldn't read the saved gaps")
    return n


def today():
    return timezone.localdate()


def _count(app_id, kind, *, calls=1, would_refuse=0, eval_errors=0, gaps=0):
    from .models import HaShadowCount

    key = {"app_id": app_id, "day": today(), "policy_version": POLICY_VERSION, "kind": kind[:64]}
    n = HaShadowCount.objects.filter(**key).update(
        calls=F("calls") + calls, would_refuse=F("would_refuse") + would_refuse,
        eval_errors=F("eval_errors") + eval_errors, telemetry_gaps=F("telemetry_gaps") + gaps)
    if not n:
        try:
            with transaction.atomic():
                HaShadowCount.objects.create(**key, calls=calls, would_refuse=would_refuse,
                                             eval_errors=eval_errors, telemetry_gaps=gaps)
        except IntegrityError:
            HaShadowCount.objects.filter(**key).update(
                calls=F("calls") + calls, would_refuse=F("would_refuse") + would_refuse,
                eval_errors=F("eval_errors") + eval_errors, telemetry_gaps=F("telemetry_gaps") + gaps)


def _use(app_id, instance, domain, service, target, would_refuse, reason):
    from .models import HaTargetUse

    key = {"app_id": app_id, "instance": instance, "domain": domain[:64], "service": service[:64],
           "target": target[:255], "would_refuse": would_refuse, "reason": reason,
           "policy_version": POLICY_VERSION}
    if HaTargetUse.objects.filter(**key).update(count=F("count") + 1, last_seen=timezone.now()):
        return
    if (HaTargetUse.objects.filter(app_id=app_id).count() >= USE_CAP_PER_APP
            or HaTargetUse.objects.count() >= USE_CAP_PER_HUB):
        key.update(domain="", service="", target=OVERFLOW, reason="")
        if HaTargetUse.objects.filter(**key).update(count=F("count") + 1, last_seen=timezone.now()):
            return
    try:
        with transaction.atomic():
            HaTargetUse.objects.create(**key, count=1)
    except IntegrityError:
        HaTargetUse.objects.filter(**key).update(count=F("count") + 1)


def record(app_id, *, kind, instance, domain, service, targets=(), would_refuse=False, reason="",
           eval_error=False, path=None, migration=None):
    """Count one HA write call. Never raises: a telemetry failure is counted
    as a gap (reported with the next write) and never touches the call."""
    gaps = 0
    try:
        gaps = _take_gaps(app_id)
        _count(app_id, kind, would_refuse=int(would_refuse), eval_errors=int(eval_error), gaps=gaps)
        gaps = 0
        if migration is not None:
            _count(app_id, "migration", would_refuse=int(migration))
        if isinstance(path, str) and path:
            _count(app_id, f"path:{path[:59]}")
        for t in targets or (f"{domain}.{service}",):
            _use(app_id, instance, domain, service, t, would_refuse, reason)
    except Exception:
        log.exception("HA telemetry for %s failed", app_id)
        with _lock:
            _gaps[app_id] = _gaps.get(app_id, 0) + 1 + gaps


# --- the gate to Block -----------------------------------------------------------

def _writers():
    from .models import AppInstall

    return [i for i in AppInstall.objects.filter(enabled=True).order_by("app_id")
            if current_grants(i) or _calls(i.requested_permissions)]


def _paths(install):
    paths = (install.manifest or {}).get("ha_paths") if isinstance(install.manifest, dict) else None
    return [p for p in paths or () if isinstance(p, str)]


def gate(day=None):
    """Whether this hub may be set to Block: :data:`GATE_DAYS` complete local
    days (ending yesterday) under the current policy version with no would-be
    refusals, evaluation errors or telemetry gaps, and every app that writes
    to HA seen calling on each declared path (or waived by the admin).

    Returns ``{"ok", "days", "clean_since", "problems", "apps"}``."""
    from .models import HaGateWaiver, HaShadowCount

    end = (day or today()) - datetime.timedelta(days=1)
    start = end - datetime.timedelta(days=GATE_DAYS - 1)
    rows = list(HaShadowCount.objects.filter(policy_version=POLICY_VERSION, day__gte=start, day__lte=end))
    bad_days = sorted({r.day for r in rows if (r.would_refuse or r.eval_errors or r.telemetry_gaps)
                       and not r.kind.startswith("path:") and r.kind != "migration"})
    problems = []
    if bad_days:
        problems.append({"kind": "refusals", "last": bad_days[-1].isoformat()})
    first = HaShadowCount.objects.filter(policy_version=POLICY_VERSION).order_by("day").values_list(
        "day", flat=True).first()
    if first is None or first > start:
        problems.append({"kind": "too_new", "since": first.isoformat() if first else None})
    waived = {w.app_id: w for w in HaGateWaiver.objects.all()}
    apps = []
    for install in _writers():
        mine = [r for r in rows if r.app_id == install.app_id]
        calls = sum(r.calls for r in mine if not r.kind.startswith("path:") and r.kind != "migration")
        seen = {r.kind[5:] for r in mine if r.kind.startswith("path:") and r.calls}
        missing = [p for p in _paths(install) if p not in seen]
        legacy = bool(has_legacy(current_grants(install)))
        w = waived.get(install.app_id)
        covered = (calls > 0 and not missing) or w is not None
        apps.append({"app_id": install.app_id, "calls": calls, "missing_paths": missing,
                     "legacy": legacy, "waived": bool(w), "waived_by": w.by if w else "",
                     "waived_at": w.at if w else None, "covered": covered})
        if not covered:
            problems.append({"kind": "unexercised", "app_id": install.app_id})
        if legacy:
            problems.append({"kind": "legacy", "app_id": install.app_id})
    clean_since = (bad_days[-1] + datetime.timedelta(days=1)) if bad_days else (first or None)
    return {"ok": not problems, "days": GATE_DAYS, "clean_since": clean_since,
            "problems": problems, "apps": apps}


def waive(app_id, *, by=""):
    from .models import AuditEntry, HaGateWaiver

    HaGateWaiver.objects.get_or_create(app_id=app_id, defaults={"by": by})
    AuditEntry.record(app_id, "ha.gate_waive", True, json.dumps({"by": by}))


def unwaive(app_id, *, by=""):
    from .models import AuditEntry, HaGateWaiver

    HaGateWaiver.objects.filter(app_id=app_id).delete()
    AuditEntry.record(app_id, "ha.gate_unwaive", True, json.dumps({"by": by}))


# --- seeds, picks and approvals ---------------------------------------------------

def seed_for(app_id, cap):
    return tuple(t for t in SEEDS.get(app_id, {}).get(cap, ()) if t not in NEVER_SEED)


def caps(perms):
    """``{cap: [grant, ...]}`` for the pick/approve grants in ``perms``."""
    out = {}
    for p in scoped(perms):
        g = ha_scope.parse_call_grant(p)
        if g is not None and g.cap and ha_scope.call_grant_problem(p) is None:
            out.setdefault(g.cap, []).append(p)
    return out


def _instance_of(perms, cap):
    for p in perms:
        g = ha_scope.parse_call_grant(p)
        if g is not None and g.cap == cap:
            return g.instance or default_instance()
    return default_instance()


def apply_seeds(install, exists):
    """Pick the reviewed seeds for ``install``'s requested caps, once per cap
    ever (a cap seeded before is never seeded again, so a removed pick isn't
    brought back). ``exists(entity_id)`` says whether HA has it; the ones it
    doesn't are kept on the state row for Manage. Picks stay unconfirmed."""
    from .models import HaPickState, HaTargetPick

    requested = scoped(install.requested_permissions)
    for cap, grants in caps(requested).items():
        seed = seed_for(install.app_id, cap)
        st, created = HaPickState.objects.get_or_create(install=install, cap=cap)
        if not created or not seed:
            continue
        inst = _instance_of(grants, cap)
        missing = []
        for target in seed:
            pattern = cap[5:] if cap.startswith("pick:") else "scene.*"
            if not fnmatchcase(target, pattern):
                continue
            if exists(target):
                HaTargetPick.objects.get_or_create(install=install, instance=inst, cap=cap, target=target)
            else:
                missing.append(target)
        st.seeded_from, st.missing = "plan", missing
        st.save(update_fields=["seeded_from", "missing"])


def save_picks(install, cap, targets, *, by="", reader_for=None):
    """The admin's picks for ``cap`` (replacing the old ones), confirmed. A
    scene is stored with the hash of what it reaches now. Every target must
    fit the cap's glob; heating-risk entities may be picked (with the warning)."""
    from .models import AuditEntry, HaPickState, HaSceneApproval, HaTargetPick

    grants = caps(scoped(install.requested_permissions)).get(cap)
    if not grants:
        raise ValueError(f"{install.app_id} doesn't ask for {cap}")
    inst = _instance_of(grants, cap)
    pattern = cap[5:] if cap.startswith("pick:") else "scene.*"
    targets = sorted(set(targets))
    for t in targets:
        if not isinstance(t, str) or not fnmatchcase(t, pattern) or not ha_scope._ENTITY_RE.fullmatch(t):
            raise ValueError(f"{t!r} isn't a {pattern} entity")
    hashes = {}
    if cap == "approve:scene":
        for s in targets:
            members, digest = scene_reach(inst, s) if reader_for is None else reader_for(inst, s)
            hashes[s] = (members, digest)
    with transaction.atomic():
        before = set(HaTargetPick.objects.filter(install=install, instance=inst, cap=cap)
                     .values_list("target", flat=True))
        HaTargetPick.objects.filter(install=install, instance=inst, cap=cap).exclude(target__in=targets).delete()
        for t in targets:
            HaTargetPick.objects.get_or_create(install=install, instance=inst, cap=cap, target=t)
        if cap == "approve:scene":
            HaSceneApproval.objects.filter(install=install, instance=inst).exclude(scene__in=targets).delete()
            for s, (members, digest) in hashes.items():
                HaSceneApproval.objects.update_or_create(
                    install=install, instance=inst, scene=s,
                    defaults={"members_hash": digest, "members": members, "approved_by": by})
        st, _ = HaPickState.objects.get_or_create(install=install, cap=cap)
        st.confirmed_at, st.confirmed_by = timezone.now(), by
        st.save(update_fields=["confirmed_at", "confirmed_by"])
    AuditEntry.record(install.app_id, "ha.picks", True, json.dumps(
        {"cap": cap, "added": sorted(set(targets) - before), "removed": sorted(before - set(targets)),
         "by": by})[:500])


def store_exact_scenes(install, perms, *, by="", reader_for=None):
    """Hash the scenes named by exact ``scene.turn_on@scene.x`` grants in
    ``perms`` (approved at install or on Save)."""
    from .models import HaSceneApproval

    for p in scoped(perms):
        g = ha_scope.parse_call_grant(p)
        if g and g.kind == "exact" and g.domain == "scene":
            inst = g.instance or default_instance()
            members, digest = scene_reach(inst, g.target) if reader_for is None else reader_for(inst, g.target)
            HaSceneApproval.objects.update_or_create(
                install=install, instance=inst, scene=g.target,
                defaults={"members_hash": digest, "members": members, "approved_by": by})


def confirmed(install):
    """Whether the admin has saved this install's scoped list (no legacy held
    and every requested scoped string granted)."""
    want = set(scoped(install.requested_permissions))
    return not install.ha_held and want <= set(install.granted_permissions or ())


def allowed_targets(install, domain, service, instance):
    """``ha.targets``: what ``domain.service`` may reach on ``instance``
    (exact grants plus picks); None under a legacy grant (anything)."""
    grants = current_grants(install)
    default = default_instance()
    inst = None if instance == default else instance
    try:
        how = ha_scope.governing(grants, domain, service, instance=inst, default=default)
    except ScopeError:
        return []
    if how != "scoped":
        return None if how == "legacy" else []
    out = set()
    pick_map = picks(install)
    for p in grants:
        g = ha_scope.parse_call_grant(p)
        if g is None or g.kind == "legacy" or ha_scope.call_grant_problem(p) is not None:
            continue
        if (g.instance or default) != instance or not ha_scope.names_service(g, domain, service):
            continue
        if g.kind == "exact":
            out.add(g.target)
        elif g.kind == "none" and domain == "notify":
            out.add(f"notify.{service}")
        elif g.cap:
            out |= {t for t in pick_map.get((instance, g.cap), ())
                    if g.kind == "approve" or fnmatchcase(t, g.target)}
    return sorted(out)
