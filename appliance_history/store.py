"""Writing and reading appliance history (design §7).

Live health and control never depend on this: :func:`ingest` only appends to an
in-memory buffer, a background thread flushes it to the history database in
batches, and while that database is unreachable rows stay buffered and
:func:`down_since` reports the outage so the rules can raise a check-level
incident.

What a restart can lose (nothing is buffered durably):

- healthy: a flush is due at most :data:`FLUSH_WITHIN` (10 s) after the first
  unwritten row was buffered, and its write (every statement, lock waits
  included) finishes within :data:`WRITE_TIMEOUT` (5 s) or is abandoned and its
  rows put back, so a row is committed at most :data:`COMMIT_WITHIN` (15 s)
  after it was buffered, and a restart loses at most that window. A connector
  that sends a reading again after the restart is stored once (``obs`` and
  ``events`` are unique on their time), in time order.
- degraded (the history database unreachable, or a write abandoned): retried
  every :data:`RETRY_EVERY` (30 s). The buffer keeps at most :data:`MAX_BUFFER`
  rows, counting the ones in a write, and :data:`MAX_BUFFER_AGE` seconds,
  whichever is smaller, also for rows in a write (one that expires there is
  dropped, not written late). Older rows are dropped first, counted
  (:func:`status`, ``/healthz``) and logged at most once every
  :data:`DROP_LOG_EVERY` seconds. A restart loses at most that cap.

What is stored:

- ``obs``: each value when it changes, plus a heartbeat copy at most every
  :data:`HEARTBEAT` seconds while the source is alive, so flat stretches are
  known rather than missing. Kept :data:`RETENTION`.
- ``agg_1m`` / ``agg_15m``: time-weighted mean, min, max, last and coverage of
  numeric series (bools count as 0/1, so a mean is a duty cycle). A value holds
  until the next observation, for at most :data:`MAX_HOLD`. Buckets are
  recomputed when late rows land, until :data:`WATERMARK` has passed. 1m is kept
  :data:`RETENTION`, 15m forever.
- ``events``: forever.
"""
import logging
import math
import sys
import threading
import time
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.db import close_old_connections, connections, transaction

from .router import ALIAS, configured

log = logging.getLogger(__name__)

FLUSH_EVERY = 2.0
FLUSH_WITHIN = 10.0  # healthy: a buffered row is written at most this long after it was buffered
BATCH_ROWS = 500
BATCH_AGE = FLUSH_WITHIN - FLUSH_EVERY  # the flusher wakes every FLUSH_EVERY: due by then, written by FLUSH_WITHIN
WRITE_ROWS = 5000  # a flush writes at most this many rows in all (never more than the cap below)
WRITE_TIMEOUT = 5.0  # a flush's write, every statement of it, finishes or is abandoned (put back) within this
COMMIT_WITHIN = FLUSH_WITHIN + WRITE_TIMEOUT  # healthy: a buffered row is committed at most this long after
HEARTBEAT = 300
ALIVE_WITHIN = 90
MAX_HOLD = 900
WATERMARK = 2 * 3600
RETENTION = timedelta(days=90)
MAX_BUFFER = 5000  # degraded: rows kept in memory at most...
MAX_BUFFER_AGE = 900.0  # ...and seconds, whichever is smaller (oldest dropped first)
DROP_LOG_EVERY = 60.0
DOWN_GRACE = 300
RETRY_EVERY = 30
ROLLUP_EVERY = 60
RETENTION_EVERY = 3600
DELETE_BATCH = 5000
MAX_OBS_RANGE = timedelta(days=31)
STEPS = {"1m": 60, "15m": 900}
#: Sensors whose change must carry their companions' values: when a trigger changes, each companion's next
#: value (in the same report or within PAIR_WITHIN after it) is recorded even if it is unchanged, so a reading
#: that belongs to that change (a feed's portions) is never a skipped duplicate of the one before (M8).
PAIRED = {"last_fed_at": ("last_fed_portions",)}
PAIR_WITHIN = 60.0
#: At most this many trigger changes per (key, companion) wait for their companion at once (oldest dropped).
PAIR_PENDING = 16


def _now():
    """Monotonic seconds (tests replace it)."""
    return time.monotonic()


def _drop_connection():
    conn = connections[ALIAS]
    if not conn.in_atomic_block:  # never inside a caller's transaction (tests)
        conn.close()


def _dt(epoch):
    return datetime.fromtimestamp(epoch, tz=dt_timezone.utc)


