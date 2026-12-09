"""The source worker: reads mapped appliances' entities and feeds their connectors.

Runs only in the server process (``apps.py``), and does nothing but a few
queries until a mapping is approved. Per approved mapping a :class:`Runner`
owns one asyncio loop in a daemon thread:

- ESPHome's native API (``aioesphomeapi``) is the primary source, with the
  optional API encryption key read from the vault. It reconnects with backoff.
- A session only counts as up once the board's first state dump is in
  (:data:`SETTLE`). A session that goes quiet for :data:`PROBE_AFTER` is
  probed (a DeviceInfo request); no answer within :data:`PROBE_TIMEOUT` means
  the stream has stalled: it is dropped and ESPHome counts as down since its
  last message.
- When ESPHome has been down for :data:`FALLBACK_AFTER`, the mapped Home
  Assistant entities (the hub's HA websocket events, seeded over REST) take
  over and readings are recorded with ``source="ha"``; ESPHome takes back
  over as soon as it reconnects. Only the active source is ever decoded.
- Changes are debounced (:data:`DEBOUNCE`) and the connector gets the full
  snapshot plus the changed roles; the result is applied (:mod:`.apply`).
- Every :data:`HEARTBEAT` the status is saved, each save bounded by
  :data:`STATUS_TIMEOUT`. A new runner starts from the saved ``role_seen`` so
  a restart never forgets when a role was last heard.

A separate manager thread keeps the runners in step with the approved
mappings (restarting one whose heartbeat stops, :data:`STUCK_AFTER`) and runs
the rules and outbox every :data:`TICK` seconds.
"""
import asyncio
import enum
import hashlib
import logging
import math
import re
import threading
import time
from datetime import datetime
from datetime import timezone as dt_timezone

from bdh_sdk import appliances as ap

log = logging.getLogger(__name__)

FALLBACK_AFTER = 60
DEBOUNCE = 2.0
HEARTBEAT = 30
TICK = 30
START_DELAY = 10
CONNECT_TIMEOUT = 30
BACKOFF = (5, 10, 30, 60, 120)
SETTLE = 5.0  # wait at most this long for the board's first state dump
PROBE_AFTER = 45  # a session this quiet is probed
PROBE_EVERY = 10
PROBE_TIMEOUT = 10
STATUS_TIMEOUT = 20  # one status save (HA refresh + DB write) may take at most this long
HA_TIMEOUT = 15
STUCK_AFTER = 300  # a runner whose heartbeat hasn't completed for this long is restarted
HOUSEKEEPING = 60  # reconnects after a late manifest, removals that failed partway
DEVICE_INFO_FIELDS = ("name", "friendly_name", "manufacturer", "model", "project_name", "project_version",
                      "esphome_version", "mac_address")
HA_ATTRIBUTES = ("unit_of_measurement", "device_class", "state_class", "current_temperature", "temperature",
                 "operation_mode", "hvac_action")
BAD_HA_STATES = ("unavailable", "unknown", "")
VAULT_OWNER = "hub"

_lock = threading.Lock()
_manager = None


def secret_name(appliance_key):
    """The vault name for an appliance's ESPHome API key (vault names are [a-z0-9_], at most 64)."""
    digest = hashlib.sha1(appliance_key.encode()).hexdigest()[:8]
    return f"esphome_{appliance_key.replace('-', '_')[:40]}_{digest}"


def slug(name):
    return re.sub(r"[^a-z0-9_-]", "", (name or "").strip().lower().replace(" ", "_"))


def _epoch_dt(epoch):
    return datetime.fromtimestamp(epoch, tz=dt_timezone.utc)


# -- turning source states into RoleStates -----------------------------------------------------------

def _plain(value):
    if isinstance(value, enum.Enum):
        return value.name.lower()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    return str(value)


def esphome_role_state(state, unit, now):
    """An aioesphomeapi state as a RoleState (raw units, named in the attributes)."""
    attrs = {"unit_of_measurement": unit} if unit else {}
    if getattr(state, "missing_state", False):
        value = None
    elif hasattr(state, "mode") and hasattr(state, "current_temperature"):
        # Climate / water heater: the mode is the state, temperatures are attributes.
        value = _plain(state.mode)
        for attr, name in (("current_temperature", "current_temperature"), ("target_temperature", "temperature")):
            v = _plain(getattr(state, attr, None))
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                attrs[name] = v
        # The board's custom preset is its real mode (the Rheem board: AUTO + "Off", "Eco Mode"...).
        preset = getattr(state, "custom_preset", None)
        if isinstance(preset, str) and preset:
            attrs["preset"] = preset
    else:
        value = _plain(getattr(state, "state", None))
    return ap.RoleState(value, attrs, now)


