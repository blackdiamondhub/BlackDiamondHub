"""Backfilling an appliance's history from Home Assistant (design §7.1).

Two sources, oldest first, each stopping where the next one starts so no time
is covered twice:

- **Long-term statistics** (hourly mean, min and max, kept by HA for as long as
  the recorder exists) become hourly ``agg_15m`` rows marked ``low_res``, up to
  the hour the recorder's raw history starts.
- **Recorder history** (every state change, about 10 days) is replayed through
  the appliance's connector exactly like live HA readings, from where the
  recorder starts up to the first observation already in the history
  database. Values become ``obs`` and events become ``events``, all with
  ``provenance=backfill``; a value that didn't change is re-recorded every
  heartbeat while it holds, as live does. The 1m/15m aggregates are rebuilt
  over the replayed range.

The connector keeps a little state per appliance (previous mode, element
runs, recent temperatures), so replays use their own appliance keys and never
disturb the live one. Re-running is harmless: rows are keyed by time and
existing rows are kept.

Known limit: the connector takes "now" from the wall clock when the newest
reading is less than 6 h old, so a replay that ends within 6 h of now can date
its last few events by the wall clock.
"""
import logging
import math
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from bdh_sdk import appliances as ap
from bdh_sdk import ha
from django.db import transaction

from appliance_history import store
from appliance_history.models import BACKFILL, Agg15m, Event, Obs
from appliance_history.router import ALIAS, configured

from . import connector
from .models import Mapping
from .worker import DEBOUNCE, ha_role_state

log = logging.getLogger(__name__)

HISTORY_CHUNK = timedelta(days=1)
STATS_CHUNK = timedelta(days=7)
DEFAULT_DAYS = 30
HOUR = 3600
WRITE_ROWS = 2000
DAY = 86400


class BackfillError(Exception):
    pass


def _dt(epoch):
    return datetime.fromtimestamp(epoch, tz=dt_timezone.utc)


def _replay_key(appliance, tag):
    return f"{appliance.key[:48]}--replay-{tag}"


def _decode(appliance, snapshot, tag):
    # Pinned to the connector (and the image) the run started with (run() sets them), never whatever
    # reads it later.
    held = getattr(appliance, "_backfill_ticket", None)
    with connector.answered_by() as served:
        try:
            return connector.decode(appliance, snapshot, key=_replay_key(appliance, tag),
                                    install=getattr(appliance, "_backfill_install", None),
                                    image=held.image if held is not None else connector.ANY)
        finally:
            _answers(appliance).update(served)


def _answers(appliance):
    """Who answered every decode of this run (``connector.answered_by``): a write is committed only while
    all of them are the identity approved for the connector, since anything written may derive from any
    earlier answer (a held value's heartbeats)."""
    out = getattr(appliance, "_backfill_served", None)
    if out is None:
        out = appliance._backfill_served = set()
    return out


def _fenced(appliance, write):
    """Run ``write`` (direct history writes) only while the run's ticket still holds (its connector,
    install and mapping version) and every answer it used came from the identity approved for that
    connector, checked under the history fence that removals delete under
    (``appliance_history.store.fenced``), so it works across processes, and under the binding's row lock
    (``bindings.served_ok``), held in a hub transaction around the history one until that committed.
    Lock order: history fence, then hub rows (as every unbind, Keep, rebind and admission takes them), so
    a change of the binding, the mapping or the connector's identity either committed before the check
    (nothing is written) or waits for this write's commit."""
    from . import bindings

    held = getattr(appliance, "_backfill_ticket", None)
    if held is None:
        raise BackfillError(f"{appliance.key}: no ticket")  # run() always sets one
    served = _answers(appliance)

    def still():
        return bindings.served_ok(held.binding, list(served)) and bindings.still(held)

    with transaction.atomic():
        ok = store.fenced(appliance.key, still, write)
    if not ok:
        raise BackfillError(f"{appliance.key}: stopped: its connector, its mapping or who answers for it changed")


def _ws(instance, message, retries=1):
    for attempt in range(retries + 1):
        try:
            return ha.ws_commands(message, instance=instance)[0]
        except ha.HAError:
            if attempt == retries:
                raise


