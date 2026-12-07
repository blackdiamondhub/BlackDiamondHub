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
import os
import re
import threading
import time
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
INVALID = "(invalid)"
_ID_RE = re.compile(r"[a-z0-9_]{1,64}")


def clean_id(value):
    """``value`` when it is a well-formed HA domain or service id, else
    :data:`INVALID` (what an app sent is never stored or shown as given)."""
    return value if isinstance(value, str) and _ID_RE.fullmatch(value) else INVALID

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

# The reviewed per-app seeds (plan §6.2), keyed by site (the site.toml slug,
# settings.HUB_SITE), then app and cap. Each site has its own table: entity
# ids are per Home Assistant, and an id that also exists at another site
# (same name, different device) must never be pre-ticked there. A site
# without a table gets no seeds. Applied once per (install, cap), only for
# entities that exist on the hub's default instance; the admin confirms them
# on Manage. Never from traffic.
_SUNPEAKS_SEEDS = {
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
SEEDS_BY_SITE = {
    "sunpeaks": _SUNPEAKS_SEEDS,
    # Checked against Mercer Island's Home Assistant: only this one is used
    # there today; the Sun Peaks ids that also exist at MI are other devices.
    "mercerisland": {
        "unifi_screens": {"pick:notify.*": ("notify.mobile_app_stefan",)},
    },
}


def site():
    """The slug of the site this hub serves (``settings.HUB_SITE``), read at call time."""
    from django.conf import settings

    return getattr(settings, "HUB_SITE", "") or ""


def site_seeds(slug=None):
    """``{app_id: {cap: (target, ...)}}`` for ``slug`` (default: this hub's
    site); ``{}`` for a site without a table."""
    return SEEDS_BY_SITE.get(site() if slug is None else slug, {})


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


def accepts_legacy():
    """Whether a version asking for unlimited access may be installed anew:
    only in log mode, and only while the hub still accepts such versions."""
    return mode() != "enforce" and legacy_accept()


class GateClosed(ValueError):
    """Block was asked for but the gate isn't open (see :func:`gate`)."""

    def __init__(self, result):
        super().__init__("this hub can't block yet: " + ", ".join(sorted({p["kind"] for p in result["problems"]})))
        self.result = result


def set_mode(value, *, by=""):
    """Set the hub's mode. ``enforce`` only once :func:`gate` is open (checked
    here, whatever page or command asks): raises :class:`GateClosed`.

    The gate check and the store are one transaction holding the mode row
    locked: a write that starts meanwhile either left its marker before the
    check (``in_flight`` holds the gate) or reads its mode
    (:func:`write_policy`) only after the store, so it sees Block. No write
    runs under the old mode unaccounted for."""
    from .models import HaPolicyState

    if value not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}")
    HaPolicyState.objects.get_or_create(pk=1)
    with transaction.atomic():
        row = HaPolicyState.objects.select_for_update().get(pk=1)
        if value == "enforce" and row.mode != "enforce":
            result = gate()
            if not result["ok"]:
                raise GateClosed(result)
        return _store_mode(value, by=by)


def write_policy():
    """``(mode, legacy_accept)`` for one HA write, read after its marker is
    durable and under a shared lock on the mode row: it waits for a
    :func:`set_mode` in progress, so it never acts on a mode that changed
    between the gate's check and the store."""
    from django.db import connection

    from .models import HaPolicyState

    HaPolicyState.objects.get_or_create(pk=1)
    if connection.vendor != "postgresql":
        row = state()
    else:
        with transaction.atomic(), connection.cursor() as cur:
            cur.execute(f"SELECT mode, legacy_accept FROM {HaPolicyState._meta.db_table} "
                        "WHERE id = 1 FOR SHARE")
            got = cur.fetchone()
        row = HaPolicyState(pk=1, mode=got[0], legacy_accept=got[1]) if got else state()
    value = row.mode if row.mode in MODES else DEFAULT_MODE
    return value, bool(row.legacy_accept)


