"""The hub's speakers: found on the LAN and in Home Assistant, kept in :class:`Speaker` rows.

Sonos rooms come from :mod:`.sonos` (``sonos:<uid>``). Home Assistant adds
its Alexa speakers (``alexa:<instance>:<entity>``), any other media player
that can announce (``ha:<instance>:<entity>``), and for Sonos the HA entity
(its registry ``unique_id`` is the room's uid), which becomes the room's
``legacy_id`` and its fallback route. HA entities a native driver covers are
not listed twice.

Only this site's speakers are kept: Home Assistant's default (local)
instance alone is asked, and Sonos only from the households local HA knows
(:func:`sonos.topology`). Rows another HA instance or another household
left behind are pruned. A Sonos is listed only while the local household's
live topology has it: HA entities pick the household (available ones only)
and give rooms their legacy ids, but never add a player. One the topology
hasn't had for :data:`GRACE` (or ever) is pruned; until then it's offline. Satellites, subs and stereo-pair secondaries are
not rooms: their ids (and HA entities) become ``aliases`` of the room they
play in, so a pick saved with one of them plays on that room.

Wall screens (``display:<public_id>``, #597) are made here from the enrolled
``wallscreens.WallScreen`` rows (:class:`ScreenRow`), never stored as :class:`Speaker`
rows; their switch is ``ScreenSpeakerSetting``. A screen is online while a page of it
holds a speaker-eligible socket (:mod:`hub.screen_speakers`). Container apps that can
make a screen speak through an alert don't get screens (:func:`screens_allowed`).

A speaker the admin switched off (``enabled``) is left out of the listings
and :func:`plan <hub_settings.speakers.plan>` answers ``unsupported`` for it
(and for its aliases); refreshes never switch it back on.

Apps get native ids from ``list_speakers``; legacy ids and aliases are
still accepted wherever an id is (:func:`resolve`). Saved app settings that
pick speakers (:func:`speaker_settings`) are switched to native ids once per
process after the first refresh that finds speakers (:func:`native_settings`).

Refreshed at most every :data:`TTL` seconds when asked for, sooner when an
id isn't known; a source that doesn't answer leaves its rows as they were,
so ids saved by apps keep resolving while HA or the LAN is down.
Announcements (:func:`resolve`) refresh in the background and wait at most
:data:`REQUEST_WAIT` seconds for it: a slow refresh, or one already running,
leaves them the saved rows.
"""
import contextvars
import logging
import threading
import time
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from . import loop, sonos

log = logging.getLogger(__name__)

TTL = 300
UNKNOWN_TTL = 30
REQUEST_WAIT = 10
GRACE = timedelta(days=7)
SONOS_DRIVER, ALEXA_DRIVER, HA_DRIVER = "sonos", "ha_alexa", "ha_media"
TITLES = {"sonos": "Sonos", "alexa": "Alexa", "ha": "Home Assistant", "display": "Wall screen"}
DISPLAY = "display"
DISPLAY_PREFIX = "display:"
# Container apps checked not to speak through alerts: they get wall screens even holding the
# alerts grant, and the broker silences every sound their alerts could make (broker.rpc.alerts_push).
SCREEN_SPEAKER_APPS = frozenset({"smarthq", "announcements", "door_watch"})
# The container app calling (an `AppInstall`), set by the broker's speakers ops; None for the hub.
caller = contextvars.ContextVar("speakers_caller", default=None)
PLAY_MEDIA, MEDIA_ANNOUNCE = 512, 1048576
API_CAPS = ("audio", "duck", "text", "volume")
SPEAKER_CHOICES = "bdh_sdk.speakers.list_speakers"
# A container app's manifest only says a setting's choices are dynamic, not
# where they come from, so these speaker pickers are named here.
CONTAINER_SPEAKER_SETTINGS = frozenset({
    ("announcements", "speakers"), ("shuttle", "speakers"), ("smarthq", "speakers"), ("timers", "speakers"),
})

_lock = threading.Lock()
_refreshed = {"at": None}
_bg = {"thread": None}
_bg_lock = threading.Lock()
_settings_done = {"done": False}


def reset():
    with _lock:
        _refreshed["at"] = None
        _settings_done["done"] = False


def sonos_caps(audio_clip, ha_alias):
    audio = bool(audio_clip or ha_alias)
    return {"audio": audio, "duck": audio, "text": False, "volume": audio, "audio_clip": bool(audio_clip)}