def ha_role_state(state, attributes, observed_at):
    value = None if state is None or state in BAD_HA_STATES else state
    attrs = {k: attributes[k] for k in HA_ATTRIBUTES if isinstance(attributes, dict) and k in attributes}
    try:
        return ap.RoleState(value, attrs, observed_at)
    except ValueError:
        return ap.RoleState(value, {k: v for k, v in attrs.items() if k == "unit_of_measurement"}, observed_at)


def _ha_time(state):
    for key in ("last_reported", "last_updated", "last_changed"):
        raw = state.get(key)
        if isinstance(raw, str):
            try:
                return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
    return time.time()


def _usable(rs):
    return rs is not None and rs.state is not None


# -- which source is live -----------------------------------------------------------------------------

class SourceState:
    """ESPHome first; HA once ESPHome has been down :data:`FALLBACK_AFTER`; offline when neither works."""

    def __init__(self, now, has_esphome=True):
        self.has_esphome = has_esphome
        self.esphome_connected = False
        self.esphome_down_since = now
        self.ha_ok = False

    def esphome_up(self):
        self.esphome_connected = True
        self.esphome_down_since = None

    def esphome_down(self, now, since=None):
        """ESPHome is down; ``since`` backdates it (a stalled stream was dead since its last message)."""
        if self.esphome_connected or self.esphome_down_since is None:
            self.esphome_down_since = min(since, now) if since is not None else now
        self.esphome_connected = False

    def fallback_due(self, now):
        if self.esphome_connected:
            return False
        return not self.has_esphome or now - self.esphome_down_since >= FALLBACK_AFTER

    def active(self, now):
        if self.esphome_connected:
            return ap.ESPHOME
        if self.fallback_due(now) and self.ha_ok:
            return ap.HA
        return None

    def offline(self, now):
        return self.fallback_due(now) and not self.ha_ok


# -- one mapping ----------------------------------------------------------------------------------------

def _default_client_factory(host, port, noise_psk):
    from aioesphomeapi import APIClient

    return APIClient(host, port, "", noise_psk=noise_psk or None, client_info="BlackDiamondHub")


def bind_entities(entities, by_object):
    """``[(info, role)]`` for the board's entities the mapping names.

    An exact object id wins; otherwise a mapped id that ends with ``_<board id>`` binds (an HA
    node-name prefix left on it), the longest board id first, each role once.
    """
    ids = [(info, getattr(info, "object_id", "") or slug(getattr(info, "name", ""))) for info in entities]
    out, used, taken = [], set(), set()
    for n, (info, oid) in enumerate(ids):
        role = by_object.get(oid)
        if role and role not in used:
            out.append((info, role))
            used.add(role)
            taken.add(n)
    for n, (info, oid) in sorted(enumerate(ids), key=lambda t: -len(t[1][1])):
        if not oid or n in taken:
            continue
        for mapped, role in by_object.items():
            if role not in used and mapped.endswith("_" + oid):
                out.append((info, role))
                used.add(role)
                break
    return out