def _store_mode(value, *, by=""):
    from .models import AuditEntry, HaPolicyState

    row, _ = HaPolicyState.objects.get_or_create(pk=1)
    before = row.mode
    if before != value or row.changed_at is None:
        # Only a real change starts a new window (the gate's evidence is
        # bound to it): setting the same mode again doesn't.
        row.mode, row.changed_by, row.changed_at = value, by, timezone.now()
        if value == "log" and (before != "log" or row.log_since is None):
            row.log_since = row.changed_at
        row.save()
    elif value == "log" and row.log_since is None:
        row.log_since = timezone.now()
        row.save(update_fields=["log_since"])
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
    if install.ha_generation and generation is not None and generation != install.ha_generation:
        # Access belongs to exactly one token generation (the container the
        # supervisor confirmed), never to both sides of a swap.
        raise ScopeError("not_ready", f"{install.app_id}'s Home Assistant access belongs to its "
                         "other version")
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
    """``(nested, peers)``: the entities ``eid`` passes a call on to through
    its ``entity_id`` attribute (groups, scenes), and its speaker-group peers
    (``group_members``). Empty for a plain entity. Raises ScopeError
    (``indirect_target``) when that can't be known."""
    st = reader.state(eid)
    if not isinstance(st, dict):
        raise ScopeError("indirect_target", f"{eid}'s state can't be read", eid)
    attrs = st.get("attributes") if isinstance(st.get("attributes"), dict) else {}
    platform = reader.platform(eid)
    if platform in OPAQUE_PLATFORMS:
        raise ScopeError("indirect_target", f"{eid} passes calls on to entities the hub can't see", eid)
    listed = attrs.get("entity_id")
    members, peers = [], []
    if eid.startswith("scene.") and (not isinstance(listed, list) or not listed):
        # A scene that doesn't list what it sets can't be checked (and an
        # empty list would hash like "changes nothing").
        raise ScopeError("indirect_target", f"{eid} doesn't say what it changes", eid)
    if listed is not None:
        if not isinstance(listed, list) or not all(isinstance(m, str) and ha_scope._ENTITY_RE.fullmatch(m)
                                                   for m in listed):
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
            if not isinstance(grouped, list) or not all(
                    isinstance(m, str) and m.startswith("media_player.") and ha_scope._ENTITY_RE.fullmatch(m)
                    for m in grouped):
                raise ScopeError("indirect_target", f"{eid}'s speaker group can't be read", eid)
            peers += [m for m in grouped if m != eid]
    return members, peers


MAX_PEERS = 32


def reach(reader, eid):
    """Every entity a call on ``eid`` changes besides ``eid``, expanded
    through groups and scenes (``entity_id`` members: depth <= 4, a loop is
    refused) and speaker groups. Speaker grouping is symmetric (each speaker
    lists the others and itself), so peers are a set closed over, not a
    path: their own nested members are still walked with the loop check."""
    out = set()
    peers_seen = set()

    def walk(node, depth, path):
        nested, peers = _members(reader, node)
        for m in peers:
            if m in peers_seen or m == eid:
                continue
            peers_seen.add(m)
            if len(peers_seen) > MAX_PEERS:
                raise ScopeError("indirect_target", f"{eid}'s speaker group is too big to check", m)
            out.add(m)
            walk(m, depth, {m})
        for m in nested:
            if m in path:
                raise ScopeError("indirect_target", f"{eid}'s members loop back on themselves", m)
            if depth >= MAX_DEPTH:
                raise ScopeError("indirect_target", f"{eid}'s members nest too deep to check", m)
            out.add(m)
            walk(m, depth + 1, path | {m})

    peers_seen.add(eid)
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
_gaps = {}  # app_id -> writes whose counts weren't stored yet (this process)
_pruned = {"day": None}
KEEP_DAYS = 60  # HaShadowCount rows older than this are deleted


def _gap_file():
    from . import catalog

    try:
        return Path(catalog.cache_dir()) / "ha_telemetry_gaps.json"
    except Exception:
        return None


def _read_gap_file():
    path = _gap_file()
    if path is None or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except Exception:
        # Unreadable: treat it as a gap of its own, so the gate stays shut.
        return {"(unreadable)": 1}
    return {k: int(v) for k, v in data.items() if isinstance(k, str) and isinstance(v, int) and v > 0} \
        if isinstance(data, dict) else {"(unreadable)": 1}


def _write_gap_file(data):
    path = _gap_file()
    if path is None:
        raise OSError("no cache dir for the telemetry gap file")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(path)


def _save_gaps_at_exit():
    with _lock:
        pending = {k: v for k, v in _gaps.items() if v}
    if not pending:
        return
    try:
        old = _read_gap_file()
        for k, v in pending.items():
            old[k] = old.get(k, 0) + v
        _write_gap_file(old)
        with _lock:
            for k, v in pending.items():
                _gaps[k] = _gaps.get(k, 0) - v
    except Exception:
        log.warning("HA telemetry: %s unrecorded writes lost at exit", sum(pending.values()))


atexit.register(_save_gaps_at_exit)


# Durable per-call markers: written before an HA write call is attempted,
# deleted once its count is committed. A process that dies in between (or
# a count that failed) leaves one behind, so a lost write is seen even if
# the app never calls again. A clean restart leaves none.
MARKER_STALE_S = 120


class Marker:
    __slots__ = ("app_id", "path", "done")

    def __init__(self, app_id, path):
        self.app_id, self.path, self.done = app_id, path, False


def _marker_dir():
    from . import catalog

    return Path(catalog.cache_dir()) / "ha_telemetry"