def _floor(epoch, size):
    return int(epoch // size) * size


def kind_of(value):
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "num"
    if isinstance(value, (list, tuple)):
        return "list"
    return "str"


def number(value):
    """The value as a finite float for aggregates, or None."""
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    return None


class _State:
    def __init__(self):
        self.lock = threading.Lock()
        self.flush_lock = threading.Lock()
        # Each row ends with the ticket it is fenced by and when it was buffered (_now()).
        self.obs = deque()  # (identity, epoch, value, num, source, provenance, appliance pk, ticket, queued)
        self.events = deque()  # (key, kind, epoch, data, source, provenance, appliance pk, ticket, queued)
        self.first_at = None
        self.last = {}  # (appliance_key, sensor) -> (value, epoch, kind, appliance pk)
        self.paired = {}  # (appliance_key, companion sensor) -> [(from, until epoch, appliance pk)]: record it then
        self.held = {}  # (appliance_key, companion sensor) -> [obs row skipped as unchanged]: its trigger may be late
        self.key_pk = {}  # appliance_key -> the appliance pk its cached series ids were made for
        self.series_ids = {}  # identity -> Series.id
        self.dirty = {}  # Series.id -> earliest epoch written since the last rollup
        self.rolled = {}  # (Series.id, step) -> epoch rolled up to
        self.seeded = False
        self.down_since = None
        self.dropped = 0
        self.dropped_unlogged = 0
        self.inflight = 0  # rows a flush took out of the queues and hasn't written or put back yet
        self.last_drop_log = None
        self.started = False
        self.last_rollup = 0.0
        self.last_retention = 0.0
        self.last_attempt = 0.0


_state = _State()


def reset():
    """Forget all in-memory state (tests)."""
    global _state
    _state = _State()


def enabled():
    return _state.started and configured()


def start():
    """Accept writes and start the flusher (once, in the server process)."""
    if not configured():
        return
    with _state.lock:
        if _state.started:
            return
        _state.started = True
    threading.Thread(target=_flusher, name="appliance-history", daemon=True).start()


def _flusher():
    while True:
        time.sleep(FLUSH_EVERY)
        try:
            flush()
        except Exception:  # noqa: BLE001 - the thread must survive anything
            log.exception("history: flush failed")
        finally:
            close_old_connections()


# -- writing --------------------------------------------------------------------------------------

def _append(queue, row):
    """Buffer ``row`` (the caller holds ``_state.lock``), stamped with when it was buffered."""
    now = _now()
    queue.append(row + (now,))
    if _state.first_at is None:
        _state.first_at = now
    _prune(now)


def _prune(now=None):
    """Enforce the buffer cap (the caller holds ``_state.lock``): at most :data:`MAX_BUFFER` rows, none
    buffered more than :data:`MAX_BUFFER_AGE` seconds ago. Rows a flush is writing (``inflight``) count
    toward the row cap: while a write is blocked, new rows displace the oldest waiting ones (a row being
    written can't be taken out of its write; one that expires in it is dropped there, :func:`flush`).
    The oldest go first, across both queues; each is counted in ``dropped``, and drops are logged at most
    once every :data:`DROP_LOG_EVERY`."""
    now = _now() if now is None else now
    obs, events = _state.obs, _state.events
    while obs or events:
        queue = obs if (obs and (not events or obs[0][-1] <= events[0][-1])) else events
        if len(obs) + len(events) + _state.inflight <= MAX_BUFFER and now - queue[0][-1] <= MAX_BUFFER_AGE:
            break
        queue.popleft()
        _state.dropped += 1
        _state.dropped_unlogged += 1
    _log_drops(now)


def _log_drops(now):
    if _state.dropped_unlogged and (_state.last_drop_log is None or now - _state.last_drop_log >= DROP_LOG_EVERY):
        log.warning("history: buffer over its cap (%d rows, %.0f s): dropped the %d oldest (%d since start)",
                    MAX_BUFFER, MAX_BUFFER_AGE, _state.dropped_unlogged, _state.dropped)
        _state.dropped_unlogged = 0
        _state.last_drop_log = now


_COMPANIONS = frozenset(c for cs in PAIRED.values() for c in cs)


def _release(appliance_key, sensor, trigger_at, appliance_pk):
    """A trigger change observed at ``trigger_at`` arrived after a companion report in its window that was
    skipped as unchanged (out-of-order delivery): record those rows now, each once."""
    held = _state.held.get((appliance_key, sensor))
    if not held:
        return
    keep = []
    for row in held:
        if row[6] == appliance_pk and trigger_at <= row[1] <= trigger_at + PAIR_WITHIN:
            _append(_state.obs, row)
        else:
            keep.append(row)
    held[:] = keep


def _hold(appliance_key, sensor, row):
    """Keep a companion row skipped as unchanged, in case its trigger's change arrives later. Over
    :data:`PAIR_PENDING`, the row furthest from every open window of the same appliance goes (the oldest when
    there are none): it is the least likely to be a late feed's. A dropped row is never replaced by another
    one; the feed it would have matched is answered unknown, never with another report's value."""
    held = _state.held.setdefault((appliance_key, sensor), [])
    held.append(row)
    if len(held) <= PAIR_PENDING:
        return
    windows = _state.paired.get((appliance_key, sensor), ())

    def distance(item):
        i, r = item
        gaps = [max(start - r[1], r[1] - until, 0.0) for start, until, pk in windows if pk == r[6]]
        return (min(gaps) if gaps else float("inf"), -r[1], -i)

    i, _row = max(enumerate(held), key=distance)
    del held[i]


def _pair(appliance_key, sensor, observed_at, appliance_pk):
    """Whether a companion value observed at ``observed_at`` belongs to a trigger change: its own time is in a
    change's window (the same report or within PAIR_WITHIN after it), for the same appliance. Then it is
    recorded even if unchanged. Nothing is taken or cleared: a report outside every window (late, or an
    older one delivered out of order) changes no window, and two rows in one window are both kept (which
    feed a row belongs to is :func:`appliances.control.history.feeds`'s rule, on what is stored)."""
    return any(pk == appliance_pk and start <= observed_at <= until
               for start, until, pk in _state.paired.get((appliance_key, sensor), ()))


def ingest(appliance_key, values, observed_at, source, units=None, mapping_version=0, provenance="live",
           appliance_pk=None, ticket=None):
    """Buffer ``values`` (``{sensor: value}``) observed at epoch ``observed_at``.

    Unchanged values are skipped until :data:`HEARTBEAT` has passed. ``None``
    (unknown) is recorded under the sensor's last known kind, ending its hold.

    ``appliance_pk`` is the appliance row the values were accepted for: :func:`flush` writes them only
    while that row still has the key and isn't being removed (checked across processes, see
    :func:`_fence`). Every caller outside this module's own tests passes it
    (``appliances/tests/test_bindings_guard.py``). ``ticket`` (``appliances.bindings.Ticket``) is for
    rows not yet accepted under the appliance's lock (heartbeats): the flush writes them only if the
    ticket still holds there, under the fence a connector change takes (:func:`exclusive`).
    """
    if not enabled():
        return
    units = units or {}
    with _state.lock:
        for trigger, companions in PAIRED.items():
            if trigger not in values or values[trigger] is None:
                continue
            last = _state.last.get((appliance_key, trigger))
            if last is None or last[3] != appliance_pk or last[0] != values[trigger]:
                for c in companions:
                    waiting = _state.paired.setdefault((appliance_key, c), [])
                    waiting.append((observed_at, observed_at + PAIR_WITHIN, appliance_pk))
                    del waiting[:-PAIR_PENDING]
                    _release(appliance_key, c, observed_at, appliance_pk)
        for sensor, value in values.items():
            last = _state.last.get((appliance_key, sensor))
            if last is not None and last[3] != appliance_pk:
                last = None  # another appliance had this key: nothing of its carries over
            if value is not None and _pair(appliance_key, sensor, observed_at, appliance_pk):
                last = None  # it belongs to its trigger's change: recorded, never skipped as unchanged
            if value is None:
                if last is None or last[0] is None:
                    continue
                kind = last[2]
            else:
                kind = kind_of(value)
            identity = (appliance_key, sensor, kind, units.get(sensor, "") or "", int(mapping_version or 0))
            stored = list(value) if isinstance(value, tuple) else value
            row = (identity, observed_at, stored, number(value), source, provenance, appliance_pk, ticket)
            if last is not None and observed_at >= last[1]:
                if last[0] == value and observed_at - last[1] < HEARTBEAT:
                    if sensor in _COMPANIONS and value is not None:  # its trigger's change may arrive after it
                        _hold(appliance_key, sensor, row)
                    continue
            if last is None or observed_at >= last[1]:
                _state.last[(appliance_key, sensor)] = (value, observed_at, kind, appliance_pk)
            _append(_state.obs, row)


def ingest_event(appliance_key, kind, observed_at, data, source, provenance="live", appliance_pk=None, ticket=None):
    if not enabled():
        return
    with _state.lock:
        _append(_state.events, (appliance_key, kind, observed_at, dict(data or {}), source, provenance,
                                appliance_pk, ticket))


# -- the fence between history writers and removals, across processes ---------------------------------
#
# Every write of an appliance's history (the flusher, a backfill, its statistics) runs in a history
# transaction holding a SHARED advisory lock on the appliance key and checks, under it, that the
# appliance row it wrote for still owns the key and isn't being removed. :func:`forget` deletes under
# the EXCLUSIVE lock. A removal persists its intent (``remove_requested_at``) before it forgets, so a
# writer either commits before the delete (and its rows are deleted with the rest) or sees the intent
# and writes nothing. Locks are taken in key order; on a database without advisory locks (none in
# production) this is a no-op.

FENCE_CLASS = 0x0B0D  # the advisory lock class of appliance history keys


# How long a strict exclusive fence (a mapping save) waits for writers holding the shared one.
FENCE_WAIT = 5.0


def _fence(keys, shared=True, wait=None):
    """Take the advisory lock of each of ``keys`` for the current history transaction, in sorted key order
    (the order every fence takes them in), as ONE statement: a bound on that statement
    (``statement_timeout``) bounds the wait for all of them together, not one key at a time. ``wait``
    (seconds) is that bound when the caller has none of its own (a strict exclusive fence); the caller's
    own statement bound is put back afterwards."""
    conn = connections[ALIAS]
    if conn.vendor != "postgresql" or not keys:
        return
    fn = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
    # unnest() yields the array in order and the function scan calls the lock function row by row in
    # that order (no sort node above it), so the locks are taken in sorted key order.
    sql = f"SELECT count({fn}(%s, hashtext(k))) FROM unnest(%s::text[]) AS k"
    ordered = sorted(set(keys))
    with conn.cursor() as cursor:
        if wait is None:
            cursor.execute(sql, [FENCE_CLASS, ordered])
            return
        ms = f"{max(1, int(wait * 1000))}ms"
        cursor.execute("SELECT current_setting('statement_timeout')")
        before = cursor.fetchone()[0]
        cursor.execute("SELECT set_config('lock_timeout', %s, true), set_config('statement_timeout', %s, true)",
                       [ms, ms])
        cursor.execute(sql, [FENCE_CLASS, ordered])
        cursor.execute("SELECT set_config('statement_timeout', %s, true)", [before])


def owners(keys):
    """``{key: appliance pk}`` for the keys whose appliance exists and isn't being removed (hub DB)."""
    from appliances.models import Appliance

    if not keys:
        return {}
    return dict(Appliance.objects.filter(key__in=list(keys), remove_requested_at__isnull=True)
                .values_list("key", "pk"))


def fenced(key, still, write):
    """Run ``write()`` (direct history writes for ``key``) in a history transaction under the shared
    fence, only if ``still()`` holds there. Returns whether it wrote."""
    with transaction.atomic(using=ALIAS):
        _fence([key])
        if not still():
            return False
        _follow_owners(owners([key]))
        write()
        return True


class FenceUnavailable(Exception):
    """The history fence couldn't be taken (history configured but its database didn't answer, or the
    lock wasn't granted): a change that needs it is refused, nothing changed."""


@contextmanager
def exclusive(keys, strict=False):
    """Hold the EXCLUSIVE fence of ``keys`` around a change of their appliances' connector or mapping
    (an unbind, a Keep, a rebind, a mapping save): open it before the hub transaction and leave the
    block only after that transaction committed. A history writer holding a ticket (a heartbeat in
    the buffer, a backfill) checks it under the shared fence, so it either committed before the change
    (accepted before the boundary) or sees the change and writes nothing. Best effort: with history
    off, or its database unreachable, the change goes ahead without it (nothing could be written
    there either).

    ``strict``: with history configured, a fence that can't be taken raises :class:`FenceUnavailable`
    before the block runs (nothing changed). For a change a writer must not race and that can wait: a
    mapping save. The others (an unbind, Keep, rebind, uninstall, admission) end or narrow what may be
    written and must not be blocked by a history outage; each writer re-checks its ticket under the
    shared fence and the hub rows, so a change made without the fence still stops it."""
    keys = sorted({k for k in keys if k})
    if not keys or not configured():
        yield
        return
    atomic = transaction.atomic(using=ALIAS)
    try:
        atomic.__enter__()
    except Exception as exc:  # noqa: BLE001 - history down: nothing writes there meanwhile
        log.info("history: fence not taken (%s)", exc)
        _drop_connection()
        if strict:
            raise FenceUnavailable(str(exc)) from exc
        atomic = None
    if atomic is None:
        yield
        return
    try:
        try:
            _fence(keys, shared=False, wait=FENCE_WAIT if strict else None)
        except Exception as exc:  # noqa: BLE001
            log.info("history: fence not taken (%s)", exc)
            if strict:
                raise FenceUnavailable(str(exc)) from exc
        yield
    except BaseException:
        atomic.__exit__(*sys.exc_info())
        raise
    else:
        try:
            atomic.__exit__(None, None, None)
        except Exception as exc:  # noqa: BLE001 - the change itself is committed
            log.info("history: releasing the fence: %s", exc)
            _drop_connection()


def _owned(key, pk, live):
    return pk is None or live.get(key) == pk


def _tickets_hold(tickets):
    """``{ticket: whether it still holds}`` (``appliances.bindings.still``), checked under the fence."""
    if not tickets:
        return {}
    from appliances import bindings

    return bindings.still_many(tickets)  # one query, however many tickets


def _hub_reads(deadline, keys, held):
    """``(owners(keys), _tickets_hold(held))`` read from the HUB database in one transaction of their
    own (one query each), every statement bounded by what is left of the flush's ``deadline``
    (:func:`_limit_hub`), so a hub table locked by something else can't hold a flush (and its rows) past
    the deadline: it raises, and the flush puts its rows back."""
    if not keys and not held:
        return {}, {}
    with transaction.atomic(using="default"), _limit_hub(connections["default"], deadline):
        live = owners(keys)
        tickets = _tickets_hold(held)
    return live, tickets


@contextmanager
def _limit_hub(conn, deadline):
    """The hub connection's statements in this block, each bounded by what is left of ``deadline``."""
    with _within(conn, deadline):
        yield


@contextmanager
def _within(conn, deadline):
    """EVERY statement ``conn`` runs in this block (the ORM's included: savepoints, get_or_create's
    select and insert) is first bounded by what is left of ``deadline``: ``lock_timeout`` and
    ``statement_timeout`` re-issued from the time remaining just before it (for the transaction only),
    and none starts once it has passed (:class:`WriteTimeout`). So the statements together, lock waits
    included, end by the deadline, however many there are.

    The COMMIT is inside the deadline too. Constraints are checked as each statement runs (``SET
    CONSTRAINTS ALL IMMEDIATE``), so a deferred foreign-key check can't wait at COMMIT outside every
    bound. When the block's transaction is the outermost one (it commits when the block ends), the
    bound is re-issued from the time left at the block's end, and NOT taken back: ``SET LOCAL``
    settings end with the transaction, so they govern the COMMIT. Only when a caller's transaction
    outlives the block (the block is nested; nothing commits at its end) are the settings in force
    before it put back.

    Must be entered inside the ``transaction.atomic`` it bounds."""
    if conn.vendor != "postgresql":
        if deadline - time.monotonic() <= 0:
            raise WriteTimeout(f"the write took more than {WRITE_TIMEOUT:.0f} s")
        yield
        return
    nested = len(getattr(conn, "atomic_blocks", ())) > 1  # a caller's transaction outlives this block
    state = {}

    def left_ms():
        left = deadline - time.monotonic()
        if left <= 0:
            raise WriteTimeout(f"the write took more than {WRITE_TIMEOUT:.0f} s")
        return f"{max(1, int(left * 1000))}ms"

    def arm(raw):
        ms = left_ms()
        if "before" not in state:
            raw.execute("SELECT current_setting('lock_timeout'), current_setting('statement_timeout')")
            state["before"] = raw.fetchone()
            raw.execute("SET CONSTRAINTS ALL IMMEDIATE")
        raw.execute("SELECT set_config('lock_timeout', %s, true), set_config('statement_timeout', %s, true)",
                    [ms, ms])

    def bound(execute, sql, params, many, context):
        arm(context["cursor"].cursor)  # the driver's cursor: not through this wrapper again
        return execute(sql, params, many, context)

    try:
        with conn.execute_wrapper(bound):
            yield
        if "before" in state and not nested:
            with conn.cursor() as cursor:
                arm(cursor.cursor)  # the COMMIT that follows: bounded by what is left
    finally:
        if "before" in state and nested:
            _unlimit(conn, state["before"])


def _unlimit(conn, before):
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT set_config('lock_timeout', %s, true), set_config('statement_timeout', %s, true)",
                           list(before))
            cursor.execute("SET CONSTRAINTS ALL DEFERRED")  # Django's foreign keys: INITIALLY DEFERRED
    except Exception:  # noqa: BLE001 - the transaction failed (or ended): its settings end with it
        pass


