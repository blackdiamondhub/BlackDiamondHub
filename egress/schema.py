"""The strict shape of a ``gateway.egress_report`` chunk.

Checked whole before any database work: one bad field rejects the chunk
(422), which the gateway records as lost and never resends. Nothing here
echoes a value back, so a name can't end up in a log through an error.
"""
import ipaddress
import re

from . import names as N
from .models import KINDS, OUTCOMES, THROTTLED

MAX_ROWS = 2000
MAX_LOST = 64
MAX_INT = 2 ** 53
HOUR = 3600
# A row can wait in the gateway's live table while the hub is away, then up
# to 24 h in its outbox: hours this old are still real traffic.
ROW_PAST = 8 * 24 * HOUR
FUTURE = 5 * 60
CHUNK_PAST = 25 * HOUR

BOOT = re.compile(r"^[0-9a-f]{32}$")
REV = re.compile(r"^[0-9a-z._-]{0,64}$")
INSTALL = re.compile(r"^(?:[0-9a-f]{16})?$")
DIGEST = re.compile(r"^(?:sha256:[0-9a-f]{64})?$")
VERSION = re.compile(r"^[A-Za-z0-9.+!_-]{0,64}$")
STAT_KEY = re.compile(r"^[a-z_]{1,32}$")

ENVELOPE = frozenset({"v", "boot", "seq", "sealed_at", "rev", "overflow", "spill", "lost", "stats", "paused", "rows"})
ROW = frozenset({"hour", "app", "install", "version", "digest", "kind", "host", "sni", "port", "outcome", "addrs",
                 "conns", "up", "down", "first", "last", "mismatch", "ech"})
SPILL = frozenset({"conns", "up", "down"})
LOST = frozenset({"from", "to", "rows", "conns"})


class Invalid(ValueError):
    """The chunk doesn't fit the contract; the message names the field, never its value."""


def _int(value, lo=0, hi=MAX_INT):
    return type(value) is int and lo <= value < hi


def _counts(obj, keys, what):
    if not isinstance(obj, dict) or set(obj) != keys or not all(_int(obj[k]) for k in keys):
        raise Invalid(what)


def _addr(value):
    if not isinstance(value, str) or N.canonical_ip(value) != value:
        return False
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def _str(value, check):
    """``check(value)`` for a string only: anything else (a list, a dict, a
    number) is invalid, never a TypeError out of a set lookup."""
    return type(value) is str and bool(check(value))


def row(r, now):
    """Raise Invalid unless ``r`` is a well-formed row. Its age is not checked
    here: see ``in_window`` (a row out of the window is dropped on its own,
    counted as lost, and doesn't sink the rest of its chunk)."""
    if not isinstance(r, dict) or set(r) != ROW:
        raise Invalid("row keys")
    hour = r["hour"]
    if not _int(hour):
        raise Invalid("row hour")
    if not _str(r["app"], N.valid_app):
        raise Invalid("row app")
    for key, pattern in (("install", INSTALL), ("digest", DIGEST), ("version", VERSION)):
        if not _str(r[key], pattern.match):
            raise Invalid(f"row {key}")
    if not _str(r["kind"], KINDS.__contains__):
        raise Invalid("row kind")
    if not _str(r["outcome"], OUTCOMES.__contains__):
        raise Invalid("row outcome")
    for key in ("host", "sni"):
        if not _str(r[key], N.valid_recorded):
            raise Invalid(f"row {key}")
    port = r["port"]
    if not _int(port, 0, 65536):
        raise Invalid("row port")
    # Port 0 only where no destination was read: an (other) row (a cap's
    # fold, or a connection slowed down before its request was read) or an
    # (invalid) one (a request whose target didn't parse).
    if port == 0 and r["host"] not in (N.OTHER, N.INVALID):
        raise Invalid("row port")
    addrs = r["addrs"]
    if not isinstance(addrs, list) or len(addrs) > 8 or not all(_addr(a) for a in addrs):
        raise Invalid("row addrs")
    for key in ("conns", "up", "down"):
        if not _int(r[key]):
            raise Invalid(f"row {key}")
    first, last = r["first"], r["last"]
    start = hour * HOUR
    if not (_int(first) and _int(last) and first <= last and start - HOUR <= first and last < start + 2 * HOUR):
        raise Invalid("row first/last")
    for key in ("mismatch", "ech"):
        if type(r[key]) is not bool:
            raise Invalid(f"row {key}")
    if r["outcome"] == THROTTLED:
        # Count-only: a slowed-down connection never got as far as a name,
        # an address or a byte.
        if (r["kind"] != "proxy" or r["host"] != N.OTHER or r["sni"] != N.OTHER or port != 0 or addrs
                or r["up"] or r["down"] or r["mismatch"] or r["ech"]):
            raise Invalid("row throttled")


def in_window(r, now):
    """The 8-day rule, per row: an hour this old (or this far ahead) isn't
    stored. Kept apart from ``row`` so one stale row costs only itself."""
    return (now - ROW_PAST) // HOUR <= r["hour"] <= (now + HOUR) // HOUR


def envelope(env, now):
    """Raise Invalid unless ``env`` is a well-formed chunk sealed around ``now`` (epoch seconds)."""
    if not isinstance(env, dict) or set(env) != ENVELOPE:
        raise Invalid("envelope keys")
    if env["v"] != 1 or type(env["v"]) is not int:
        raise Invalid("v")
    if not _str(env["boot"], BOOT.match):
        raise Invalid("boot")
    if not _int(env["seq"]):
        raise Invalid("seq")
    if not _int(env["sealed_at"]) or not now - CHUNK_PAST <= env["sealed_at"] <= now + FUTURE:
        raise Invalid("sealed_at")
    if not _str(env["rev"], REV.match):
        raise Invalid("rev")
    if not _int(env["overflow"], 0, 10 ** 9 + 1):
        raise Invalid("overflow")
    # The gateway sends the spill totals once, on the chunk that carries
    # them; every other chunk has ``{}``.
    if env["spill"] != {}:
        _counts(env["spill"], SPILL, "spill")
    lost = env["lost"]
    if not isinstance(lost, list) or len(lost) > MAX_LOST:
        raise Invalid("lost")
    for entry in lost:
        _counts(entry, LOST, "lost")
        if entry["from"] > entry["to"]:
            raise Invalid("lost")
    stats = env["stats"]
    if not isinstance(stats, dict) or len(stats) > 32 or not all(
            isinstance(k, str) and STAT_KEY.match(k) and _int(v) for k, v in stats.items()):
        raise Invalid("stats")
    if type(env["paused"]) is not bool:
        raise Invalid("paused")
    rows = env["rows"]
    if not isinstance(rows, list) or len(rows) > MAX_ROWS:
        raise Invalid("rows")
    for r in rows:
        row(r, now)