class _Writer:
    """Writes backfilled obs with the live store's change + heartbeat rule, in capped transactions."""

    def __init__(self, appliance, mapping, source):
        self.appliance = appliance
        self.key = appliance.key
        self.units = store.units_for(appliance.type)
        self.version = int(mapping.version or 0)
        self.source = source
        self.last = {}  # sensor -> (value, epoch written, kind)
        self.obs, self.events = [], []
        self.spans = {}  # Series.id -> [first, last] epoch written
        self.written = {"obs": 0, "events": 0}

    def values(self, values, at):
        self.fill(at)
        for sensor, value in values.items():
            last = self.last.get(sensor)
            if value is None and (last is None or last[0] is None):
                continue
            if last is not None and last[0] == value:
                continue
            kind = last[2] if value is None else store.kind_of(value)
            self._obs(sensor, value, at, kind)

    def fill(self, until):
        """Heartbeat every held value up to (not including) ``until``."""
        for sensor, (value, at, kind) in list(self.last.items()):
            if value is None:
                continue
            while at + store.HEARTBEAT < until:
                at += store.HEARTBEAT
                self._obs(sensor, value, at, kind)

    def _obs(self, sensor, value, at, kind):
        self.last[sensor] = (value, at, kind)
        stored = list(value) if isinstance(value, tuple) else value
        identity = (self.key, sensor, kind, self.units.get(sensor, "") or "", self.version)
        self.obs.append((identity, at, stored, store.number(value)))
        if len(self.obs) >= WRITE_ROWS:
            self.flush()

    def event(self, event):
        self.events.append(Event(appliance_key=self.key, kind=event.kind, observed_at=_dt(event.observed_at),
                                 data=dict(event.data or {}), source=self.source, provenance=BACKFILL))

    def flush(self):
        _fenced(self.appliance, self._flush)

    def _flush(self):
        with transaction.atomic(using=ALIAS):
            rows = []
            for identity, at, value, num in self.obs:
                sid = store._series_id(identity)
                span = self.spans.setdefault(sid, [at, at])
                span[0], span[1] = min(span[0], at), max(span[1], at)
                rows.append(Obs(series_id=sid, observed_at=_dt(at), value=value, num=num, source=self.source,
                                provenance=BACKFILL))
            Obs.objects.bulk_create(rows, ignore_conflicts=True, batch_size=1000)
            Event.objects.bulk_create(self.events, ignore_conflicts=True, batch_size=1000)
        self.written["obs"] += len(self.obs)
        self.written["events"] += len(self.events)
        self.obs, self.events = [], []


# -- recorder history -------------------------------------------------------------------------------

def _changes(instance, by_entity, start, end):
    """Every recorded state change of the mapped entities in [start, end): sorted (epoch, role, RoleState)."""
    out = []
    t = start
    while t < end:
        chunk_end = min(t + HISTORY_CHUNK.total_seconds(), end)
        result = _ws(instance, {"type": "history/history_during_period", "start_time": _dt(t).isoformat(),
                                "end_time": _dt(chunk_end).isoformat(), "entity_ids": sorted(by_entity),
                                "minimal_response": False, "no_attributes": False,
                                "significant_changes_only": False}) or {}
        for entity_id, rows in result.items():
            role = by_entity.get(entity_id)
            if role is None:
                continue
            for row in rows or ():
                at = row.get("lu") or row.get("lc")
                if not isinstance(at, (int, float)) or not t <= at < chunk_end:
                    continue  # the chunk's start state is repeated at its start time; keep real changes only
                out.append((float(at), role, ha_role_state(row.get("s"), row.get("a") or {}, float(at))))
        t = chunk_end
    out.sort(key=lambda c: c[0])
    return out


def replay(appliance, mapping, start, end, log_line=None):
    """Replay HA's recorder for [start, end) through the connector into ``obs`` and ``events``.

    Returns ``(first epoch replayed or None, counts)``.
    """
    by_entity = {r["ha_entity"]: role for role, r in (mapping.roles or {}).items() if r.get("ha_entity")}
    changes = _changes(mapping.ha_instance, by_entity, start, end)
    writer = _Writer(appliance, mapping, ap.HA)
    if not changes:
        return None, {**writer.written, "decodes": 0}
    states, decodes, i = {}, 0, 0
    while i < len(changes):
        group_start, changed = changes[i][0], set()
        while i < len(changes) and changes[i][0] - group_start <= DEBOUNCE:
            _, role, rs = changes[i]
            states[role] = rs
            changed.add(role)
            i += 1
        at = changes[i - 1][0]
        decoded = _decode(appliance, ap.Snapshot(ap.HA, dict(states), tuple(sorted(changed))), "obs")
        decodes += 1
        writer.values(dict(decoded.values), decoded.observed_at or at)
        for event in decoded.events:
            writer.event(event)
        if log_line and decodes % 5000 == 0:
            log_line(f"  replayed {decodes} readings up to {_dt(at):%Y-%m-%d %H:%M}Z")
    writer.fill(end)
    writer.flush()
    _rollup(writer.spans, changes[0][0], end)
    return changes[0][0], {**writer.written, "decodes": decodes}