def begin(install):
    """A durable marker for one HA write call by ``install`` (None if it
    can't be written: a count that then fails is kept in memory)."""
    import uuid

    try:
        d = _marker_dir()
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"{install.app_id}.{uuid.uuid4().hex}.pending"
        with open(path, "w") as f:
            f.write(str(time.time()))
            f.flush()
            os.fsync(f.fileno())
        return Marker(install.app_id, path)
    except Exception:
        log.warning("HA telemetry: no durable marker for %s", install.app_id)
        return None


def finish(marker, ok=True):
    """Clear ``marker`` (its count is stored, or no write was made), or keep
    it as a lost count (``ok`` False). Idempotent."""
    if marker is None or marker.done:
        return
    marker.done = True
    try:
        if ok:
            marker.path.unlink(missing_ok=True)
        else:
            marker.path.rename(marker.path.with_suffix(".failed"))
    except Exception:
        log.warning("HA telemetry: marker for %s not %s", marker.app_id, "cleared" if ok else "kept")
        if not ok:
            with _lock:
                _gaps[marker.app_id] = _gaps.get(marker.app_id, 0) + 1


def _lost_markers(app_id=None, exclude=None):
    """``{app_id: [path, ...]}`` of markers that stand for a lost count: a
    failed one, or one left by a call that never finished (stale)."""
    out = {}
    try:
        d = _marker_dir()
        if not d.is_dir():
            return out
        now = time.time()
        for path in d.iterdir():
            name = path.name
            if path == exclude or not (name.endswith(".pending") or name.endswith(".failed")):
                continue
            marker_app = name.split(".", 1)[0]
            if app_id is not None and marker_app != app_id:
                continue
            if name.endswith(".pending"):
                try:
                    if now - path.stat().st_mtime < MARKER_STALE_S:
                        continue  # a call still running
                except FileNotFoundError:
                    continue
            out.setdefault(marker_app, []).append(path)
    except Exception:
        return {"(unreadable)": [None]}
    return out


def in_flight():
    """``{app_id: n}`` HA write calls running now (a marker younger than
    :data:`MARKER_STALE_S`): each is unaccounted for until its count is
    stored, so the hub doesn't switch to Block meanwhile."""
    out = {}
    try:
        d = _marker_dir()
        if not d.is_dir():
            return out
        now = time.time()
        for path in d.iterdir():
            if not path.name.endswith(".pending"):
                continue
            try:
                if now - path.stat().st_mtime >= MARKER_STALE_S:
                    continue  # a lost one: pending_gaps() has it
            except FileNotFoundError:
                continue
            marker_app = path.name.split(".", 1)[0]
            out[marker_app] = out.get(marker_app, 0) + 1
    except Exception:
        return {"(unreadable)": 1}
    return out


def pending_gaps():
    """``{app_id: n}`` writes whose counts are lost or not stored yet: this
    process's (memory), the ones saved at an earlier exit, and the durable
    markers of calls that never finished or whose count failed."""
    with _lock:
        out = {k: v for k, v in _gaps.items() if v}
    for k, v in _read_gap_file().items():
        out[k] = out.get(k, 0) + v
    for k, paths in _lost_markers().items():
        out[k] = out.get(k, 0) + len(paths)
    return out


def hub_zone():
    """The zone the gate counts days in (the hub's location; UTC without one).
    Every day boundary of the gate, and the time it opens, use this one."""
    from zoneinfo import ZoneInfo

    from . import services

    try:
        return ZoneInfo(services.time_zone())
    except Exception:
        return datetime.timezone.utc


def today():
    """The day where the hub is (its location's time zone)."""
    return timezone.now().astimezone(hub_zone()).date()


def gate_opens_at(clean_since):
    """When :func:`gate` stops saying ``too_new`` for a clean run that began
    on day ``clean_since``: midnight (hub time) starting day
    ``clean_since + GATE_DAYS``, as an aware datetime."""
    day = clean_since + datetime.timedelta(days=GATE_DAYS)
    return datetime.datetime.combine(day, datetime.time(), tzinfo=hub_zone())


def log_since():
    """When the hub entered log mode (its current stay in it), or None in
    any other mode. A hub in log mode that has no time yet (the default
    mode, never set) starts its window now, once."""
    from .models import HaPolicyState

    if mode() != "log":
        return None
    row = state()
    if row.log_since is not None:
        return row.log_since
    now = timezone.now()
    with transaction.atomic():
        row, _ = HaPolicyState.objects.select_for_update().get_or_create(pk=1)
        if row.log_since is None:
            row.log_since = now
            row.save(update_fields=["log_since"])
    return row.log_since


def _local_day(when):
    return when.astimezone(hub_zone()).date()


def log_window():
    """When the hub's current log window started ("" in any other mode):
    coverage counts only within it. Changing any other setting (legacy
    acceptance) doesn't move it."""
    since = log_since()
    return since.isoformat() if since is not None else ""