ALEXA_CAPS = {"audio": False, "duck": False, "text": True, "volume": False}
HA_CAPS = {"audio": True, "duck": True, "text": False, "volume": False}


def refresh(force=False, max_age=TTL):
    """Update the rows from Sonos and Home Assistant unless done within ``max_age`` s."""
    with _lock:
        at = _refreshed["at"]
        if not force and at is not None and time.monotonic() - at < max_age:
            return
        _refreshed["at"] = time.monotonic()
        default, data = _local_ha()
        seen = _refresh_sonos(_local_uids(default, data))
        _refresh_ha(seen, default, data)
        _prune(default)


def _local_ha():
    """``(default instance id, (entity registry, states) or None when it didn't answer)``."""
    from bdh_sdk import ha

    from hub_settings import ha as hub_ha

    try:
        default = hub_ha.default_id()
    except Exception:  # noqa: BLE001 - no instances table yet
        return None, None
    if default is None:
        return None, None
    try:
        (entries,) = ha.ws_commands({"type": "config/entity_registry/list"}, instance=default)
        states = {s["entity_id"]: s for s in ha.get_all_states(instance=default)}
    except Exception as exc:  # noqa: BLE001 - HA down: keep the rows (and their aliases)
        log.info("speakers: Home Assistant %s unavailable: %s", default, exc)
        return default, None
    return default, (entries or (), states)


def _local_uids(default, data):
    """The Sonos uids this site's Home Assistant knows (as last seen, while it's down)."""
    from hub_settings.models import Speaker

    if data is not None:  # stale entities (e.g. another site's, left in HA) don't vote
        entries, states = data
        return {e.get("unique_id") for e in entries
                if e.get("platform") == "sonos" and e.get("unique_id")
                and (states.get(e.get("entity_id")) or {}).get("state", "unavailable") != "unavailable"}
    if default is None:
        return set()
    return {r.split(":", 1)[1] for r in Speaker.objects.filter(kind=Speaker.SONOS, ha_instance=str(default))
            .exclude(household="").values_list("native_id", flat=True)}


def _refresh_sonos(local_uids=()):
    """Native Sonos rooms; returns the uids that answered (None when Sonos didn't)."""
    from hub_settings.models import Speaker

    seeds = list(Speaker.objects.filter(kind=Speaker.SONOS).exclude(address="")
                 .order_by("-last_seen").values_list("address", flat=True))
    try:
        rooms = sonos.topology(seeds, local_uids=local_uids)
    except Exception:  # noqa: BLE001 - never let discovery break an announcement
        log.warning("speakers: Sonos topology failed", exc_info=True)
        rooms = None
    if not rooms:
        return None
    try:
        caps = loop.run(sonos.capabilities(rooms[0]["address"]), timeout=sonos.CONNECT_TIMEOUT + 8)
    except Exception as exc:  # noqa: BLE001 - keep what we knew
        log.info("speakers: couldn't read Sonos capabilities: %s", exc)
        caps = None
    now = timezone.now()
    seen, hidden = set(), {}
    for room in rooms:
        uid = room["uid"]
        seen.add(uid)
        row, _created = Speaker.objects.get_or_create(
            native_id=f"sonos:{uid}", defaults={"kind": Speaker.SONOS, "driver": SONOS_DRIVER, "name": room["name"]})
        clip = row.caps.get("audio_clip", True) if caps is None else sonos.AUDIO_CLIP in caps.get(uid, ())
        row.name, row.address, row.online, row.last_seen = room["name"], room["address"], True, now
        row.household = room.get("household") or row.household
        members = [f"sonos:{h}" for h in room.get("hidden", ())]
        hidden.update(dict.fromkeys(members, row))
        row.aliases = members + [a for a in row.aliases if not a.startswith("sonos:")]
        row.caps = sonos_caps(clip, row.ha_entity)
        row.save()
    for old in Speaker.objects.filter(native_id__in=list(hidden)):
        _fold(old, hidden[old.native_id])
    households = {r.get("household") for r in rooms} - {None, ""}
    if households:  # another site's household, from before the hub kept to its own
        Speaker.objects.filter(kind=Speaker.SONOS).exclude(household="").exclude(household__in=households).delete()
    gone = Speaker.objects.filter(kind=Speaker.SONOS).exclude(native_id__in=[f"sonos:{u}" for u in seen])
    # never in this site's topology, or not for a while: not a speaker here any more
    gone.filter(Q(address="") | Q(last_seen__isnull=True) | Q(last_seen__lt=now - GRACE)).delete()
    gone.update(online=False)
    return seen