def ping():
    """Raise unless the history database answers (nothing to do when it isn't configured)."""
    if not configured():
        return
    try:
        with connections[ALIAS].cursor() as cursor:
            cursor.execute("SELECT 1")
    except Exception:
        _drop_connection()
        raise


def _series_id(identity):
    from .models import Series

    sid = _state.series_ids.get(identity)
    if sid is None:
        key, sensor, kind, unit, version = identity
        sid = Series.objects.get_or_create(appliance_key=key, sensor=sensor, kind=kind, unit=unit,
                                           mapping_version=version)[0].pk
        _state.series_ids[identity] = sid
    return sid


def flush(force=False):
    """Write a batch if one is due (or ``force``). Returns the number of rows written."""
    from .models import Event, Obs

    if not configured():
        return 0
    with _state.flush_lock:
        with _state.lock:
            now = _now()
            _prune(now)  # the age cap holds while nothing new arrives too
            pending = len(_state.obs) + len(_state.events)
            if not pending:
                return 0
            due = (pending >= BATCH_ROWS or _state.first_at is None
                   or now - _state.first_at >= BATCH_AGE)
            if not (force or due):
                return 0
            if _state.down_since is not None and now - _state.last_attempt < RETRY_EVERY:
                return 0
            _state.last_attempt = now
            take = min(WRITE_ROWS, MAX_BUFFER)
            obs = [_state.obs.popleft() for _ in range(min(take, len(_state.obs)))]
            events = [_state.events.popleft() for _ in range(min(take - len(obs), len(_state.events)))]
            _state.first_at = None if not (_state.obs or _state.events) else 0.0
            _state.inflight = len(obs) + len(events)
        try:
            dirty = {}
            # ONE deadline for the whole write: the fence, the hub reads and every history statement.
            deadline = time.monotonic() + WRITE_TIMEOUT
            # Every statement of it, on both databases, re-bounded from the time left just before it.
            with transaction.atomic(using=ALIAS), _within(connections[ALIAS], deadline):
                keys = {r[0][0] for r in obs} | {e[0] for e in events}
                _fence(keys)
                checked = {r[0][0] for r in obs if r[6] is not None} | {e[0] for e in events if e[6] is not None}
                # The hub reads (who owns each key, whether each ticket holds) run under the shared fence
                # (an exclusive change can't commit between them and the write), in their own hub-database
                # transaction bounded by what is left of the deadline (lock waits included).
                live, tickets = _hub_reads(deadline, checked,
                                           {r[7] for r in obs if r[7] is not None}
                                           | {e[7] for e in events if e[7] is not None})
                _follow_owners(live)
                # Expiry applies to rows in the write too: one buffered more than MAX_BUFFER_AGE ago (the
                # write was blocked that long) is dropped, counted, never written late.
                expired = _now() - MAX_BUFFER_AGE
                late = sum(1 for r in obs if r[-1] < expired) + sum(1 for e in events if e[-1] < expired)
                rows = []
                for identity, epoch, value, num, source, provenance, pk, held, queued in obs:
                    if queued < expired:
                        continue
                    if not _owned(identity[0], pk, live) or not tickets.get(held, True):
                        continue  # removed, the key belongs to another appliance now, or its connector changed
                    sid = _series_id(identity)
                    dirty[sid] = min(dirty.get(sid, epoch), epoch)
                    rows.append(Obs(series_id=sid, observed_at=_dt(epoch), value=value, num=num, source=source,
                                    provenance=provenance))
                Obs.objects.bulk_create(rows, ignore_conflicts=True, batch_size=1000)
                Event.objects.bulk_create(
                    [Event(appliance_key=k, kind=kind, observed_at=_dt(epoch), data=data, source=source,
                           provenance=provenance)
                     for k, kind, epoch, data, source, provenance, pk, held, queued in events
                     if queued >= expired and _owned(k, pk, live) and tickets.get(held, True)],
                    ignore_conflicts=True, batch_size=1000)
                if deadline - time.monotonic() <= 0:
                    raise WriteTimeout(f"the write took more than {WRITE_TIMEOUT:.0f} s")
        except Exception as exc:  # noqa: BLE001 - keep the rows and try again later
            with _state.lock:
                _state.obs.extendleft(reversed(obs))
                _state.events.extendleft(reversed(events))
                _state.inflight = 0
                _state.first_at = 0.0
                _prune()
                was_up = _state.down_since is None
                if was_up:
                    _state.down_since = time.time()
            _state.series_ids.clear()  # a restored database may have new ids
            _drop_connection()
            (log.warning if was_up else log.debug)("history: database unreachable, %d rows buffered: %s",
                                                    len(_state.obs) + len(_state.events), exc)
            return 0
        with _state.lock:
            if _state.down_since is not None:
                log.info("history: database reachable again after %.0f s", time.time() - _state.down_since)
            _state.down_since = None
            _state.inflight = 0
            if late:
                _state.dropped += late
                _state.dropped_unlogged += late
                _log_drops(_now())
            for sid, epoch in dirty.items():
                _state.dirty[sid] = min(_state.dirty.get(sid, epoch), epoch)
        return len(obs) + len(events) - late