def revision(install):
    """A short id of what ``install``'s gate evidence is about: this install
    (a reinstall is another row), this install attempt and image (a
    same-version replacement is another attempt), its version and HA
    approval (grants, picks, scene approvals) and the hub's log window.
    Coverage counts only under the current one."""
    from .models import HaSceneApproval, HaTargetPick

    picks_ = sorted(HaTargetPick.objects.filter(install=install).values_list("instance", "cap", "target"))
    scenes = sorted(HaSceneApproval.objects.filter(install=install).values_list("instance", "scene",
                                                                                "members_hash"))
    # Both builds: the one the HA access is bound to (``ha_image``: it moves
    # as soon as the hub adopts a rebuild) and the one the manifest was
    # fetched from (``manifest_image``: it moves only on the next refresh).
    # Either changing is new code: earlier coverage doesn't speak for it.
    raw = json.dumps([install.pk, str(getattr(install, "install_attempt", "") or ""),
                      getattr(install, "manifest_image", "") or "", getattr(install, "ha_image", "") or "",
                      install.version or "",
                      current_grants(install), picks_, scenes, log_window()], default=list)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _count(app_id, kind, *, rev="", calls=1, would_refuse=0, eval_errors=0, gaps=0):
    from .models import HaShadowCount

    key = {"app_id": app_id, "day": today(), "policy_version": POLICY_VERSION, "kind": kind[:64],
           "revision": rev}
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


def _prune():
    from .models import HaShadowCount

    day = today()
    if _pruned["day"] == day:
        return
    HaShadowCount.objects.filter(day__lt=day - datetime.timedelta(days=KEEP_DAYS)).delete()
    _pruned["day"] = day


def record(install, *, kind, instance, domain, service, targets=(), would_refuse=False, reason="",
           eval_error=False, path=None, migration=None, ok=None, marker=None):
    """Count one HA write call by ``install``. Never raises: a telemetry
    failure is kept as a gap (its durable ``marker`` kept, else in memory,
    saved to a file at exit) and never touches the call; a gap is cleared
    only once the count that carries it is stored. ``path`` counts as
    exercised only when the app's manifest declares it, the call succeeded
    (``ok``) and the hub is in log mode (the gate's window).

    Only validated metadata is stored: a domain, service, target or reason
    the app sent that isn't a well-formed id (or a known reason) is kept
    as ``INVALID``, never as given."""
    app_id = install.app_id
    domain, service = clean_id(domain), clean_id(service)
    targets = tuple(t for t in targets or () if isinstance(t, str) and ha_scope._ENTITY_RE.fullmatch(t))
    reason = reason if reason in ha_scope.REASONS or reason == "" else INVALID
    with _lock:
        mine = _gaps.pop(app_id, 0)
    saved = 0
    lost = []
    try:
        saved = _read_gap_file().get(app_id, 0)
        lost = _lost_markers(app_id, exclude=marker.path if marker else None).get(app_id, [])
        rev = revision(install)
        in_log = mode() == "log"
        with transaction.atomic():
            _count(app_id, kind, rev=rev, would_refuse=int(would_refuse), eval_errors=int(eval_error),
                   gaps=mine + saved + len(lost))
            if migration is not None:
                _count(app_id, "migration", rev=rev, would_refuse=int(migration))
            if isinstance(path, str) and path:
                if path not in _paths(install):
                    log.info("%s: HA call tagged with an undeclared path (not counted)", app_id)
                elif ok is True and in_log:
                    _count(app_id, f"path:{path[:59]}", rev=rev)
            for t in targets or (f"{domain}.{service}",):
                _use(app_id, instance, domain, service, t, would_refuse, reason)
    except Exception:
        log.exception("HA telemetry for %s failed", app_id)
        if marker is not None and not marker.done:
            finish(marker, ok=False)
            with _lock:
                _gaps[app_id] = _gaps.get(app_id, 0) + mine
        else:
            with _lock:
                _gaps[app_id] = _gaps.get(app_id, 0) + mine + 1
        return
    finish(marker, ok=True)
    for path_ in lost:
        # Counted: only now are the lost markers dropped.
        try:
            if path_ is not None:
                path_.unlink(missing_ok=True)
        except Exception:
            log.warning("HA telemetry: couldn't clear a counted marker of %s", app_id)
    if saved:
        # Stored: only now drop the saved gaps from the file (a failure here
        # counts them twice, never zero times).
        try:
            data = _read_gap_file()
            data.pop(app_id, None)
            _write_gap_file(data)
        except Exception:
            log.warning("HA telemetry: couldn't clear %s's saved gaps", app_id)
    try:
        _prune()
    except Exception:
        log.exception("HA telemetry: prune failed")


# --- the gate to Block -----------------------------------------------------------

def _writers():
    from .models import AppInstall

    return [i for i in AppInstall.objects.filter(enabled=True).order_by("app_id")
            if current_grants(i) or _calls(i.requested_permissions)]


def _paths(install):
    paths = (install.manifest or {}).get("ha_paths") if isinstance(install.manifest, dict) else None
    return [p for p in paths or () if isinstance(p, str)]