class Runner:
    """Reads one approved mapping's sources in its own thread and asyncio loop."""

    def __init__(self, mapping, client_factory=None, clock=time.time, decode_apply=None, ha_states=None,
                 ha_status=None, write_status=None):
        self.mapping_id = mapping.pk
        self.version = mapping.version
        self.appliance_id = mapping.appliance_id
        self.appliance_key = mapping.appliance.key
        # The connector the runner reads for (appliances.bindings): every write checks this ticket, and
        # decoding goes to this install only.
        self.binding_id = getattr(mapping, "binding_id", None)
        self.install_id = getattr(mapping, "binding_install_id", None)
        from .bindings import Ticket, _ticket_image

        # The image the connector was admitted with when the runner started: decodes go to it only.
        self.image = _ticket_image(getattr(mapping, "binding_runtime", None), getattr(mapping, "binding_enabled", None),
                                   getattr(mapping, "binding_manifest_image", None),
                                   getattr(mapping, "binding_admitted_image", None))
        self.ticket = Ticket(self.appliance_id, self.binding_id, self.install_id, self.version, self.image)
        self.host = (mapping.esphome_host or "").strip()
        self.port = mapping.esphome_port or 6053
        self.key_secret = mapping.esphome_key_secret
        self.ha_instance = mapping.ha_instance
        roles = mapping.roles or {}
        self.roles = sorted(roles)
        self.by_object = {r["esphome_object_id"]: role for role, r in roles.items() if r.get("esphome_object_id")}
        self.by_entity = {r["ha_entity"]: role for role, r in roles.items() if r.get("ha_entity")}
        self.client_factory = client_factory or _default_client_factory
        self.clock = clock
        self._decode_apply = decode_apply or self._default_decode_apply
        self._ha_states = ha_states or self._default_ha_states
        self._ha_status = ha_status or self._default_ha_status
        self._write_status = write_status or self._default_write_status
        self.sources = SourceState(clock(), has_esphome=bool(self.host))
        self.states = {ap.ESPHOME: {}, ap.HA: {}}
        self.seen = {ap.ESPHOME: {}, ap.HA: {}}
        # What the last runner saved: kept for roles not heard yet, but not vouched for (ok False), so a
        # fresh runner's first save never wipes when a role was last heard.
        self.seen_before = {role: {"at": e.get("at"), "ok": False}
                            for role, e in (mapping.role_seen or {}).items() if isinstance(e, dict)}
        self.last_live = mapping.alive_at
        self.esphome_rx = None
        self.session_roles = set()
        self._dumped = None
        self._stalled = False
        self.beat_at = time.monotonic()
        self.changed = set()
        self.sent_source = None
        self.was_offline = False
        self.error = ""
        self.device_info = None
        self.keys = {}
        self.units = {}
        # Control (appliances.control): each ESPHome session is numbered (next_session: larger for every
        # later session, also of a replacement Runner or after a restart), and every state frame in it;
        # role_seq[role] is (session, seq, arrival time) of the role's newest frame. The entity infos are
        # the board's own description of each bound role (the command grid), from the live session only.
        # reported: the last value of each control's sensor this session (external changes).
        self.session_no = 0
        self.reported = {}
        self.frame_seq = 0
        self.role_seq = {}
        self.infos = {}
        self._observe_lock = threading.Lock()
        self._observed_mark = (0, 0)  # fence_mark of the newest snapshot matched
        self.client = None
        self.loop = None
        self.thread = None
        self._stop = threading.Event()
        self._stop_event = None
        self._flush_handle = None
        self._subs = []

    # lifecycle
    def start(self):
        self.thread = threading.Thread(target=self._thread_main, name=f"appliance-{self.appliance_key}", daemon=True)
        self.thread.start()

    def stop(self):
        self._stop.set()
        loop, event = self.loop, self._stop_event
        if loop is not None and event is not None:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass
        for sub in self._subs:
            sub.cancel()
        self._subs = []

    def stuck(self):
        """The thread died or the heartbeat hasn't completed for :data:`STUCK_AFTER`."""
        if self.thread is not None and not self.thread.is_alive() and not self._stop.is_set():
            return True
        return time.monotonic() - self.beat_at > STUCK_AFTER

    def _thread_main(self):
        try:
            asyncio.run(self.main())
        except Exception:  # noqa: BLE001 - never take the hub down
            log.exception("appliance %s: source worker stopped", self.appliance_key)

    async def main(self):
        self.loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        if self._stop.is_set():
            return
        self._subscribe_ha()
        heartbeat = asyncio.create_task(self._heartbeat())
        try:
            attempt = 0
            while not self._stop.is_set():
                if not self.host:
                    await self._wait(None)
                    break
                try:
                    await self._session()
                    attempt = 0
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - logged, retried
                    self.error = f"ESPHome {self.host}: {type(exc).__name__}: {exc}"[:300]
                    log.info("appliance %s: %s", self.appliance_key, self.error)
                # A stalled stream has been dead since its last message, not since we noticed.
                self.sources.esphome_down(self.clock(), since=self.esphome_rx if self._stalled else None)
                self._stalled = False
                await self._status_changed()
                if self._stop.is_set():
                    break
                await self._wait(BACKOFF[min(attempt, len(BACKOFF) - 1)])
                attempt += 1
        finally:
            heartbeat.cancel()
            for sub in self._subs:
                sub.cancel()

    async def _wait(self, timeout):
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout)
        except asyncio.TimeoutError:
            pass

    # ESPHome
    def _noise_key(self):
        if not self.key_secret:
            return None
        from django.db import close_old_connections

        from hub_settings import vault

        try:
            return vault.get_secret(VAULT_OWNER, self.key_secret)
        except Exception:  # noqa: BLE001 - unset, or the vault can't decrypt it
            log.warning("appliance %s: ESPHome key %s isn't in the vault", self.appliance_key, self.key_secret)
            return None
        finally:
            close_old_connections()

    async def _session(self):
        key = await asyncio.to_thread(self._noise_key)
        client = self.client_factory(self.host, self.port, key)
        disconnected = asyncio.Event()

        async def on_stop(expected):
            if not disconnected.is_set() and not self._stop.is_set():
                log.info("appliance %s: ESPHome %s disconnected%s", self.appliance_key, self.host,
                         "" if expected else " unexpectedly")
            disconnected.set()

        await asyncio.wait_for(client.connect(on_stop=on_stop, login=True), CONNECT_TIMEOUT)
        try:
            entities, _services = await asyncio.wait_for(client.list_entities_services(), CONNECT_TIMEOUT)
            self.keys, self.units, self.infos = {}, {}, {}
            for info, role in bind_entities(entities, self.by_object):
                self.keys[info.key] = role
                self.units[role] = getattr(info, "unit_of_measurement", "") or ""
                self.infos[role] = info
            self.session_no = next_session(await asyncio.to_thread(persisted_session))
            self.frame_seq = 0
            self.reported = {}
            self.client = client
            unbound = sorted(set(self.by_object.values()) - set(self.keys.values()))
            if unbound:
                log.warning("appliance %s: not on the board: %s", self.appliance_key, ", ".join(unbound))
            self.device_info = await self._read_device_info(client)
            self.states[ap.ESPHOME] = {}
            self.session_roles = set()
            self._dumped = asyncio.Event()
            if not self.keys:
                self._dumped.set()
            self.esphome_rx = self.clock()
            result = client.subscribe_states(self._on_esphome_state)
            if asyncio.iscoroutine(result):
                await result
            # Up only once the board's first state dump is in: saving the status before that would
            # tell the rules that no role has been heard from.
            try:
                await asyncio.wait_for(self._dumped.wait(), SETTLE)
            except asyncio.TimeoutError:
                missing = sorted(set(self.keys.values()) - self.session_roles)
                log.info("appliance %s: ESPHome %s hasn't sent %s yet", self.appliance_key, self.host,
                         ", ".join(missing))
            self.sources.esphome_up()
            self.error = ""
            log.info("appliance %s: ESPHome %s connected (%d of %d roles)", self.appliance_key, self.host,
                     len(self.session_roles), len(self.keys))
            await self._status_changed()
            await self._watch(client, disconnected)
        finally:
            self.client = None
            try:
                await asyncio.wait_for(client.disconnect(), 5)
            except Exception:  # noqa: BLE001
                pass

    async def _watch(self, client, disconnected):
        """Wait for a stop or a disconnect; probe a quiet session and drop it if it has stalled."""
        stop = asyncio.ensure_future(self._stop_event.wait())
        gone = asyncio.ensure_future(disconnected.wait())
        try:
            while True:
                done, _ = await asyncio.wait({stop, gone}, timeout=PROBE_EVERY, return_when=asyncio.FIRST_COMPLETED)
                if done:
                    return
                quiet = self.clock() - (self.esphome_rx or 0.0)
                if quiet < PROBE_AFTER:
                    continue
                try:
                    await asyncio.wait_for(client.device_info(), PROBE_TIMEOUT)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - no answer: the stream is dead
                    self._stalled = True
                    self.error = f"ESPHome {self.host}: stalled, nothing for {round(quiet)} s"[:300]
                    log.warning("appliance %s: ESPHome %s stalled: nothing received for %d s and no answer to a "
                                "probe (%s); reconnecting", self.appliance_key, self.host, quiet,
                                type(exc).__name__)
                    return
                self.esphome_rx = self.clock()
        finally:
            stop.cancel()
            gone.cancel()

    async def _read_device_info(self, client):
        """The board's own DeviceInfo (name, model, project...), or the last one if it won't say."""
        try:
            info = await asyncio.wait_for(client.device_info(), 10)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a nicety; never drop the session for it
            return self.device_info
        return {k: str(v)[:200] for k in DEVICE_INFO_FIELDS
                if isinstance(v := getattr(info, k, None), (str, int, float)) and str(v)}

    def _on_esphome_state(self, state):
        self.esphome_rx = self.clock()
        role = self.keys.get(getattr(state, "key", None))
        if role is None:
            return
        self.frame_seq += 1
        self.role_seq[role] = (self.session_no, self.frame_seq, self.clock())
        try:
            rs = esphome_role_state(state, self.units.get(role, ""), self.clock())
        except ValueError:
            return
        self.session_roles.add(role)
        if self._dumped is not None and not self._dumped.is_set() and self.session_roles >= set(self.keys.values()):
            self._dumped.set()
        self._record(ap.ESPHOME, role, rs)

    # Home Assistant
    def _subscribe_ha(self):
        if not self.ha_instance or not self.by_entity:
            return
        from bdh_sdk import events as bus

        loop = self.loop
        for entity_id in self.by_entity:
            def handler(event, entity_id=entity_id):
                data = event.data or {}
                try:
                    loop.call_soon_threadsafe(self._on_ha_state, entity_id, data.get("new"),
                                              data.get("attributes") or {}, event.time)
                except RuntimeError:
                    pass  # the loop is gone
            try:
                self._subs.append(bus.subscribe(f"{self.ha_instance}/state/{entity_id}", handler))
            except (TypeError, ValueError):
                log.warning("appliance %s: can't watch %s", self.appliance_key, entity_id)

    def _on_ha_state(self, entity_id, state, attributes, observed_at):
        role = self.by_entity.get(entity_id)
        if role is not None:
            self._record(ap.HA, role, ha_role_state(state, attributes, observed_at))

    def _default_ha_status(self):
        from hub import events

        return events.instance_status(self.ha_instance)

    def _default_ha_states(self):
        from django.db import close_old_connections

        from bdh_sdk import ha

        try:
            return ha.get_entity_states(list(self.by_entity), instance=self.ha_instance) or {}
        except Exception:  # noqa: BLE001
            return {}
        finally:
            close_old_connections()

    async def _refresh_ha(self):
        """Seed or refresh the HA states over REST (only while ESPHome is down)."""
        if not self.ha_instance or not self.by_entity:
            self.sources.ha_ok = False
            return
        status = self._ha_status()
        try:
            states = await asyncio.wait_for(asyncio.to_thread(self._ha_states), HA_TIMEOUT)
        except asyncio.TimeoutError:
            log.warning("appliance %s: Home Assistant didn't answer within %d s", self.appliance_key, HA_TIMEOUT)
            states = {}
        for entity_id, st in (states or {}).items():
            role = self.by_entity.get(entity_id)
            if role is None or not isinstance(st, dict):
                continue
            rs = ha_role_state(st.get("state"), st.get("attributes") or {}, _ha_time(st))
            old = self.states[ap.HA].get(role)
            if old is None or old.state != rs.state or old.attributes != rs.attributes:
                self._record(ap.HA, role, rs)
            else:
                self._mark_seen(ap.HA, role, rs)
        usable = any(_usable(self.states[ap.HA].get(r)) for r in self.by_entity.values())
        self.sources.ha_ok = bool(states) and usable and status in (None, "connected")

    # shared
    def _mark_seen(self, source, role, rs):
        entry = self.seen[source].setdefault(role, {"at": None, "ok": False})
        entry["ok"] = _usable(rs)
        if entry["ok"]:
            entry["at"] = max(entry["at"] or 0.0, rs.observed_at)

    def _record(self, source, role, rs):
        self.states[source][role] = rs
        self._mark_seen(source, role, rs)
        if self.sources.active(self.clock()) != source:
            return
        self.changed.add(role)
        self._schedule_flush()

    def _schedule_flush(self, delay=DEBOUNCE):
        if self._flush_handle is None and self.loop is not None:
            self._flush_handle = self.loop.call_later(delay, lambda: asyncio.ensure_future(self._flush()))

    def snapshot(self, source):
        states = dict(self.states[source])
        if not states:
            return None
        changed = tuple(sorted(r for r in self.changed if r in states))
        return ap.Snapshot(source, states, changed)

    async def _flush(self):
        self._flush_handle = None
        source = self.sources.active(self.clock())
        if source is None:
            self.changed.clear()
            return
        snapshot = self.snapshot(source)
        self.changed.clear()
        if snapshot is None:
            return
        # The frames this snapshot holds: what a command's readback may count (appliances.control.observe).
        fence = dict(self.role_seq) if source == ap.ESPHOME else None
        await asyncio.to_thread(self._decode_apply_observe, snapshot, source, fence)

    def _decode_apply_observe(self, snapshot, source, fence):
        """Decode (overlapping), then apply and match in frame order.

        Flushes overlap (each decodes in its own thread) and may finish out of order. The order is
        checked after the decode and before any write: a decode older than the newest applied is
        dropped whole (no values, signals, events or readback match). Every snapshot holds all the
        roles' latest states, so a dropped older one loses nothing; applying it would re-raise cleared
        signals, repeat events, rewind the baseline and log a change that never happened."""
        mark = fence_mark(fence) if fence is not None else None
        if self._decode_apply == self._default_decode_apply:
            self._default_decode_apply(snapshot, source, ordered=lambda write: self._ordered(mark, fence, write))
        else:  # an injected decode_apply (tests) has already written: only the match is ordered
            decoded = self._decode_apply(snapshot, source)
            self._ordered(mark, fence, lambda: decoded)

    def _ordered(self, mark, fence, write):
        """Run ``write`` (it returns the Decoded, or None if nothing was written), then match it to the
        commands, one at a time and never for a decode older than the newest already applied."""
        if mark is None:  # not the board's own frames (Home Assistant): no frame order to keep
            return write()
        from django.db import close_old_connections

        from .control import observe

        with self._observe_lock:
            if mark < self._observed_mark:
                log.debug("appliance %s: an older decode finished late; dropped", self.appliance_key)
                return None
            decoded = write()
            if not isinstance(decoded, ap.Decoded):
                return decoded
            self._observed_mark = mark
            try:
                observe.on_readings(self.ticket, decoded, fence, self.clock(), baseline=self.reported)
            except Exception:  # noqa: BLE001 - never kill the loop
                log.exception("appliance %s: matching readings to commands failed", self.appliance_key)
            finally:
                close_old_connections()
            return decoded

    # -- control: the in-hub handoff (appliances.control.transport.InHubEsphome) -------------------------

    def call(self, fn, timeout=1.0):
        """Run ``fn`` on this runner's loop (its state is the loop's) and return what it returns."""
        from .control.transport import NotSent

        loop = self.loop
        if loop is None or loop.is_closed():
            raise NotSent("source_unavailable", "the link isn't running")

        async def run():
            return fn()

        try:
            return asyncio.run_coroutine_threadsafe(run(), loop).result(timeout)
        except NotSent:
            raise
        except Exception:  # noqa: BLE001 - busy, or gone
            raise NotSent("source_unavailable", "the link didn't answer") from None

    def command_snapshot(self):
        return self.snapshot(ap.ESPHOME)

    def command_info(self, role):
        """``(session or None, active source, the role's entity info or None)``."""
        live = self.client is not None and self.sources.active(self.clock()) == ap.ESPHOME
        return (self.session_no if live else None), self.sources.active(self.clock()), self.infos.get(role)

    async def handoff(self, h):
        """The one write (plan §5.4 step 4), on this loop. Never touches the database; decides under
        ``h.lock`` so the dispatcher giving up and this sending can't both happen."""
        from .control.transport import NotSent

        with h.lock:
            if h.abandoned:
                return
            try:
                h.result = self._send_now(h)
            except NotSent as exc:
                h.result = exc
            except Exception as exc:  # noqa: BLE001 - may have left: the attempt is uncertain
                h.result = exc

    def _send_now(self, h):
        from .control import gate
        from .control.transport import NotSent, Sent

        t = h.translated
        client = self.client
        if tuple(self.ticket) != h.ticket:
            raise NotSent("connector_changed", "the link now reads for another binding")
        if client is None or self.session_no != t.session:
            raise NotSent("source_unavailable", "the session the command was checked against ended")
        if self.sources.active(self.clock()) != ap.ESPHOME:
            raise NotSent("source_unavailable", "ESPHome isn't the active source")
        peer = _peer(client)
        if not gate.allows(peer):
            raise NotSent("writes_disabled", f"the write gate doesn't allow {peer}")
        if self.clock() >= h.send_by_ts:
            raise NotSent("deadline")
        key = next((k for k, r in self.keys.items() if r == t.role), None)
        if key is None:
            raise NotSent("not_ready", f"{t.role} isn't on the board")
        get_connection = getattr(client, "_get_connection", None)
        if get_connection is not None:
            try:
                get_connection()  # raises on a closed link, before anything is written
            except Exception:  # noqa: BLE001
                raise NotSent("send_error", "the link is closed") from None
        seq = self.frame_seq
        cmd = t.command
        if cmd.kind == "climate":
            kwargs = {}
            if cmd.mode is not None:
                from aioesphomeapi import ClimateMode

                kwargs["mode"] = ClimateMode[cmd.mode.upper()]
            if cmd.preset is not None:
                kwargs["custom_preset"] = cmd.preset
            if cmd.target_c is not None:
                kwargs["target_temperature"] = cmd.target_c
            client.climate_command(key, **kwargs)
        else:
            client.select_command(key, cmd.option)
        return Sent(self.session_no, seq, f"{peer[0]}:{peer[1]}")

    def _default_decode_apply(self, snapshot, source, ordered=None):
        """Decode ``snapshot`` and apply it. ``ordered(write)``, if given, runs the write (and decides
        whether it runs at all: see :meth:`_decode_apply_observe`)."""
        from django.db import close_old_connections

        from broker.models import AppInstall

        from . import apply, connector
        from .models import Appliance

        close_old_connections()
        try:
            appliance = Appliance.objects.get(pk=self.appliance_id)
            install = AppInstall.objects.filter(pk=self.install_id).first() if self.install_id else None
            if install is None:
                raise apply.Stale(f"{self.appliance_key}: its connector is gone")
            with connector.answered_by() as served:
                decoded = connector.decode(appliance, snapshot, install=install, image=self.ticket.image)

            def write():
                apply.apply(appliance, decoded, source, ticket=self.ticket, served=served)
                if self.error.startswith("connector"):
                    self.error = ""
                return decoded

            return ordered(write) if ordered else write()
        except apply.Stale as exc:
            log.info("appliance %s: reading dropped (%s)", self.appliance_key, exc)
        except connector.ConnectorError as exc:
            self.error = f"connector: {exc}"[:300]
            log.info("appliance %s: %s", self.appliance_key, self.error)
            try:
                # Fenced like every other write: never onto a mapping its connector no longer reads.
                apply.write_status(self.ticket, {"last_error": self.error}, False)
            except apply.Stale as stale:
                log.info("appliance %s: error not saved (%s)", self.appliance_key, stale)
        except Exception:  # noqa: BLE001 - never kill the loop
            log.exception("appliance %s: applying a reading failed", self.appliance_key)
        finally:
            close_old_connections()

    async def _status_changed(self):
        """Save the status, then note a source switch (sending the new source's full snapshot).

        The status goes first so the rules, which run when the snapshot is applied, see the new source's
        ``role_seen`` and ``alive_at``.
        """
        now = self.clock()
        if self.sources.fallback_due(now):
            await self._refresh_ha()
        active = self.sources.active(now)
        if active is not None:
            self.last_live = now
        offline = self.sources.offline(now)
        evaluate = offline != self.was_offline
        self.was_offline = offline
        down_since = self.last_live or self.sources.esphome_down_since or now
        status = {
            "source": active or "",
            "alive_at": now if active else None,
            "role_seen": {**self.seen_before, **self.seen[active]} if active else None,
            "source_down_since": _epoch_dt(down_since) if offline else None,
            "last_error": self.error,
            "device_info": self.device_info or None,
        }
        await asyncio.to_thread(self._write_status, status, evaluate)
        if active != self.sent_source:
            log.info("appliance %s: source %s -> %s", self.appliance_key, self.sent_source or "none",
                     active or "none")
            self.sent_source = active
            if active is not None:
                self.changed = set(self.states[active])
                self._schedule_flush(0.1)

    def _default_write_status(self, status, evaluate):
        from django.db import close_old_connections

        from . import apply

        close_old_connections()
        try:
            fields = {k: v for k, v in status.items() if v is not None or k == "source_down_since"}
            apply.write_status(self.ticket, fields, evaluate)
        except apply.Stale as exc:
            log.info("appliance %s: status dropped (%s)", self.appliance_key, exc)
        except Exception:  # noqa: BLE001
            log.exception("appliance %s: saving the source status failed", self.appliance_key)
        finally:
            close_old_connections()

    async def _heartbeat(self):
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._status_changed(), STATUS_TIMEOUT)
            except asyncio.CancelledError:
                if self._stop.is_set():
                    raise
                log.warning("appliance %s: a status save was cancelled", self.appliance_key)
            except asyncio.TimeoutError:
                log.warning("appliance %s: saving the status took over %d s; carrying on", self.appliance_key,
                            STATUS_TIMEOUT)
            except Exception:  # noqa: BLE001
                log.exception("appliance %s: heartbeat failed", self.appliance_key)
            self.beat_at = time.monotonic()
            await self._wait(HEARTBEAT)