def _rollup(spans, start, end):
    from appliance_history.models import Series

    numeric = set(Series.objects.filter(pk__in=list(spans), kind__in=["num", "bool"]).values_list("pk", flat=True))
    for sid in numeric:
        for step, size in store.STEPS.items():
            t = store._floor(start, size)
            stop = store._floor(end, size) + size  # the bucket where live data begins is recomputed too
            while t < stop:
                chunk = min(t + DAY, stop)
                store._rollup_series(sid, step, t, chunk)
                t = chunk


# -- long-term statistics ---------------------------------------------------------------------------

def statistics(appliance, mapping, start, end, log_line=None):
    """Hourly HA statistics for [start, end) as ``low_res`` agg_15m rows. Returns the number of rows."""
    by_entity = {r["ha_entity"]: role for role, r in (mapping.roles or {}).items() if r.get("ha_entity")}
    meta = _ws(mapping.ha_instance, {"type": "recorder/get_statistics_metadata",
                                     "statistic_ids": sorted(by_entity)}) or []
    units = {m["statistic_id"]: m.get("statistics_unit_of_measurement") or m.get("display_unit_of_measurement")
             for m in meta if m.get("has_mean") and m.get("statistic_id") in by_entity}
    if not units:
        return 0
    start = max(start, _stats_start(mapping.ha_instance, sorted(units), end))
    if start >= end:
        return 0
    sensors = _sensors_from(appliance, {by_entity[e]: u for e, u in units.items()})
    if not sensors:
        return 0
    writer_units = store.units_for(appliance.type)
    version = int(mapping.version or 0)
    rows, total, t = [], 0, store._floor(start, HOUR)
    while t < end:
        chunk_end = min(t + STATS_CHUNK.total_seconds(), end)
        result = _ws(mapping.ha_instance, {"type": "recorder/statistics_during_period",
                                           "start_time": _dt(t).isoformat(), "end_time": _dt(chunk_end).isoformat(),
                                           "statistic_ids": sorted(units), "period": "hour",
                                           "types": ["mean", "min", "max"]}) or {}
        hours = {}
        for entity_id, points in result.items():
            for p in points or ():
                hour = (p.get("start") or 0) / 1000.0
                if t <= hour < chunk_end and hour + HOUR <= end:
                    hours.setdefault(hour, {})[entity_id] = p
        for hour in sorted(hours):
            stats = {}
            for kind in ("mean", "min", "max"):
                snap = {by_entity[e]: ap.RoleState(p[kind], {"unit_of_measurement": units[e]}, hour)
                        for e, p in hours[hour].items() if _finite(p.get(kind))}
                if snap:
                    stats[kind] = dict(_decode(appliance, ap.Snapshot(ap.HA, snap, tuple(sorted(snap))),
                                               kind).values)
            for sensor in sensors:
                mean, lo, hi = (store.number(stats.get(k, {}).get(sensor)) for k in ("mean", "min", "max"))
                if mean is None:
                    continue
                lo, hi = (mean if lo is None else lo), (mean if hi is None else hi)
                # The series id is looked up inside the fenced write: never a Series row made outside it.
                identity = (appliance.key, sensor, "num", writer_units.get(sensor, "") or "", version)
                rows.append((identity, dict(bucket=_dt(hour), mean=mean, min=min(lo, mean, hi),
                                            max=max(lo, mean, hi), last=mean, coverage=HOUR, gap=False,
                                            low_res=True)))
        if len(rows) >= WRITE_ROWS or chunk_end >= end:
            def write(rows=rows):
                with transaction.atomic(using=ALIAS):
                    Agg15m.objects.bulk_create([Agg15m(series_id=store._series_id(i), **f) for i, f in rows],
                                               ignore_conflicts=True, batch_size=1000)

            _fenced(appliance, write)
            total += len(rows)
            rows = []
            if log_line:
                log_line(f"  statistics up to {_dt(chunk_end):%Y-%m-%d}: {total} hourly rows")
        t = chunk_end
    return total