def _shadow_rows(since_day, now_day):
    from .models import HaShadowCount

    return list(HaShadowCount.objects.filter(policy_version=POLICY_VERSION, day__gte=since_day,
                                             day__lte=now_day))


def gate(day=None):
    """Whether this hub may be set to Block.

    * The hub is in log mode, and :data:`GATE_DAYS` complete local days have
      passed since it entered it (the day it entered doesn't count) and
      since the last day with a would-be refusal, evaluation error or
      telemetry gap under the current policy version (today included: a
      refusal today restarts the count from tomorrow). A bad day only
      restarts the clock: seven clean days after it open the gate again,
      however long its row is kept.
    * No write is unaccounted for: no telemetry gap (stored, in memory,
      saved at an exit, or a durable marker left by a lost call) and no
      call running now (a marker younger than :data:`MARKER_STALE_S`).
    * Every app that writes to HA was seen calling, on each path it
      declares, under its current version, build and approval within this
      log window, or the admin waived exactly the piece not seen (bound to
      that same revision). A waiver covers nothing else.
    * No app still on a legacy grant.

    Returns ``{"ok", "days", "log_since", "clean_since", "problems", "apps"}``."""
    from .models import HaGateWaiver

    now_day = day or today()
    end = now_day - datetime.timedelta(days=1)
    problems = []
    # The markers first, then the counts. A write's count is committed
    # before its marker goes (record), so a call that finishes while this
    # runs is either still marked here (in_flight) or already in the counts
    # read below; never neither, as when the counts were read first and a
    # refusal committed and dropped its marker in between.
    running = in_flight()
    gaps = pending_gaps()
    since = log_since()
    if since is None:
        problems.append({"kind": "not_logging"})
        since_day = now_day
    else:
        since_day = _local_day(since)
    rows = _shadow_rows(since_day, now_day)
    bad_days = sorted({r.day for r in rows if (r.would_refuse or r.eval_errors or r.telemetry_gaps)
                       and not r.kind.startswith("path:") and r.kind != "migration"})
    clean_start = since_day + datetime.timedelta(days=1)
    if bad_days:
        clean_start = max(clean_start, bad_days[-1] + datetime.timedelta(days=1))
    if since is not None and (end - clean_start).days + 1 < GATE_DAYS:
        if bad_days:
            # The clock restarted after a bad day that is still inside the
            # wait; once GATE_DAYS clean days follow it, it no longer counts.
            problems.append({"kind": "refusals", "last": bad_days[-1].isoformat()})
        problems.append({"kind": "too_new", "since": clean_start.isoformat()})
    if gaps:
        problems.append({"kind": "telemetry_gap", "apps": sorted(gaps)})
    if running:
        problems.append({"kind": "in_flight", "apps": sorted(running)})
    waivers = {}
    for w in HaGateWaiver.objects.all():
        waivers[(w.app_id, w.path, w.revision)] = w
    apps = []
    for install in _writers():
        rev = revision(install)
        mine = [r for r in rows if r.app_id == install.app_id and r.revision == rev]
        calls = sum(r.calls for r in mine if not r.kind.startswith("path:") and r.kind != "migration")
        seen = {r.kind[5:] for r in mine if r.kind.startswith("path:") and r.calls}
        declared = _paths(install)
        no_calls = waivers.get((install.app_id, "", rev))
        path_waivers = {p: waivers[(install.app_id, p, rev)] for p in declared
                        if (install.app_id, p, rev) in waivers}
        missing = [p for p in declared if p not in seen and p not in path_waivers]
        legacy = bool(has_legacy(current_grants(install)))
        covered = (calls > 0 or no_calls is not None) and not missing
        used = [w for w in (no_calls, *path_waivers.values()) if w is not None]
        first = min(used, key=lambda w: w.at) if used else None
        apps.append({"app_id": install.app_id, "calls": calls, "missing_paths": missing,
                     "legacy": legacy, "waived": bool(used),
                     "waived_paths": sorted(path_waivers) + ([""] if no_calls else []),
                     "waived_by": first.by if first else "", "waived_at": first.at if first else None,
                     "covered": covered, "gaps": gaps.get(install.app_id, 0)})
        if not covered:
            problems.append({"kind": "unexercised", "app_id": install.app_id})
        if legacy:
            problems.append({"kind": "legacy", "app_id": install.app_id})
    clean_since = None if (gaps or since is None) else clean_start
    return {"ok": not problems, "days": GATE_DAYS, "log_since": since, "clean_since": clean_since,
            "last_bad_day": bad_days[-1] if bad_days else None, "problems": problems, "apps": apps}


