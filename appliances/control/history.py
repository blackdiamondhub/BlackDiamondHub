"""``appliances.history`` shapes (M8 plan §2.2): PR2's ``last`` points, M6's ``changes`` segments and the
feeder's ``feeds``. Pure functions over observations already read; :mod:`.consumer` reads them, bounded.

Times are epoch seconds. A value holds until the next observation for at most ``limit`` seconds: the
appliance's live-state freshness (:func:`appliances.rules.freshness`), so a chart calls a value current
exactly as long as the live state does (:func:`hold`).
"""
import math

#: The most raw rows one call reads (plan §2.2): more is ``truncated``, newest kept.
ROW_CAP = 50_000
#: How long after a feed's report its portions may still arrive in a later report.
PORTIONS_WITHIN = 60.0
#: The longest gap between two history rows of a healthy, unchanged value: the store re-records it every
#: ``HEARTBEAT`` on the worker's tick (30 s), so a heartbeat can land up to a tick late.
HEARTBEAT_SPACING = 300.0 + 60.0


def hold(freshness):
    """How long a chart holds a value: the live state's ``freshness``. The live state keeps an unchanged value
    current while its stream is alive; the history store shows that only as a heartbeat row every
    :data:`HEARTBEAT_SPACING` at most, so a shorter freshness would break a healthy flat stretch into gaps the
    live state never shows. Never less than that spacing."""
    return max(float(freshness), HEARTBEAT_SPACING)


def points(rows, origin, until, step, max_points):
    """PR2's shape: ``[[t, v]]`` raw, or each ``step`` bucket's last value at the bucket's end. The bucket grid
    starts at ``origin`` (the requested ``since``), whatever range the rows cover, so a truncated answer's
    buckets line up with an untruncated one's (a bucket the cut runs through still ends with its newest value,
    which is kept). Buckets with no rows are left out (the app draws a gap). ``(points, truncated)``."""
    pts = [[t, v] for t, v in rows]
    if step is not None:
        buckets = {}
        for t, v in pts:
            end = origin + (math.floor((t - origin) / step) + 1) * step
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


def feeds(fed, portions, since, until, before=None):
    """The feeder's feeds in ``since..until``: ``[[last_fed_at, portions|None]]``, oldest first.

    ``fed``: observations ``(t, last_fed_at)``, oldest first; each new ``last_fed_at`` (to the second) is one
    feed, first reported at ``t``. ``before``: the ``last_fed_at`` known before the range (not a new feed).
    ``portions``: observations ``(t, last_fed_portions)``, oldest first. Each portions row belongs to at most
    one feed: the latest feed first reported at or before it, if it is within :data:`PORTIONS_WITHIN` of it.
    A row reported with a feed (the same ``t``) is that feed's alone; a feed with one never takes a later row.
    A feed takes at most one row (its first); a feed whose window only holds rows that belong to a later feed
    stays unknown (plan §2.2), never an earlier or a later feed's. One linear merge of the two streams.
    ``fed`` may run past ``until`` (the caller reads to ``until`` + PORTIONS_WITHIN): every feed pairs, then
    only those reported by ``until`` whose ``last_fed_at`` is in ``since..until`` are answered.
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
        first.append((t, sec))  # every new feed is a pairing candidate, in range or not (r4 M1)
    first.sort()
    known = [(t, v) for t, v in portions if _num(v) is not None]
    known.sort(key=lambda p: p[0])
    value, own, took = [None] * len(first), [False] * len(first), [False] * len(first)
    k = -1  # the latest feed first reported at or before the row
    for t, v in known:
        while k + 1 < len(first) and first[k + 1][0] <= t:
            k += 1
        if k < 0:
            continue
        ft = first[k][0]
        if t == ft:  # reported with it: its own (the last such row, as reported)
            value[k], own[k] = v, True
        elif t <= ft + PORTIONS_WITHIN and not own[k] and not took[k]:
            value[k], took[k] = v, True
    # Only after pairing: the feeds reported by ``until`` that happened in ``since..until``. A feed just past
    # either edge still owned its rows above, so none of them went to a feed in range (r4 M1).
    out = [[sec, value[i]] for i, (t, sec) in enumerate(first) if t <= until and since <= sec <= until]
    out.sort(key=lambda f: f[0])
    return out


def _num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return v