# -- the manager ------------------------------------------------------------------------------------------

_session_lock = threading.Lock()
_last_session = 0


def next_session(floor=0):
    """A new link session number, larger than every earlier one: of this Runner, of one it replaced
    and of an earlier process. Wall-clock nanoseconds, but never at or below ``floor`` (the largest
    one persisted, :func:`persisted_session`) or the last one this process gave: the wall clock may
    step back across a restart. A command's readback fence and its handoff compare these, so they
    must never repeat or go back (appliances.control.observe)."""
    global _last_session
    with _session_lock:
        _last_session = max(time.time_ns(), _last_session + 1, int(floor or 0) + 1)
        return _last_session


def persisted_session():
    """The largest link session any kept command attempt was sent on (0 if none). Raises if the
    database can't say: the session then fails and is retried, rather than starting with a number a
    pending readback might not count."""
    from django.db import close_old_connections
    from django.db.models import Max

    from .models import CommandAttempt

    try:
        return CommandAttempt.objects.aggregate(m=Max("link_session"))["m"] or 0
    finally:
        close_old_connections()


def fence_mark(fence):
    """``(session, seq)`` of the newest frame in a fence (role -> (session, seq[, at])): the order
    snapshots were taken in, across sessions too (session numbers only grow)."""
    return max(((g[0], g[1]) for g in (fence or {}).values() if g), default=(0, 0))