class WriteTimeout(Exception):
    """A flush's write ran past :data:`WRITE_TIMEOUT`: abandoned (rolled back), its rows put back."""


def _drop_key_cache(key):
    """Forget the cached series ids (and their rollup state) of ``key``; the caller holds ``_state.lock``."""
    gone = set()
    for identity in [i for i in _state.series_ids if i[0] == key]:
        gone.add(_state.series_ids.pop(identity))
    for sid in gone:
        _state.dirty.pop(sid, None)
    for k in [k for k in _state.rolled if k[0] in gone]:
        del _state.rolled[k]


def _follow_owners(live):
    """Another process may have removed an appliance and a new one taken its key: series ids cached
    for the old appliance are dropped once the key's owner changes."""
    with _state.lock:
        for key, pk in live.items():
            prev = _state.key_pk.get(key)
            if prev is not None and prev != pk:
                _drop_key_cache(key)
            _state.key_pk[key] = pk


def _in_transaction():
    """Whether a history transaction is open here (not counting a test case's own)."""
    conn = connections[ALIAS]
    return any(not getattr(a, "_from_testcase", False) for a in conn.atomic_blocks)


def forget(appliance_key, still=None, appliance_pk=None):
    """Delete all of ``appliance_key``'s history, stored and buffered. Raises if the database is unreachable.

    The database goes first, under the key's exclusive fence (:func:`_fence`): a writer in any process
    either committed before (its rows go too) or runs after and sees the removal. When the database
    can't be reached nothing is purged. The caller has persisted the removal (``appliances.remove``).

    ``still()`` is checked INSIDE the exclusive fence, before anything is deleted: the key-scoped purge
    runs only while the removal it was started for still holds (the same appliance row, still marked).
    A finisher that read the key before another finisher removed the row, and a replacement took the
    key and wrote history, sees ``still()`` False here and deletes nothing (the replacement's writers
    take the shared fence, so none of its history can be in flight past this check). Returns whether
    it purged. ``appliance_pk`` scopes the in-memory buffer drop to that appliance's rows.

    Its own history transaction, committed before it returns (a failure to commit raises): never inside
    another one, whose commit could fail after the caller went on (:func:`exclusive` only logs that),
    so it refuses to run in one. Locks: the flush lock, then the key's fence, the order :func:`flush`
    takes them in."""
    from .models import Event, Series

    if configured() and _in_transaction():
        raise RuntimeError("history: forget() must commit on its own, not inside another transaction")
    with _state.flush_lock:
        if configured():
            with transaction.atomic(using=ALIAS):
                _fence([appliance_key], shared=False)
                if still is not None and not still():
                    return False
                Series.objects.filter(appliance_key=appliance_key).delete()
                Event.objects.filter(appliance_key=appliance_key).delete()
        elif still is not None and not still():
            return False

        def mine(key, pk):
            return key == appliance_key and (appliance_pk is None or pk is None or pk == appliance_pk)

        with _state.lock:
            _state.obs = deque(row for row in _state.obs if not mine(row[0][0], row[6]))
            _state.events = deque(row for row in _state.events if not mine(row[0], row[6]))
            for key in [k for k, v in _state.last.items() if mine(k[0], v[3])]:
                del _state.last[key]
            for key in [k for k in _state.paired if k[0] == appliance_key]:  # r4 L2: nothing waits on it
                _state.paired[key] = [w for w in _state.paired[key] if not mine(key[0], w[2])]
                if not _state.paired[key]:
                    del _state.paired[key]
            for key in [k for k in _state.held if k[0] == appliance_key]:
                _state.held[key] = [r for r in _state.held[key] if not mine(key[0], r[6])]
                if not _state.held[key]:
                    del _state.held[key]
            if appliance_pk is None or _state.key_pk.get(appliance_key) in (None, appliance_pk):
                _drop_key_cache(appliance_key)
                _state.key_pk.pop(appliance_key, None)
        return True