def waive(app_id, *, by="", paths=None):
    """The admin's "Block anyway" for ``app_id``: waives the coverage the gate
    hasn't seen under its current revision (``paths``: just these pieces;
    "" is "not seen calling at all"). Nothing else is waived."""
    from .models import AppInstall, AuditEntry, HaGateWaiver

    install = AppInstall.objects.filter(app_id=app_id).first()
    if install is None:
        raise ValueError(f"no app {app_id}")
    rev = revision(install)
    if paths is None:
        entry = next((a for a in gate()["apps"] if a["app_id"] == app_id), None)
        paths = []
        if entry is not None:
            if not entry["calls"]:
                paths.append("")
            paths += entry["missing_paths"]
    declared = set(_paths(install))
    pieces = sorted({p for p in paths if p == "" or p in declared})
    for p in pieces:
        HaGateWaiver.objects.get_or_create(app_id=app_id, path=p, revision=rev, defaults={"by": by})
    AuditEntry.record(app_id, "ha.gate_waive", True, json.dumps({"by": by, "paths": pieces}))
    return pieces


def unwaive(app_id, *, by=""):
    from .models import AuditEntry, HaGateWaiver

    HaGateWaiver.objects.filter(app_id=app_id).delete()
    AuditEntry.record(app_id, "ha.gate_unwaive", True, json.dumps({"by": by}))


# --- seeds, picks and approvals ---------------------------------------------------

def seed_for(app_id, cap, slug=None):
    """The seeds of ``cap`` for ``app_id`` at ``slug`` (default: this hub's
    site), from that site's table only."""
    return tuple(t for t in site_seeds(slug).get(app_id, {}).get(cap, ()) if t not in NEVER_SEED)


def caps(perms):
    """``{(instance, cap): [grant, ...]}`` for the pick/approve grants in
    ``perms``: the same cap on two HA instances is two lists."""
    out = {}
    default = default_instance()
    for p in scoped(perms):
        g = ha_scope.parse_call_grant(p)
        if g is not None and g.cap and ha_scope.call_grant_problem(p) is None:
            out.setdefault((g.instance or default, g.cap), []).append(p)
    return out


def pick_key(key):
    """``(instance, cap)`` for a list's key: a tuple, ``"<instance>|<cap>"``
    (the Manage form's), or a bare cap (the hub's default instance)."""
    if isinstance(key, tuple) and len(key) == 2 and all(isinstance(k, str) for k in key):
        return key
    if isinstance(key, str):
        inst, sep, cap = key.partition("|")
        if sep:
            return inst, cap
        return default_instance(), key
    raise ValueError(f"bad list key {key!r}")


def seed_exists(install, cap, targets, instance):
    """The seeds of ``cap`` Home Assistant has, as a set; None when HA can't
    be read (try again later). Entities are looked up as states; notify
    services (not entities) in HA's service list."""
    from bdh_sdk import ha

    if not targets:
        return set()
    if cap.startswith("pick:notify."):
        try:
            reply = ha.ws_commands({"type": "get_services"}, instance=instance)
            services_ = reply[0] if reply else None
        except Exception:
            log.exception("%s: couldn't read Home Assistant's services to seed %s", install.app_id, cap)
            return None
        names = services_.get("notify") if isinstance(services_, dict) else None
        if not isinstance(names, (dict, list)) or not names:
            return None
        return {t for t in targets if t.split(".", 1)[1] in names}
    try:
        found = ha.get_entity_states(list(targets), instance=instance) or {}
    except Exception:
        log.exception("%s: couldn't read Home Assistant to seed %s", install.app_id, cap)
        return None
    if not found:  # HA down looks the same as "none of them exist": wait
        return None
    return {t for t in targets if t in found}


def apply_seeds(install, exists_for):
    """Propose the reviewed seeds for ``install``'s requested caps, once per
    cap ever (a cap seeded before is never seeded again, so a removed pick
    isn't brought back). ``exists_for(cap, targets, instance)`` returns the
    ones HA has (None: can't tell yet, so that cap waits). The others are
    kept on the state row for Manage.

    A proposal never authorizes anything: it is shown on Manage ("Chosen for
    you") and only Save makes it the app's picks."""
    from .models import HaPickState

    requested = scoped(install.requested_permissions)
    for (inst, cap), grants in caps(requested).items():
        if HaPickState.objects.filter(install=install, instance=inst, cap=cap).exists():
            continue
        # Only what exists on the instance the cap names is proposed.
        seed = seed_for(install.app_id, cap)
        pattern = cap[5:] if cap.startswith("pick:") else "scene.*"
        seed = [s for s in seed if fnmatchcase(s, pattern)]
        found = exists_for(cap, seed, inst) if seed else set()
        if found is None:
            continue
        HaPickState.objects.get_or_create(install=install, instance=inst, cap=cap, defaults={
            "seeded_from": "plan" if seed else "", "proposed": [s for s in seed if s in found],
            "missing": [s for s in seed if s not in found]})


def proposal(install, cap, instance=None):
    """The seeded list for ``cap`` on ``instance`` (default: the hub's own)
    waiting for the admin's Save ([] once saved)."""
    from .models import HaPickState

    st = HaPickState.objects.filter(install=install, instance=instance or default_instance(), cap=cap).first()
    if st is None or st.confirmed_at is not None:
        return []
    return list(st.proposed or ())