def _stats_start(instance, ids, end):
    """When HA's statistics begin (one entity per call: monthly rows for all of them can time out)."""
    first = end
    for entity_id in ids:
        result = _ws(instance, {"type": "recorder/statistics_during_period", "start_time": "2000-01-01T00:00:00Z",
                                "end_time": _dt(end).isoformat(), "statistic_ids": [entity_id],
                                "period": "month", "types": ["mean"]}) or {}
        points = result.get(entity_id) or []
        if points and points[0].get("start"):
            first = min(first, points[0]["start"] / 1000.0)
    return first


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _sensors_from(appliance, role_units):
    """Numeric sensors that follow exactly one statistics role (asked of the connector, not assumed).

    Each role is decoded alone at two values; a sensor counts only if its value moves with the role's.
    """
    found = {}
    for role, unit in role_units.items():
        a, b = ({role: ap.RoleState(v, {"unit_of_measurement": unit}, 1.0)} for v in (20.0, 40.0))
        low = _decode(appliance, ap.Snapshot(ap.HA, a, (role,)), "probe").values
        high = _decode(appliance, ap.Snapshot(ap.HA, b, (role,)), "probe").values
        for sensor, value in low.items():
            if store.kind_of(value) == "num" and store.kind_of(high.get(sensor)) == "num" and high[sensor] != value:
                found.setdefault(sensor, set()).add(role)
    return sorted(s for s, roles in found.items() if len(roles) == 1)


# -- the whole run ------------------------------------------------------------------------------------

def run(appliance, days=DEFAULT_DAYS, stats=True, now=None, log_line=None):
    """Backfill ``appliance`` from its mapped HA instance. Returns a summary dict."""
    from django.utils import timezone

    from . import bindings

    if not configured():
        raise BackfillError("history is off on this hub (HISTORY_DB_* not set)")
    if appliance.remove_requested_at is not None:
        raise BackfillError(f"{appliance.key} is being removed")
    from broker.models import AppInstall

    held = bindings.ticket(appliance)  # one snapshot: binding, install, image and mapping version
    install = AppInstall.objects.filter(pk=held.install).first() if held.binding is not None else None
    if install is None:
        raise BackfillError(f"{appliance.key}: No connector: connect it first")
    if held.image is None:
        raise BackfillError(f"{appliance.key}: its connector's running image isn't admitted yet; try again later")
    appliance._backfill_install, appliance._backfill_ticket = install, held
    appliance._backfill_served = set()
    mapping = Mapping.objects.filter(appliance_id=appliance.pk).first()
    if mapping is None or mapping.approved_at is None or not mapping.version:
        raise BackfillError(f"{appliance.key} has no approved mapping")
    if mapping.version != held.version:
        raise BackfillError(f"{appliance.key}: its mapping changed while starting; try again")
    if not mapping.ha_instance or not any(r.get("ha_entity") for r in (mapping.roles or {}).values()):
        raise BackfillError(f"{appliance.key} isn't mapped to Home Assistant entities")
    now = now or timezone.now().timestamp()
    first = (Obs.objects.filter(series__appliance_key=appliance.key).exclude(provenance=BACKFILL)
             .order_by("observed_at").values_list("observed_at", flat=True).first())
    end = first.timestamp() if first else now
    start = end - days * DAY
    say = log_line or (lambda _line: None)
    say(f"{appliance.key}: replaying HA history {_dt(start):%Y-%m-%d %H:%M}Z .. {_dt(end):%Y-%m-%d %H:%M}Z")
    replayed_from, counts = replay(appliance, mapping, start, end, log_line=say)
    summary = {"history_from": replayed_from and _dt(replayed_from), "history_to": _dt(end), **counts,
               "stats_rows": 0}
    if stats:
        stats_end = store._floor(replayed_from if replayed_from is not None else end, HOUR)
        say(f"{appliance.key}: hourly statistics before {_dt(stats_end):%Y-%m-%d %H:%M}Z")
        summary["stats_rows"] = statistics(appliance, mapping, 0, stats_end, log_line=say)
    return summary