def down_since(now=None):
    """When the history database became unreachable, once that has lasted :data:`DOWN_GRACE`; else None."""
    since = _state.down_since
    if since is None or not enabled():
        return None
    if (now or time.time()) - since < DOWN_GRACE:
        return None
    return _dt(since)


def status():
    """The buffer: rows not yet written (waiting, or in a write that may still fail and put them back),
    rows dropped over the cap since the hub started, and the outage."""
    with _state.lock:
        buffered = len(_state.obs) + len(_state.events) + _state.inflight
    return {"enabled": enabled(), "buffered": buffered, "dropped": _state.dropped,
            "down_since": _dt(_state.down_since) if _state.down_since else None}


# -- rollups and retention ----------------------------------------------------------------------------

def _aggregates(points, start, end, size):
    """Time-weighted aggregates per bucket from ``points`` ([(epoch, num or None)], sorted)."""
    out = []
    for b in range(start, end, size):
        be = b + size
        total = cov = 0.0
        lo = hi = last = None
        for i, (t, v) in enumerate(points):
            if t >= be:
                break
            if v is None:
                continue
            nxt = points[i + 1][0] if i + 1 < len(points) else math.inf
            s, e = max(t, b), min(nxt, t + MAX_HOLD, be)
            if e <= s:
                continue
            total += v * (e - s)
            cov += e - s
            lo = v if lo is None else min(lo, v)
            hi = v if hi is None else max(hi, v)
            last = v
        if cov > 0:
            out.append((b, total / cov, lo, hi, last, round(cov), cov < size - 0.5))
    return out