def reapprove_keys(values):
    """``{(instance, scene), ...}`` from Save's ``reapprove``: pairs, or
    ``"instance|scene"`` strings. A bare scene id names no instance and is
    ignored: reapproving one scene never touches a same-named scene on
    another instance."""
    out = set()
    for v in values or ():
        if isinstance(v, (tuple, list)) and len(v) == 2:
            inst, scene = v
        elif isinstance(v, str) and "|" in v:
            inst, scene = v.split("|", 1)
        else:
            continue
        if isinstance(inst, str) and isinstance(scene, str) and ha_scope._ENTITY_RE.fullmatch(scene):
            out.add((inst, scene))
    return out


class SceneChanged(Exception):
    """A scene to approve reaches something other than what the admin was
    shown (``scenes``: ``[(instance, scene)]``). Nothing was saved."""

    def __init__(self, scenes):
        self.scenes = sorted(scenes)
        super().__init__("changed since it was shown: " + ", ".join(f"{i}|{s}" for i, s in self.scenes))


def scene_seen(values):
    """``{(instance, scene): hash}`` from the form's ``scene_hash`` values
    (``"instance|scene=hash"``): what each scene reached when the admin
    was shown it. Anything else is ignored."""
    out = {}
    for v in values or ():
        if isinstance(v, (tuple, list)) and len(v) == 2:
            key, digest = v
        elif isinstance(v, str) and "=" in v:
            key, digest = v.rsplit("=", 1)
        else:
            continue
        for k in reapprove_keys([key]):
            out[k] = digest
    return out


def _check_seen(inst, scene, digest, seen):
    """``seen`` None: no admin form (CLI, tests); otherwise the approval
    stores ``digest`` only if it is the reach the admin was shown. A scene
    the form didn't show (none in ``seen``) isn't approved at all."""
    return seen is None or seen.get((inst, scene)) == digest


def _approve_scenes(install, inst, scenes, *, by, reader_for, reapprove, seen=None):
    """Hash the scenes to approve. A scene already approved keeps its stored
    hash, unless ``(inst, scene)`` is in ``reapprove`` (then it gets the
    current one). A scene whose reach can't be checked is refused (ScopeError).
    With ``seen`` (an admin's form), a hash is stored only when it is the one
    shown; otherwise SceneChanged, and nothing is stored."""
    from .models import HaSceneApproval

    have = {a.scene: a for a in HaSceneApproval.objects.filter(install=install, instance=inst)}
    out, changed = {}, []
    for s in scenes:
        if s in have and (inst, s) not in reapprove:
            continue
        if seen is not None and (inst, s) not in seen:
            continue  # not shown with what it changes: stays awaiting approval
        out[s] = scene_reach(inst, s) if reader_for is None else reader_for(inst, s)
        if not _check_seen(inst, s, out[s][1], seen):
            changed.append((inst, s))
    if changed:
        raise SceneChanged(changed)
    return out


def picks_confirmed(install, cap, instance=None):
    from .models import HaPickState

    return HaPickState.objects.filter(install=install, instance=instance or default_instance(), cap=cap,
                                      confirmed_at__isnull=False).exists()


def save_picks(install, cap, targets, *, instance=None, by="", reader_for=None, reapprove=(), seen=None):
    """The admin's picks for ``cap`` (replacing the old ones), confirmed. A
    new scene is stored with the hash of what it reaches now; one approved
    before keeps its hash unless listed in ``reapprove``. Every target must
    fit the cap's glob; heating-risk entities may be picked (with the warning)."""
    from .models import AuditEntry, HaPickState, HaSceneApproval, HaTargetPick

    inst = instance or default_instance()
    grants = caps(scoped(install.requested_permissions)).get((inst, cap))
    if not grants:
        raise ValueError(f"{install.app_id} doesn't ask for {cap} on {inst}")
    pattern = cap[5:] if cap.startswith("pick:") else "scene.*"
    targets = sorted(set(targets))
    for t in targets:
        if not isinstance(t, str) or not fnmatchcase(t, pattern) or not ha_scope._ENTITY_RE.fullmatch(t):
            raise ValueError(f"{t!r} isn't a {pattern} entity")
    hashes = {}
    if cap == "approve:scene":
        hashes = _approve_scenes(install, inst, targets, by=by, reader_for=reader_for,
                                 reapprove=reapprove_keys(reapprove), seen=seen)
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
        st, _ = HaPickState.objects.get_or_create(install=install, instance=inst, cap=cap)
        st.confirmed_at, st.confirmed_by = timezone.now(), by
        st.save(update_fields=["confirmed_at", "confirmed_by"])
    AuditEntry.record(install.app_id, "ha.picks", True, json.dumps(
        {"instance": inst, "cap": cap, "added": sorted(set(targets) - before), "removed": sorted(before - set(targets)),
         "reapproved": sorted(s for (i, s) in reapprove_keys(reapprove) if i == inst and s in hashes),
         "by": by})[:500])


