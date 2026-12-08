"""``appliances.history`` shapes (M8 plan §2.2): PR2's ``last`` points, M6's ``changes`` segments and the
feeder's ``feeds``. Pure functions over observations already read; :mod:`.consumer` reads them, bounded.

Times are epoch seconds. A value holds until the next observation for at most ``limit`` seconds (the
history store's own hold, :data:`appliance_history.store.MAX_HOLD`: an unchanged value is re-recorded
every ``HEARTBEAT`` while its source is alive, so a longer silence is a gap, never a bridged value).
"""
import math

#: The most raw rows one call reads (plan §2.2): more is ``truncated``, newest kept.
ROW_CAP = 50_000
#: How long after a feed's report its portions may still arrive in a later report.
PORTIONS_WITHIN = 60.0


def points(rows, since, until, step, max_points):
    """PR2's shape: ``[[t, v]]`` raw, or each ``step`` bucket's last value at the bucket's end. Buckets with
    no rows are left out (the app draws a gap). ``(points, truncated)``."""
    pts = [[t, v] for t, v in rows]
    if step is not None:
        buckets = {}
        for t, v in pts:
            end = since + (math.floor((t - since) / step) + 1) * step
            buckets[min(end, until)] = v
        pts = [[t, buckets[t]] for t in sorted(buckets)]
    return pts[-max_points:], len(pts) > max_points


def segments(rows, since, until, limit, before=None):
    """M6's ``changes`` shape: ``[[start, end, value]]`` covering ``since..until`` with no overlap, ``value``
    None where unknown.

    - ``before``: the last observation ``(t, v)`` at or before ``since``. It opens the first segment at
      ``since`` only when it is within ``limit``; otherwise the range starts unknown.
    - A segment ends at the next observation with a different value; equal values merge.
    - An observation more than ``limit`` after the previous one closes the previous segment at
      ``prev + limit``, unknown up to the new one.
    - The last segment ends at ``min(until, last + limit)``, then unknown to ``until``.
    """
    out = []

    def push(start, end, value):
        if end <= start:
            return
        if out and out[-1][2] == value and out[-1][1] == start:
            out[-1][1] = end
        else:
            out.append([start, end, value])

    cur_start, cur_val, last = since, None, None
    if before is not None and since - before[0] <= limit:
        cur_val, last = before[1], before[0]
    for t, v in rows:
        if t < since or t > until:
            continue
        if cur_val is not None and last is not None and t - last > limit:
            push(cur_start, last + limit, cur_val)
            cur_start, cur_val = last + limit, None
        if v != cur_val:
            push(cur_start, t, cur_val)
            cur_start, cur_val = t, v
        last = t
    if cur_val is not None and last is not None:
        end = min(until, last + limit)
        push(cur_start, end, cur_val)
        push(end, until, None)
    else:
        push(cur_start, until, None)
    return out


def feeds(fed, portions, since, until, before=None, limit=900.0):
    """The feeder's feeds in ``since..until``: ``[[last_fed_at, portions|None]]``, oldest first.

    ``fed``: observations ``(t, last_fed_at)``; each new ``last_fed_at`` (to the second) is one feed, first
    reported at ``t``. ``before``: the ``last_fed_at`` known before the range (not a new feed).
    ``portions``: observations ``(t, last_fed_portions)``. A feed's portions are the ones reported with it
    (the same ``t``), else the first reported within :data:`PORTIONS_WITHIN` after it, else the value held
    at ``t`` (the store records an unchanged value only every heartbeat, so a feed of the same size as the
    last one has no row of its own) when it is within ``limit``; otherwise unknown.
    Days are the app's to bucket, in the site time zone the view gives (by ``last_fed_at``)."""
    seen = set()
    if before is not None and _num(before) is not None:
        seen.add(int(_num(before)))
    first = []
    for t, v in fed:
        at = _num(v)
        if at is None:
            continue
        sec = int(at)
        if sec in seen:
            continue
        seen.add(sec)
        if since <= at <= until:
            first.append((sec, t))
    portions = sorted((t, _num(v)) for t, v in portions if _num(v) is not None)
    out = []
    for sec, t in sorted(first):
        out.append([sec, _portions_for(portions, t, limit)])
    return out


def _portions_for(portions, t, limit):
    same = [v for pt, v in portions if pt == t]
    if same:
        return same[-1]
    later = [v for pt, v in portions if t < pt <= t + PORTIONS_WITHIN]
    if later:
        return later[0]
    held = [(pt, v) for pt, v in portions if t - limit <= pt < t]
    return held[-1][1] if held else None


def _num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return v