def _fold(member, room):
    """``member`` (a satellite, sub or pair secondary) had a row of its own: its ids now mean ``room``."""
    room.aliases = list(dict.fromkeys(room.aliases + [i for i in (member.legacy_id,) if i]))
    room.save(update_fields=["aliases"])
    member.delete()


def _name(state, entry, eid):
    return ((state or {}).get("attributes", {}).get("friendly_name") or entry.get("name")
            or entry.get("original_name") or eid.split(".", 1)[1])


def _refresh_ha(native_seen, iid, data):
    """Rows from the default (local) Home Assistant instance's media players."""
    from hub_settings.models import Speaker

    if data is None:
        return
    entries, states = data
    now = timezone.now()
    rooms_of = {a: r for r in Speaker.objects.filter(kind=Speaker.SONOS) for a in r.aliases
                if a.startswith("sonos:")}
    listed = set()
    for e in entries:
        eid = e.get("entity_id") or ""
        if not eid.startswith("media_player.") or e.get("disabled_by"):
            continue
        state = states.get(eid)
        if state is None:
            continue
        available = state.get("state") != "unavailable"
        name = _name(state, e, eid)
        platform = e.get("platform")
        if platform == "sonos":
            uid = e.get("unique_id")
            if not uid:
                continue
            room = rooms_of.get(f"sonos:{uid}")
            if room is not None:  # a satellite/sub/pair secondary: its entity means the room
                if eid not in room.aliases:
                    room.aliases = room.aliases + [eid]
                    room.save(update_fields=["aliases"])
                continue
            row = Speaker.objects.filter(native_id=f"sonos:{uid}").first()
            if row is None:  # not in this site's topology: HA alone never adds a Sonos
                continue
            row.ha_instance, row.ha_entity, row.legacy_id = str(iid), eid, eid
            row.caps = sonos_caps(row.caps.get("audio_clip", bool(row.address)), eid)
            row.save()
            continue
        if platform == "alexa_media":
            kind, driver, caps = Speaker.ALEXA, ALEXA_DRIVER, ALEXA_CAPS
        else:
            features = (state.get("attributes") or {}).get("supported_features") or 0
            if not (int(features) & PLAY_MEDIA and int(features) & MEDIA_ANNOUNCE):
                continue
            kind, driver, caps = Speaker.HA, HA_DRIVER, HA_CAPS
        native_id = f"{kind}:{iid}:{eid}"
        listed.add(native_id)
        fields = {"kind": kind, "driver": driver, "name": name, "caps": dict(caps), "online": available,
                  "ha_instance": str(iid), "ha_entity": eid, "legacy_id": eid}
        if available:
            fields["last_seen"] = now
        Speaker.objects.update_or_create(native_id=native_id, defaults=fields)
    Speaker.objects.filter(ha_instance=str(iid), kind__in=[Speaker.ALEXA, Speaker.HA]).exclude(
        native_id__in=listed).update(online=False)


def _prune(default):
    """Drop what other Home Assistant instances added (another site's speakers)."""
    from hub_settings.models import Speaker

    if default is None:
        return
    others = Speaker.objects.exclude(ha_instance="").exclude(ha_instance=str(default))
    others.filter(kind__in=[Speaker.ALEXA, Speaker.HA]).delete()
    for row in others.filter(kind=Speaker.SONOS):
        if not row.address:  # never seen on this LAN
            row.delete()
            continue
        if row.legacy_id == row.ha_entity:
            row.legacy_id = None
        row.ha_instance, row.ha_entity = "", ""
        row.caps = sonos_caps(row.caps.get("audio_clip", True), None)
        row.save()


def _safe_refresh(**kwargs):
    try:
        refresh(**kwargs)
    except Exception:  # noqa: BLE001 - the saved rows still answer
        log.warning("speakers: refresh failed", exc_info=True)
    if not _settings_done["done"]:
        try:
            native_settings()
        except Exception:  # noqa: BLE001 - tried again after the next refresh
            log.warning("speakers: switching saved settings to native ids failed", exc_info=True)


def speaker_settings():
    """``{(app_id, key)}`` of the app settings that pick speakers."""
    from django.conf import settings

    out = set(CONTAINER_SPEAKER_SETTINGS)
    for spec in getattr(settings, "HUB_PLUGINS", ()):
        for s in getattr(spec, "settings", ()) or ():
            if getattr(s, "choices_from", "") == SPEAKER_CHOICES:
                out.add((spec.id, s.key))
    return out