def _peer(client):
    """``(host, port)`` the live ESPHome session is actually connected to, or None (then nothing is
    written: the write gate allows no None)."""
    try:
        conn = client._connection  # aioesphomeapi's APIConnection
        sock = getattr(conn, "_socket", None)
        if sock is not None:
            return tuple(sock.getpeername()[:2])
        transport = getattr(conn, "_transport", None) or getattr(getattr(conn, "_frame_helper", None),
                                                                 "_transport", None)
        if transport is not None:
            peer = transport.get_extra_info("peername")
            return tuple(peer[:2]) if peer else None
    except Exception:  # noqa: BLE001 - unknown shape: no peer, no write
        return None
    return None


def runner_for(appliance_pk):
    """The source worker reading ``appliance_pk`` in this process, or None."""
    manager = _manager
    if manager is None:
        return None
    for runner in list(manager.runners.values()):
        if runner.appliance_id == appliance_pk:
            return runner
    return None


def _image_of(mapping):
    from .bindings import _ticket_image

    return _ticket_image(getattr(mapping, "binding_runtime", None), getattr(mapping, "binding_enabled", None),
                         getattr(mapping, "binding_manifest_image", None),
                         getattr(mapping, "binding_admitted_image", None))


class Manager:
    def __init__(self, runner=Runner):
        self.runner = runner
        self.runners = {}  # mapping pk -> Runner
        self.housekept = 0.0
        self.reconciled = False

    def wanted(self):
        """Approved mappings of appliances with a connector whose install is enabled, each with its
        active binding's pk and install pk."""
        from django.db.models import OuterRef, Subquery

        from .models import Binding, Mapping

        active = Binding.objects.filter(appliance=OuterRef("appliance_id"), until__isnull=True)
        rows = (Mapping.objects.filter(approved_at__isnull=False, version__gt=0,
                                       appliance__remove_requested_at__isnull=True)
                .annotate(binding_id=Subquery(active.values("pk")[:1]),
                          binding_install_id=Subquery(active.values("install_id")[:1]),
                          binding_enabled=Subquery(active.values("install__enabled")[:1]),
                          binding_runtime=Subquery(active.values("install__runtime")[:1]),
                          binding_manifest_image=Subquery(active.values("install__manifest_image")[:1]),
                          binding_admitted_image=Subquery(active.values("install__admitted_image")[:1]))
                .filter(binding_id__isnull=False, binding_enabled=True)
                .select_related("appliance"))
        return {m.pk: m for m in rows}

    def sync(self):
        wanted = self.wanted()
        for pk, runner in list(self.runners.items()):
            mapping = wanted.get(pk)
            if (mapping is None or mapping.version != runner.version
                    or getattr(mapping, "binding_id", None) != getattr(runner, "binding_id", None)
                    or _image_of(mapping) != getattr(runner, "image", _image_of(mapping))):
                runner.stop()
                del self.runners[pk]
            elif runner.stuck():
                log.warning("appliance %s: source worker stuck (no heartbeat for %d s); restarting it",
                            runner.appliance_key, time.monotonic() - runner.beat_at)
                runner.stop()
                del self.runners[pk]
        for pk, mapping in wanted.items():
            if pk not in self.runners:
                runner = self.runner(mapping)
                self.runners[pk] = runner
                runner.start()

    def housekeeping(self, force=False):
        """Every :data:`HOUSEKEEPING`: reconnect after a reinstall whose manifest was verified late,
        and finish removals that failed partway. Each guarded; never raises."""
        now = time.monotonic()
        if not force and now - self.housekept < HOUSEKEEPING:
            return
        self.housekept = now
        from . import bindings, remove

        for name, job in (("admit", bindings.admit_due), ("reconnect", bindings.reconnect_due),
                          ("prepared removals", remove.resolve_prepared), ("removals", remove.finish_pending)):
            try:
                job()
            except Exception:  # noqa: BLE001
                log.exception("appliances: %s failed", name)

    def once(self):
        from django.db import close_old_connections

        from appliance_history import store as history_store

        from . import bindings, outbox, rules
        from .models import PENDING, SENDING, Appliance, Delivery

        close_old_connections()
        if not self.reconciled:
            try:
                bindings.reconcile()
                self.reconciled = True
            except Exception:  # noqa: BLE001
                log.exception("appliances: reconciling connectors failed")
        try:
            self.sync()
            # Inert on hubs without appliances: no settings reads, no sends.
            busy = Appliance.objects.exists() or Delivery.objects.filter(status__in=(PENDING, SENDING)).exists()
        except Exception:  # noqa: BLE001
            log.exception("appliances: syncing the source workers failed")
            busy = False
        if busy:
            rules.tick()
            outbox.tick()
            history_store.tick()
            self.housekeeping()
            try:
                from .control import pipeline

                pipeline.sweep()
            except Exception:  # noqa: BLE001
                log.exception("appliances: sweeping commands failed")
        close_old_connections()

    def run(self):
        try:
            from .control import pipeline

            pipeline.start()  # its startup sweep runs before anything is dispatched
        except Exception:  # noqa: BLE001
            log.exception("appliances: starting the command dispatcher failed")
        while True:
            try:
                self.once()
            except Exception:  # noqa: BLE001 - the loop must survive anything
                log.exception("appliances: tick failed")
            time.sleep(TICK)


def start():
    """Start the manager (once, in the server process) after the app has settled."""
    global _manager
    with _lock:
        if _manager is not None:
            return
        _manager = Manager()
    from appliance_history import store as history_store

    history_store.start()
    from . import feed

    feed.start()  # M8 live hints (plan §2.4): pending rows from before a restart go out then
    timer = threading.Timer(START_DELAY, _manager.run)
    timer.daemon = True
    timer.name = "appliances"
    timer.start()


def nudge():
    """Pick up a just-approved mapping now instead of on the next tick."""
    manager = _manager
    if manager is None:
        return
    threading.Thread(target=_sync_quietly, args=(manager,), name="appliances-sync", daemon=True).start()


def _sync_quietly(manager):
    from django.db import close_old_connections

    try:
        with _lock:
            manager.sync()
    except Exception:  # noqa: BLE001
        log.exception("appliances: syncing the source workers failed")
    finally:
        close_old_connections()