def _rollup_series(sid, step, start, end):
    from .models import Agg1m, Agg15m, Obs

    size = STEPS[step]
    points = [(at.timestamp(), num) for at, num in
              Obs.objects.filter(series_id=sid, observed_at__gte=_dt(start - MAX_HOLD), observed_at__lt=_dt(end))
              .order_by("observed_at").values_list("observed_at", "num")]
    if not points:
        return False
    model = Agg1m if step == "1m" else Agg15m
    rows = [model(series_id=sid, bucket=_dt(b), mean=mean, min=lo, max=hi, last=last, coverage=cov, gap=gap)
            for b, mean, lo, hi, last, cov, gap in _aggregates(points, start, end, size)]
    if rows:
        model.objects.bulk_create(rows, update_conflicts=True, unique_fields=["series", "bucket"],
                                  update_fields=["mean", "min", "max", "last", "coverage", "gap"])
    return True


def rollup(now=None):
    """Bring the 1m and 15m aggregates up to the last closed bucket."""
    from .models import Obs, Series

    now = now or time.time()
    if not _state.seeded:
        recent = (Obs.objects.filter(observed_at__gte=_dt(now - WATERMARK - MAX_HOLD))
                  .values_list("series_id", flat=True).distinct())
        with _state.lock:
            for sid in recent:
                _state.dirty[sid] = min(_state.dirty.get(sid, now), now - WATERMARK)
        _state.seeded = True
    with _state.lock:
        dirty, _state.dirty = _state.dirty, {}
    numeric = set(Series.objects.filter(pk__in=set(dirty) | {sid for sid, _ in _state.rolled},
                                        kind__in=["num", "bool"]).values_list("pk", flat=True))
    for sid in numeric:
        for step, size in STEPS.items():
            end = _floor(now, size)
            floor_start = end - WATERMARK
            start = _state.rolled.get((sid, step), floor_start)
            if sid in dirty:
                start = min(start, _floor(dirty[sid], size))
            start = max(start, floor_start)
            if start >= end:
                continue
            if _rollup_series(sid, step, start, end):
                _state.rolled[(sid, step)] = end
            else:
                _state.rolled.pop((sid, step), None)