def native_settings():
    """Switch saved speaker picks to native ids; returns how many settings changed.

    Ids the inventory doesn't know are kept. Does nothing (and is tried again
    later) until the inventory has speakers; after that, once per process.
    """
    from hub_settings.models import AppSetting, Speaker

    if not Speaker.objects.exists():
        return 0
    wanted = speaker_settings()
    rows = [r for r in AppSetting.objects.filter(key__in={k for _a, k in wanted})
            if (r.app_id, r.key) in wanted and r.value]
    picked = [r.value if isinstance(r.value, list) else [r.value] for r in rows]
    ids = list(dict.fromkeys(i for value in picked for i in value if isinstance(i, str)))
    found = _lookup(ids) if ids else {}
    changed = 0
    for row, value in zip(rows, picked):
        new = list(dict.fromkeys(found[i].native_id if isinstance(i, str) and found.get(i) else i
                                 for i in value))
        if not isinstance(row.value, list):
            new = new[0]
        if new != row.value:
            row.value = new
            row.save(update_fields=["value", "updated_at"])
            changed += 1
    _settings_done["done"] = True
    if changed:
        log.info("speakers: switched %d saved setting(s) to native speaker ids (%d checked)", changed, len(rows))
    return changed


def rows():
    """The speakers offered to the caller (the admin's enabled ones, wall screens included when allowed)."""
    from hub_settings.models import Speaker

    _safe_refresh()
    out = list(Speaker.objects.filter(enabled=True))
    if screens_ok():
        out += [s for s in screen_rows() if s.enabled]
    return out


# --- wall screens (#597) ----------------------------------------------------------------

class ScreenRow:
    """A wall screen as a speaker: made from its ``WallScreen`` row, never saved (``pk`` is None)."""

    kind = DISPLAY
    driver = DISPLAY
    pk = None
    legacy_id = None
    address = ""
    ha_instance = ""
    ha_entity = ""
    household = ""
    caps = {"audio": True, "duck": False, "text": False, "volume": False}

    def __init__(self, public_id, name, enabled=True, online=False, reason="offline", version=""):
        self.public_id = public_id
        self.native_id = DISPLAY_PREFIX + public_id
        self.name = name
        self.enabled = enabled
        self.online = online
        # Why it can't play now (hub.screen_speakers.offline_reason), "" while online.
        self.reason = "" if online else reason
        self.version = version
        self.aliases = []

    def get_kind_display(self):
        return TITLES[DISPLAY]

    @property
    def needs_update(self):
        from hub import screen_speakers

        return self.reason in (screen_speakers.OLD_KIOSK, screen_speakers.OLD_KIOSK_UNKNOWN)


def _screen_row(screen, switches):
    from hub import screen_speakers

    online = screen_speakers.online(screen.public_id)
    reason = "" if online else screen_speakers.offline_reason(screen.public_id, screen.app_version)
    return ScreenRow(screen.public_id, screen.name, switches.get(screen.public_id, True), online, reason,
                     screen.app_version)


def screen_rows(public_ids=None):
    """Every enrolled wall screen (or those in ``public_ids``) as a :class:`ScreenRow`, switched off ones too."""
    from django.db import DatabaseError

    from hub_settings.models import ScreenSpeakerSetting
    from wallscreens.models import WallScreen

    try:
        screens = WallScreen.objects.all()
        if public_ids is not None:
            screens = screens.filter(public_id__in=list(public_ids))
        screens = list(screens)
        switches = dict(ScreenSpeakerSetting.objects.filter(public_id__in=[s.public_id for s in screens])
                        .values_list("public_id", "enabled"))
    except DatabaseError:  # wallscreens not migrated yet
        log.warning("speakers: couldn't read the wall screens", exc_info=True)
        return []
    return [_screen_row(s, switches) for s in screens]


def screens_allowed(install, grants=None):
    """Whether container app ``install`` may be offered wall screens: it can't make a screen speak through an
    alert (no ``alerts`` grant), or it is on :data:`SCREEN_SPEAKER_APPS`, whose alerts the broker silences.
    The one rule for the speakers ops, ``alerts.push`` and the Settings → Speech note."""
    from broker import grants as g

    if install is None:
        return True
    if grants is None:
        grants = install.grants
    return g.ALERTS not in grants or install.app_id in SCREEN_SPEAKER_APPS


def screens_ok():
    """Whether the current caller (:data:`caller`; None is the hub itself) gets wall screens."""
    return screens_allowed(caller.get())