def store_exact_scenes(install, perms, *, by="", reader_for=None, reapprove=(), seen=None, skip_changed=False):
    """Hash the scenes named by exact ``scene.turn_on@scene.x`` grants in
    ``perms`` that have no approval yet (or are listed in ``reapprove``).
    With ``seen`` (an admin's form), only the reach the admin was shown is
    stored: any other raises SceneChanged before anything is written, or,
    with ``skip_changed`` (the install screen), that scene stays unapproved
    (it can't run until Manage's Save). Returns the scenes stored."""
    from .models import HaSceneApproval

    reapprove = reapprove_keys(reapprove)
    todo, changed = [], []
    for p in scoped(perms):
        g = ha_scope.parse_call_grant(p)
        if g and g.kind == "exact" and g.domain == "scene":
            inst = g.instance or default_instance()
            exists = HaSceneApproval.objects.filter(install=install, instance=inst, scene=g.target).exists()
            if exists and (inst, g.target) not in reapprove:
                continue
            if seen is not None and (inst, g.target) not in seen:
                continue  # not shown with what it changes: stays awaiting approval
            try:
                members, digest = scene_reach(inst, g.target) if reader_for is None else reader_for(inst, g.target)
            except Exception:
                if skip_changed:
                    continue
                raise
            if not _check_seen(inst, g.target, digest, seen):
                changed.append((inst, g.target))
                continue
            todo.append((inst, g.target, members, digest))
    if changed and not skip_changed:
        raise SceneChanged(changed)
    for inst, scene, members, digest in todo:
        HaSceneApproval.objects.update_or_create(
            install=install, instance=inst, scene=scene,
            defaults={"members_hash": digest, "members": members, "approved_by": by})
    return [(inst, scene) for inst, scene, _m, _d in todo]


def changed_scenes(install, reader_for=None):
    """Approved scenes whose reach differs from the stored hash now (or
    can't be read): ``[(instance, scene)]``, for Manage's "changed" note."""
    from .models import HaSceneApproval

    out = []
    for a in HaSceneApproval.objects.filter(install=install):
        try:
            _, digest = scene_reach(a.instance, a.scene) if reader_for is None else reader_for(a.instance, a.scene)
        except Exception:
            digest = None
        if digest != a.members_hash:
            out.append((a.instance, a.scene))
    return out


def controls(install, entity_id, instance, generation=None, running=True):
    """Whether the calling token (``generation``'s, on ``instance``) may read
    or aim some write at ``entity_id``, so a refusal may name it. Judged on
    what that token has in force now: the install's effective grants (granted
    and still asked for) for reads, and for writes the ha.call grants for
    that generation (grants_for_call) on ``instance`` only, exact ones
    included, and picks only under a pick/approve grant still in force.
    ``running`` False (the hub can't confirm the build that runs is the one
    approved, services.ha_access_now): no write grant counts."""
    from . import grants as g

    if g.can_read(install.grants, entity_id):
        return True
    if not running:
        return False
    try:
        calls = grants_for_call(install, generation)
    except ScopeError:
        return False  # this token has no HA access now
    default = default_instance()
    live_caps = set()
    for p in calls:
        gr = ha_scope.parse_call_grant(p)
        if gr is None or ha_scope.call_grant_problem(p) is not None:
            continue
        if (gr.instance or default) != instance:
            continue
        if gr.kind == "exact" and gr.target == entity_id:
            return True
        if gr.cap:
            live_caps.add(gr.cap)
    return any(entity_id in ts for (inst, cap), ts in picks(install).items()
               if inst == instance and cap in live_caps)


def confirmed(install):
    """Whether the admin has saved this install's scoped list (no legacy held
    and every requested scoped string granted)."""
    want = set(scoped(install.requested_permissions))
    return not install.ha_held and want <= set(install.granted_permissions or ())


def allowed_targets(install, domain, service, instance, generation=None, running=True):
    """``ha.targets``: what ``domain.service`` may reach on ``instance``
    (exact grants plus picks) for the calling token (``generation``'s:
    grants_for_call, the same fence as a write), with friendly names
    looked up by the caller. None under a legacy grant the hub still runs
    (anything); [] for one it refuses, for a token with no access now, and
    for scoped access while the hub can't confirm the build that runs
    (``running`` False)."""
    try:
        grants = grants_for_call(install, generation)
    except ScopeError:
        return []
    default = default_instance()
    inst = None if instance == default else instance
    try:
        how = ha_scope.governing(grants, domain, service, instance=inst, default=default)
    except ScopeError:
        return []
    if how == "legacy":
        return None if (mode() != "enforce" and legacy_accept()) else []
    if how != "scoped" or not running:
        return []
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