def retention(now=None):
    """Delete ``obs`` and ``agg_1m`` rows older than :data:`RETENTION`. Returns rows deleted."""
    from .models import Agg1m, Obs

    cut = _dt(now or time.time()) - RETENTION
    deleted = 0
    for model, field in ((Obs, "observed_at"), (Agg1m, "bucket")):
        while True:
            ids = list(model.objects.filter(**{f"{field}__lt": cut}).values_list("pk", flat=True)[:DELETE_BATCH])
            if not ids:
                break
            deleted += model.objects.filter(pk__in=ids).delete()[0]
    return deleted


def heartbeats(now=None):
    """Re-record unchanged current values of appliances whose source is alive, every :data:`HEARTBEAT`.

    Only appliances with a connector. Liveness, source, mapping version and the appliance's ticket
    (binding, install, image and mapping version) come from ONE query, so a heartbeat never pairs one
    connector's liveness with another's ticket. The ticket isn't checked here: :func:`flush` writes the
    row only if it still holds under the fence a connector or mapping change takes (:func:`exclusive`)."""
    from appliances import bindings
    from appliances.models import CurrentValue

    now = now or time.time()
    rows = (bindings._tickets("appliance__key", "appliance__type", "appliance__mapping__source")
            .filter(appliance__mapping__approved_at__isnull=False, appliance__mapping__version__gt=0,
                    appliance__mapping__alive_at__gte=now - ALIVE_WITHIN)
            .exclude(appliance__mapping__source=""))
    alive = {}
    for row in rows:
        held = bindings._to_ticket(row)
        key, type_id, source = row[8:11]
        if held.binding is None or held.image is None:
            continue
        alive[held.appliance] = (key, type_id, source, held)
    by_appliance = {}
    for cv in CurrentValue.objects.filter(appliance_id__in=list(alive)):
        by_appliance.setdefault(cv.appliance_id, {})[cv.sensor] = cv.value
    for pk, values in by_appliance.items():
        key, type_id, source, held = alive[pk]
        due = {}
        for s, v in values.items():
            last = _state.last.get((key, s))
            at = last[1] if last is not None and last[3] == pk else 0.0
            if now - at >= HEARTBEAT:
                due[s] = v
        if not due:
            continue
        ingest(key, due, now, source, units=units_for(type_id), mapping_version=held.version,
               appliance_pk=pk, ticket=held)