def apps_without_screens():
    """The names of the installed apps that pick speakers but don't get wall screens, sorted."""
    from broker import grants as g
    from broker.models import AppInstall
    from broker.names import install_name

    out = []
    for install in AppInstall.objects.filter(enabled=True):
        grants = install.grants
        if g.SPEAKERS in grants and not screens_allowed(install, grants):
            out.append(install_name(install))
    return sorted(out, key=str.lower)


def name_label(row):
    """``"Name (Sonos)"``; a wall screen whose name already says "screen" is just its name."""
    if row.kind == DISPLAY and "screen" in row.name.lower():
        return row.name
    return f"{row.name} ({TITLES.get(row.kind, row.kind)})"


def label(row):
    out = name_label(row)
    return out if row.online else out + " - offline"


def screens_first(row):
    """The first part of every speaker list's sort key: wall screens come before every other speaker (#601).
    ``pairs``, ``devices`` and Settings → Speech all sort by it, then by their own order."""
    return 0 if row.kind == DISPLAY else 1


def pairs():
    """``[(native id, "Name (Sonos)")]``, wall screens first, then by label, for ``list_speakers``."""
    return [(r.native_id, label(r)) for r in sorted(rows(), key=lambda r: (screens_first(r), label(r).lower()))]


def device(row):
    return {"id": row.native_id, "legacy_id": row.legacy_id, "name": row.name, "kind": row.kind,
            "caps": {k: bool(row.caps.get(k)) for k in API_CAPS}, "online": row.online}


def devices():
    return [device(r) for r in sorted(rows(), key=lambda r: (screens_first(r), r.name.lower(), r.native_id))]


def _lookup(ids):
    from hub_settings.models import Speaker

    found = {}
    screen_ids = [i for i in ids if i.startswith(DISPLAY_PREFIX)]
    if screen_ids:
        for row in screen_rows([i[len(DISPLAY_PREFIX):] for i in screen_ids]):
            found[row.native_id] = row
    ids_left = [i for i in ids if not i.startswith(DISPLAY_PREFIX)]
    if not ids_left:
        return {i: found.get(i) for i in ids}
    query = Q(native_id__in=ids_left) | Q(legacy_id__in=ids_left)
    for i in ids_left:
        query |= Q(aliases__contains=[i])
    matched = list(Speaker.objects.filter(query).order_by("id"))
    for row in matched:
        found.setdefault(row.native_id, row)
        if row.legacy_id:
            found.setdefault(row.legacy_id, row)
    for row in matched:  # a room's own ids win over another's alias
        for alias in row.aliases:
            found.setdefault(alias, row)
    return {i: found.get(i) for i in ids}


def _due(max_age):
    at = _refreshed["at"]
    return at is None or time.monotonic() - at >= max_age


def _background(max_age):
    from django.db import close_old_connections

    try:
        _safe_refresh(max_age=max_age)
    finally:
        close_old_connections()


def _bounded_refresh(max_age, wait):
    """Refresh if due (or join one running), waiting at most ``wait`` s for it."""
    with _bg_lock:
        thread = _bg["thread"]
        if thread is None or not thread.is_alive():
            if not _due(max_age):
                return
            thread = threading.Thread(target=_background, args=(max_age,), name="speakers-refresh", daemon=True)
            _bg["thread"] = thread
            thread.start()
    if wait > 0:
        thread.join(wait)
    if thread.is_alive():
        log.info("speakers: inventory refresh still running, using the saved speakers")


def resolve(ids, wait=REQUEST_WAIT):
    """``{id: Speaker or None}`` for native or legacy ids, refreshing once for unknown ones.

    Waits at most ``wait`` seconds (capped at :data:`REQUEST_WAIT`) for refreshes.
    """
    end = time.monotonic() + max(0.0, min(wait, REQUEST_WAIT))
    _bounded_refresh(TTL, end - time.monotonic())
    out = _lookup(ids)
    if any(v is None and not i.startswith(DISPLAY_PREFIX) for i, v in out.items()):
        _bounded_refresh(UNKNOWN_TTL, end - time.monotonic())
        out = _lookup(ids)
    return out


def mark(row, online):
    """Record a live result (the websocket connect is the real online check)."""
    from hub_settings.models import Speaker

    if row.pk is None:  # a wall screen: its socket is its state
        return
    if row.online != online:
        row.online = online
        Speaker.objects.filter(pk=row.pk).update(online=online)