def units_for(type_id):
    from bdh_sdk import appliances as ap

    try:
        return {s: d.unit or "" for s, d in ap.get_type(type_id).sensors.items()}
    except ValueError:
        return {}


def tick(now=None):
    """Heartbeats every call; rollups every :data:`ROLLUP_EVERY`, retention every :data:`RETENTION_EVERY`."""
    if not enabled():
        return
    now = now or time.time()
    _guarded("heartbeats", heartbeats, now)
    if _state.down_since is not None:
        return
    if now - _state.last_rollup >= ROLLUP_EVERY:
        _state.last_rollup = now
        _guarded("flush", lambda _now: flush(force=True), now)
        _guarded("rollup", rollup, now)
    if now - _state.last_retention >= RETENTION_EVERY:
        _state.last_retention = now
        n = _guarded("retention", retention, now)
        if n:
            log.info("history: retention deleted %d rows", n)


def _guarded(name, job, now):
    try:
        return job(now)
    except Exception:  # noqa: BLE001 - one job failing mustn't stop the others
        log.exception("history: %s failed", name)
        _drop_connection()
        return None


# -- reading ----------------------------------------------------------------------------------------

def series_values(appliance_key, sensor, since, until, step=None):
    """One sensor's history between ``since`` and ``until`` (datetimes).

    ``step=None`` returns raw observations ``[(observed_at, value)]`` and is
    capped at :data:`MAX_OBS_RANGE`; ``"1m"``/``"15m"`` return aggregate dicts.
    """
    from .models import Agg1m, Agg15m, Obs

    if until <= since:
        return []
    if step is None:
        if until - since > MAX_OBS_RANGE:
            raise ValueError(f"raw history is limited to {MAX_OBS_RANGE.days} days per query")
        return list(Obs.objects.filter(series__appliance_key=appliance_key, series__sensor=sensor,
                                       observed_at__gte=since, observed_at__lt=until)
                    .order_by("observed_at").values_list("observed_at", "value"))
    if step not in STEPS:
        raise ValueError(f"step must be one of {', '.join(STEPS)}")
    model = Agg1m if step == "1m" else Agg15m
    return list(model.objects.filter(series__appliance_key=appliance_key, series__sensor=sensor,
                                     bucket__gte=since, bucket__lt=until).order_by("bucket")
                .values("bucket", "mean", "min", "max", "last", "coverage", "gap", "low_res"))


def iter_series(appliance_key, sensor, since, until, newest_first=False, chunk_size=2000, limit=None,
                max_range=MAX_OBS_RANGE):
    """Raw observations ``(observed_at, value)`` with ``since <= observed_at <= until`` (both inclusive), streamed
    through a server-side cursor so a long range is never one list (M8 plan §2.2). ``newest_first`` reads
    backwards from ``until``; ``limit`` caps the rows in SQL (``LIMIT``), so a capped read never scans past it.
    At most ``max_range`` (:data:`MAX_OBS_RANGE`; a caller may add a small pairing window to it)."""
    from .models import Obs

    if until < since or limit == 0:
        return iter(())
    if until - since > max_range:
        raise ValueError(f"raw history is limited to {MAX_OBS_RANGE.days} days per query")
    order = ("-observed_at", "-pk") if newest_first else ("observed_at", "pk")
    qs = (Obs.objects.filter(series__appliance_key=appliance_key, series__sensor=sensor,
                             observed_at__gte=since, observed_at__lte=until)
          .order_by(*order).values_list("observed_at", "value"))
    if limit is not None:
        qs = qs[:limit]
    return qs.iterator(chunk_size=chunk_size)


def value_before(appliance_key, sensor, at, within):
    """The newest observation strictly before ``at`` and no older than ``within`` (a timedelta), or None."""
    from .models import Obs

    return (Obs.objects.filter(series__appliance_key=appliance_key, series__sensor=sensor,
                               observed_at__lt=at, observed_at__gte=at - within)
            .order_by("-observed_at").values_list("observed_at", "value").first())


def events(appliance_key, since, until, kinds=None):
    from .models import Event

    q = Event.objects.filter(appliance_key=appliance_key, observed_at__gte=since, observed_at__lt=until)
    if kinds:
        q = q.filter(kind__in=list(kinds))
    return list(q.order_by("observed_at").values("kind", "observed_at", "data", "source", "provenance"))


def latest_events(appliance_key, kinds, limit):
    """The newest ``limit`` events of ``kinds``, newest first (a bounded read for lists that page)."""
    from .models import Event

    q = Event.objects.filter(appliance_key=appliance_key, kind__in=list(kinds))
    return list(q.order_by("-observed_at", "-pk").values("kind", "observed_at", "data", "source")[:limit])
