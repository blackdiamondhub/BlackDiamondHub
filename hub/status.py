"""Runs app status and shortcut hooks for the homepage.

Hooks are called in a shared thread pool with a deadline, so one slow or
broken app can't hold up the homepage. Results are cached; when a hook fails
or times out the last good result is served marked ``stale``.

The homepage also serves the last good result straight away while a slow
hook refreshes in the background (marked ``refreshing``), so returning to it
after a while in another app doesn't wait on every hook.
"""
import inspect
import logging
import math
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from importlib import import_module

from bdh_sdk.hooks import countdown
from django.core.cache import cache
from django.db import close_old_connections
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from . import quick
from .modes import plugins
from .plugins import (
    ALL_MODES, GUEST, INFO, STATUS_LEVELS, WARN,
    Action, Card, Reading, Shortcut, Status, StatusRow, Stay,
)

logger = logging.getLogger(__name__)

STATUS_TTL = 60
# Fastest a status may ask the homepage to poll (Status.refresh).
MIN_REFRESH = 2
SHORTCUTS_TTL = 60
STAY_TTL = 60
CARD_TTL = 60
LAST_GOOD_TTL = 6 * 3600
TIMEOUT = 6.0
# Every homepage request waits on the stay hook, so give up on it sooner.
STAY_TIMEOUT = 3.0
# How long the homepage waits for a hook before serving its last good result.
REFRESH_GRACE = 0.3

_SLUG = re.compile(r"[-a-zA-Z0-9_]+")

_executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="hub-hook")
_inflight = {}
_inflight_lock = threading.Lock()

# Status revisions (#542). A tile button bumps its app's revision before and
# after it runs; each status carries the revision its hook started under, so
# the home page knows which status was read after its press. In memory: the
# tile endpoint and the homepage polls are served by ONE process (the web
# daphne in docker/entrypoint.sh, "One daphne, several listeners"). Serving
# them from several processes or workers needs a shared counter instead;
# hub/tests/test_status_rev.py fails if the entrypoint changes that.
# EPOCH is new per process, so a restart is a reset the page can recognise.
EPOCH = secrets.token_hex(8)
_REV = {}
_REV_LOCK = threading.Lock()


def bump(plugin_id):
    """Advance ``plugin_id``'s revision; returns ``(EPOCH, n)`` for this caller."""
    with _REV_LOCK:
        n = _REV.get(plugin_id, 0) + 1
        _REV[plugin_id] = n
        return EPOCH, n


def current_rev(plugin_id):
    with _REV_LOCK:
        return EPOCH, _REV.get(plugin_id, 0)


def rev_value(rev):
    """The JSON form of a revision."""
    return {"epoch": rev[0], "n": rev[1]} if rev else None


# Status invalidation (M8 plan §2.10). Something the app's status depends on
# changed outside the app (an appliance verdict or incident, a share, a grant,
# the app asked): its cached lines are dropped and its last good line for each
# mode is marked ``invalidated``, so the homepage shows the hub's generic
# "Checking..." line instead of the old text until the app answers again. A
# sleeping app is not woken for it here (broker/wake.py decides that). Kept
# apart from the tile-button revision above so a press never shows
# "Checking...". In memory like _REV, and for the same reason (one process
# serves the homepage, the broker and the appliances feed); a restart empties
# the cache, so an invalidated line is never restored as good.
_INV = {}
# Held across an invalidation (counter, fresh delete, last good mark) and across
# every status cache write in _run_hook (its check of the counter and the write):
# a write either lands before an invalidation, which then marks it, or sees the
# new counter and publishes nothing fresh. Reentrant: _inv() is called under it.
_INV_LOCK = threading.RLock()
CHECKING_TEXT = "Checking\u2026"
# How long the homepage keeps serving an invalidated line from a sleeping app
# before it asks again.
CHECKING_TTL = 10
_MODES = (None, *sorted(ALL_MODES))


def _inv(plugin_id, mode):
    with _INV_LOCK:
        return _INV.get((plugin_id, mode), 0)


def invalidate(app_ids, reason="", modes=None):
    """Drop the cached status of each app in ``app_ids`` for ``modes`` (default
    every mode) and mark its last good line invalidated (rendered "Checking...").

    A pull already running when this is called is never cached as fresh: it may
    have read the state from before the change. Returns the ids touched."""
    modes = _MODES if modes is None else tuple(modes)
    done = []
    for plugin_id in dict.fromkeys(app_ids):
        if not plugin_id:
            continue
        stamp = _stamp(plugin_id)
        for mode in modes:
            with _INV_LOCK:
                _INV[(plugin_id, mode)] = _INV.get((plugin_id, mode), 0) + 1
                cache.delete(_fresh_key("status", plugin_id, mode, stamp))
                last_key = _last_key("status", plugin_id, mode, stamp)
                last = cache.get(last_key)
                if last is not None and not last.get("invalidated"):
                    cache.set(last_key, {**last, "invalidated": True}, last.get("keep") or LAST_GOOD_TTL)
        done.append(plugin_id)
    if done:
        logger.info("status invalidated for %s (%s)", ", ".join(done), reason or "unspecified")
    return done


class ShortcutNotFound(Exception):
    pass


class ActionNotFound(Exception):
    pass


def _resolve(path):
    if path.startswith("remote:"):
        from broker.remote import hook

        return hook(path)
    module_path, _, attr = path.rpartition(".")
    return getattr(import_module(module_path), attr)


def _converted(result):
    """A container app's hook result, already in the hub's JSON shape."""
    from broker.remote import Converted

    return isinstance(result, Converted)


def _image_url(url):
    """``url`` if the screen's browser may load it as an image, else ""."""
    url = str(url or "")
    return url if re.match(r"(https?://|/(?!/))", url) else ""


# The hub's copy of the SDK's wire rules for actions and row steppers
# (bdh_sdk.hooks.clean_action / clean_stepper, SDK 0.65). The hub pins an
# older SDK, so it checks what it receives itself; hub/tests/status_vectors.json
# is the SDK's table of test vectors, run against both.
STEPPER_TEXT_MAX = 8
STEPPER_MAX_ACTIONS = 2
_ROW_TEXT = ("title", "detail", "icon", "image", "art", "badge")


def clean_action(d):
    """The wire form of one action dict, or None when it breaks a rule."""
    if not isinstance(d, dict):
        return None
    aid, icon, label = d.get("id"), d.get("icon", ""), d.get("label", "")
    primary, disabled = d.get("primary", False), d.get("disabled", False)
    if not isinstance(aid, str) or not _SLUG.fullmatch(aid):
        return None
    if not isinstance(icon, str) or not isinstance(label, str):
        return None
    if type(primary) is not bool or type(disabled) is not bool:
        return None
    out = {"id": aid, "icon": icon, "label": label, "primary": primary}
    if disabled:
        out["disabled"] = True
    return out


def clean_stepper(d, row_action_ids):
    """The wire form of a row's stepper, or None (the row is kept without it)."""
    if not isinstance(d, dict):
        return None
    ids = list(row_action_ids)
    if len(ids) > STEPPER_MAX_ACTIONS:
        return None
    down, up = clean_action(d.get("down")), clean_action(d.get("up"))
    text, icon = d.get("text"), d.get("icon", "")
    if down is None or up is None or down["id"] == up["id"]:
        return None
    if down["id"] in ids or up["id"] in ids:
        return None
    if not isinstance(text, str) or len(text) > STEPPER_TEXT_MAX or not isinstance(icon, str):
        return None
    return {"down": down, "up": up, "text": text, "icon": icon}


def _action_dict(a):
    if not isinstance(a, Action):
        raise TypeError(f"status action is {type(a).__name__}")
    # No coercion: clean_action rejects a non-bool primary or disabled.
    return {"id": a.id, "icon": a.icon, "label": a.label, "primary": a.primary,
            "disabled": getattr(a, "disabled", False)}


def _actions_value(actions):
    items = []
    for a in actions:
        item = clean_action(_action_dict(a))
        if item is None:
            logger.warning("Skipping status action with invalid id %r", a.id)
            continue
        items.append(item)
    return items


def _stepper_value(row, action_ids):
    """An in-process row's stepper (duck-typed: the pinned SDK may predate Stepper)."""
    s = getattr(row, "stepper", None)
    if s is None:
        return None
    try:
        d = {"down": _action_dict(s.down), "up": _action_dict(s.up),
             "text": s.text, "icon": getattr(s, "icon", "")}
    except (AttributeError, TypeError):
        d = None
    out = clean_stepper(d, action_ids)
    if out is None:
        logger.warning("Skipping invalid stepper on status row %r", row.id)
    return out


def _clean_countdown(d, key):
    """Drop ``<key>_tpl``/``ends_at`` unless they make a countdown the screen can tick."""
    tpl, ends = d.get(f"{key}_tpl"), d.get("ends_at")
    try:  # a huge int (10**309) overflows isfinite: invalid, not a failed status
        ok = (isinstance(tpl, str) and "{left}" in tpl and type(ends) in (int, float)
              and math.isfinite(ends))
    except (OverflowError, TypeError, ValueError):
        ok = False
    if not ok:
        if f"{key}_tpl" in d or "ends_at" in d:
            logger.warning("Ignoring invalid countdown on status %s", key)
        d.pop(f"{key}_tpl", None)
        d.pop("ends_at", None)


def clean_remote_status(value):
    """A container app's status dict with invalid rows, actions, steppers and
    countdowns left out (an invalid stepper drops only itself, never its row).
    A status that isn't an object raises, so the hook counts as failed and the
    tile keeps its last good status."""
    if value is None:
        return None
    if not isinstance(value, dict):
        logger.warning("Rejecting status that is %s, not an object", type(value).__name__)
        raise TypeError(f"status is {type(value).__name__}")
    if "text" in value and not isinstance(value["text"], str):
        del value["text"]
    _clean_countdown(value, "text")
    if "rows" in value:
        rows = []
        for row in value["rows"] if isinstance(value["rows"], list) else ():
            if not isinstance(row, dict) or not isinstance(row.get("id"), str) \
                    or not _SLUG.fullmatch(row["id"]):
                continue
            # Text fields the tile draws: anything but text is left out.
            for key in _ROW_TEXT:
                if key in row and row[key] is not None and not isinstance(row[key], str):
                    del row[key]
            if not isinstance(row.get("title"), str):
                row["title"] = ""
            _clean_countdown(row, "detail")
            raw = row.get("actions")
            acts = [a for a in map(clean_action, raw if isinstance(raw, list) else ()) if a is not None]
            row["actions"] = acts
            if "stepper" in row:
                stepper = clean_stepper(row["stepper"], [a["id"] for a in acts])
                if stepper is None:
                    del row["stepper"]
                else:
                    row["stepper"] = stepper
            rows.append(row)
        value["rows"] = rows
    if "actions" in value:
        raw = value["actions"]
        value["actions"] = [a for a in map(clean_action, raw if isinstance(raw, list) else ()) if a is not None]
    if "fresh" in value:
        if value["fresh"] is False:
            value["fresh"] = False
        else:
            del value["fresh"]
    return value


def _status_value(result):
    if _converted(result):
        if result.value is not None and not isinstance(result.value, dict):
            logger.warning("Rejecting status that is %s, not an object", type(result.value).__name__)
            raise TypeError(f"status is {type(result.value).__name__}")
        return result.value
    if result is None:
        return None
    if isinstance(result, str):
        result = Status(result)
    if not isinstance(result, Status):
        raise TypeError(f"status hook returned {type(result).__name__}")
    level = result.level if result.level in STATUS_LEVELS else INFO
    value = {**countdown("text", result.text, result.ends_at), "level": level}
    rows = []
    for row in result.rows:
        if not isinstance(row, StatusRow):
            raise TypeError(f"status row is {type(row).__name__}")
        if not _SLUG.fullmatch(row.id):
            logger.warning("Skipping status row with invalid id %r", row.id)
            continue
        item = {
            "id": row.id,
            "title": row.title,
            **countdown("detail", row.detail, row.ends_at),
            "image": _image_url(row.image),
            "dimmed": bool(row.dimmed),
            "actions": _actions_value(row.actions),
        }
        stepper = _stepper_value(row, [a["id"] for a in item["actions"]])
        if stepper is not None:
            item["stepper"] = stepper
        rows.append(item)
    actions = _actions_value(result.actions)
    readings = []
    for r in getattr(result, "readings", ()):
        if not isinstance(r, Reading):
            raise TypeError(f"status reading is {type(r).__name__}")
        readings.append({"label": r.label, "value": r.value, "unit": r.unit})
    if rows:
        value["rows"] = rows
    if actions:
        value["actions"] = actions
    if readings:
        value["readings"] = readings
    if result.refresh:
        value["refresh"] = max(MIN_REFRESH, int(result.refresh))
    if getattr(result, "fresh", True) is False:
        value["fresh"] = False
    return value


def _status_ttl(value):
    """Cache a status no longer than it asked the homepage to poll."""
    refresh = (value or {}).get("refresh")
    return min(STATUS_TTL, refresh) if refresh else STATUS_TTL


def _shortcuts_value(result):
    if _converted(result):
        return result.value or []
    items = []
    for sc in result or ():
        if not isinstance(sc, Shortcut):
            raise TypeError(f"shortcuts hook returned {type(sc).__name__}")
        if not _SLUG.fullmatch(sc.id):
            logger.warning("Skipping shortcut with invalid id %r", sc.id)
            continue
        items.append({
            "id": sc.id,
            "title": sc.title,
            "icon": sc.icon,
            "order": sc.order,
            "modes": sorted(sc.modes),
        })
    return items


def _stay_value(result):
    if _converted(result):
        return result.value
    if result is None:
        return None
    if not isinstance(result, Stay):
        raise TypeError(f"stay hook returned {type(result).__name__}")
    admin = bool(result.admin)
    value = {"guest": result.guest, "arrival": result.arrival, "checkout": result.checkout, "admin": admin}
    if valid_stay_id(result.id):
        value["id"] = result.id
    return value


def valid_stay_id(value):
    """Whether ``value`` is a usable ``Stay.id``: a non-empty string up to 64 chars."""
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 64


def _card_value(result):
    if _converted(result):
        return result.value
    if result is None:
        return None
    if not isinstance(result, Card):
        raise TypeError(f"card hook returned {type(result).__name__}")
    url = None
    if result.url_name:
        try:
            url = reverse(result.url_name)
        except NoReverseMatch:
            logger.warning("Card links to unknown URL name %r", result.url_name)
    readings = []
    for r in result.readings:
        if not isinstance(r, Reading):
            raise TypeError(f"card reading is {type(r).__name__}")
        readings.append({"label": r.label, "value": r.value, "unit": r.unit})
    return {
        "title": result.title,
        "detail": result.detail,
        "readings": readings,
        "alerts": [str(a) for a in result.alerts],
        "url": url,
        "level": result.level if result.level in STATUS_LEVELS else INFO,
    }


def _stamp(plugin_id):
    """The installed revision of ``plugin_id`` (container apps; "" otherwise)."""
    for spec in plugins():
        if spec.id == plugin_id:
            return getattr(spec, "revision", "") or ""
    return ""


def _fresh_key(kind, plugin_id, mode=None, stamp=None):
    # Keyed by the app's revision: an install, update or removal never sees
    # (or serves as last good) what the previous version said.
    stamp = _stamp(plugin_id) if stamp is None else stamp
    return f"hub:{kind}:{plugin_id}" + (f":{mode}" if mode else "") + (f"@{stamp}" if stamp else "")


def _last_key(kind, plugin_id, mode=None, stamp=None):
    return _fresh_key(kind, plugin_id, mode, stamp) + ":last"


def _failed_key(kind, plugin_id, mode=None, stamp=None):
    return _fresh_key(kind, plugin_id, mode, stamp) + ":failed"


def _takes_mode(path):
    """True when the hook at ``path`` accepts a ``mode`` argument."""
    try:
        return "mode" in inspect.signature(_resolve(path)).parameters
    except Exception:
        return False


def _keep_for(hook):
    """How long to keep ``hook``'s last good result (longer for apps that sleep)."""
    keep_for = getattr(hook, "keep_for", None)
    return max(LAST_GOOD_TTL, keep_for() if keep_for else 0)


def _call(hook, mode):
    return hook(mode=mode) if mode else hook()


def _deliverable(plugin_id, stamp):
    """Whether a result for ``plugin_id`` taken under ``stamp`` may be served
    now (#505): the app's revision is still ``stamp`` and, for a container the
    supervisor runs, its live image is still the one the manifest was verified
    for. Checked when a result is accepted, not only when jobs are built: the
    image can change, or the supervisor's view go away, during a call."""
    if _stamp(plugin_id) != (stamp or ""):
        return False
    from broker import remote

    return remote.deliverable(plugin_id)


def _run_hook(kind, plugin_id, path, convert, ttl, mode=None):
    from broker.remote import Asleep, Held, waking

    # Before the call: a result from the old version never lands under a new one's keys.
    stamp = _stamp(plugin_id)
    if not _deliverable(plugin_id, stamp):
        # Held before anything is read (#505): no cache entry, no call, no wake.
        raise Held(f"{plugin_id} {kind}: its running build isn't confirmed")
    fresh_key, last_key = _fresh_key(kind, plugin_id, mode, stamp), _last_key(kind, plugin_id, mode, stamp)
    failed_key = _failed_key(kind, plugin_id, mode, stamp)
    start_rev = current_rev(plugin_id)
    start_inv = _inv(plugin_id, mode)
    try:
        hook = _resolve(path)
        try:
            value = convert(_call(hook, mode))
        except Asleep as asleep:
            if not _deliverable(plugin_id, stamp):
                # Checked again before the fallback read (#505): the view may
                # have gone during the call. No cache read, no wake.
                raise Held(f"{plugin_id} {kind}: its running build isn't confirmed")
            if kind == "status":
                return _asleep_status(plugin_id, stamp, mode, asleep, ttl, start_inv)
            last = cache.get(last_key)
            if last is not None and time.time() - last["updated"] < asleep.wake_every \
                    and _deliverable(plugin_id, stamp):
                # Keep showing what it said last time; don't start it just for a tile.
                cache.set(fresh_key, last, ttl(last["value"]) if callable(ttl) else ttl)
                return last
            # Never an unconditional start from a read: an admin's stop or a
            # crash backoff stands (r1 H3, the class beyond status lines).
            with waking(if_desired="idle"):
                value = convert(_call(hook, mode))
        if not _deliverable(plugin_id, stamp):
            # The build changed (or can't be confirmed) while it ran: this
            # result may be the other build's, so it's neither kept nor served.
            raise Held(f"{plugin_id} {kind}: the running build changed during the call")
    except Exception:
        # Remembered so a background refresh that fails still shows as stale.
        cache.set(failed_key, True, LAST_GOOD_TTL)
        raise
    else:
        keep = _keep_for(hook)
        entry = {"value": value, "updated": time.time(), "stamp": stamp, "rev": start_rev, "keep": keep}
        with _INV_LOCK:
            # Checked and written under the invalidation lock (compare and set):
            # an invalidation lands wholly before this (seen here) or after it
            # (and marks what this wrote).
            if kind == "status" and _inv(plugin_id, mode) != start_inv:
                # Invalidated while it ran: it may have read the state from before
                # the change, so it's kept only as an invalidated last good line.
                entry["invalidated"] = True
                cache.set(last_key, entry, keep)
                return entry
            if current_rev(plugin_id) != start_rev:
                # A tile button ran during the call: this may predate its effect,
                # so it's never cached as fresh; it serves as last good, stale.
                cache.set(last_key, entry, keep)
                cache.set(failed_key, True, LAST_GOOD_TTL)
                return {**entry, "stale": True}
            cache.set(fresh_key, entry, ttl(value) if callable(ttl) else ttl)
            cache.set(last_key, entry, keep)
            cache.delete(failed_key)
            return entry
    finally:
        close_old_connections()


class NoStatus(Exception):
    """A sleeping app with no status line the hub may show: nothing cached (a
    restart) and no wake from a tile (``broker.wake`` was asked instead)."""


#: Seconds between two time-driven wake requests for one app from this process.
WAKE_ASK_EVERY = 30
_asked = {}


def _ask_wake(plugin_id):
    """Ask ``broker.wake`` for an unscoped, conditional wake of ``plugin_id``
    (at most once per WAKE_ASK_EVERY here; the wake itself is capped there)."""
    now = time.monotonic()
    with _INV_LOCK:
        if now - _asked.get(plugin_id, -WAKE_ASK_EVERY) < WAKE_ASK_EVERY:
            return
        _asked[plugin_id] = now
    try:
        from broker import wake
        from broker.models import AppInstall

        install = AppInstall.objects.filter(app_id=plugin_id, enabled=True).first()
        if install is not None:
            wake.request(install, "status_read")
    except Exception:  # noqa: BLE001 - the next poll asks again
        logger.exception("%s: asking for a wake failed", plugin_id)


def _asleep_status(plugin_id, stamp, mode, asleep, ttl, start_inv):
    """A sleeping app's status (M8 plan §2.10, r1 H3): never a wake from here.

    Served from its last good line: as it is while younger than its
    ``wake_every``; "Checking..." when invalidated (a change the app may see
    asks for its own scoped wake, ``broker.wake``; a keyless one never does,
    r2 H1); stale when older, with a time-driven wake asked for. The age alone
    decides that ask, invalidated or not, so its timing says nothing about any
    change. With no last good line (a restart, or it aged
    out) nothing is shown and a wake is asked for. Every wake asked for here is
    ``broker.wake``'s: rechecked, capped and conditional on the supervisor's
    desired state being idle, so an admin's stop or a crash backoff stands."""
    fresh_key, last_key = _fresh_key("status", plugin_id, mode, stamp), _last_key("status", plugin_id, mode, stamp)
    with _INV_LOCK:
        if not _deliverable(plugin_id, stamp):
            from broker.remote import Held

            raise Held(f"{plugin_id} status: its running build isn't confirmed")
        last = cache.get(last_key)
        if last is not None and _inv(plugin_id, mode) != start_inv and not last.get("invalidated"):
            last = {**last, "invalidated": True}  # invalidated as it was read (belt and braces)
        young = last is not None and time.time() - last["updated"] < asleep.wake_every
        if last is not None and last.get("invalidated"):
            cache.set(fresh_key, last, CHECKING_TTL)
            if young:
                return last
        elif young:
            cache.set(fresh_key, last, ttl(last["value"]) if callable(ttl) else ttl)
            return last
    _ask_wake(plugin_id)
    if last is not None and last.get("invalidated"):
        return last
    if last is not None:
        return {**last, "stale": True}
    raise NoStatus(f"{plugin_id} is asleep with no status line")


def _submit(kind, plugin_id, path, convert, ttl, mode=None, executor=None, stamp=None):
    """Start the hook (in ``executor``, else the shared pool) unless the same one is already running."""
    key = _fresh_key(kind, plugin_id, mode, stamp)
    with _inflight_lock:
        future = _inflight.get(key)
        if future is None or future.done():
            future = (executor or _executor).submit(_run_hook, kind, plugin_id, path, convert, ttl, mode)
            _inflight[key] = future
    return future


def _gather(jobs, timeout, grace=None, executors=None, fallback=None):
    """Run (kind, plugin_id, path, convert, ttl[, mode]) jobs; return {(kind, id): entry}.

    A job with a mode calls its hook with ``mode=`` and is cached per mode.
    Entries are ``{"value", "updated", "stale"}``. Jobs with no fresh result
    and no last good result are left out.

    With ``grace``, a hook still running after ``grace`` seconds is served
    from its last good result (if any) marked ``refreshing`` and finishes in
    the background; only hooks with no last good result wait for ``timeout``.

    ``executors`` maps a kind to the pool its hooks run in (default: the
    shared one). ``fallback(kind, plugin_id, mode)`` may supply a last good
    result the cache no longer has.
    """
    executors = executors or {}

    stamps = {}

    def last_good(kind, plugin_id, mode):
        # Gated where it's read (#505): the build can change, or the view go,
        # while the pass waits on a call.
        if not _deliverable(plugin_id, stamps[plugin_id]):
            return None
        last = cache.get(_last_key(kind, plugin_id, mode, stamps[plugin_id]))
        if last is None and fallback is not None:
            last = fallback(kind, plugin_id, mode)
        return last

    results, pending, modes, held = {}, {}, {}, {}
    for kind, plugin_id, path, convert, ttl, *rest in jobs:
        mode = rest[0] if rest else None
        if plugin_id not in stamps:
            stamps[plugin_id] = _stamp(plugin_id)
            held[plugin_id] = not _deliverable(plugin_id, stamps[plugin_id])
        if held[plugin_id]:
            # Before any cache read (#505): a held app's fresh, last good or
            # fallback results are never looked up, and nothing is started.
            continue
        modes[(kind, plugin_id)] = mode
        hit = cache.get(_fresh_key(kind, plugin_id, mode, stamps[plugin_id]))
        if hit is not None:
            results[(kind, plugin_id)] = {**hit, "stale": False}
        else:
            pending[(kind, plugin_id)] = _submit(kind, plugin_id, path, convert, ttl, mode,
                                                 executors.get(kind), stamps[plugin_id])

    started = time.monotonic()
    if pending and grace is not None:
        wait(pending.values(), timeout=grace)
        for (kind, plugin_id), future in list(pending.items()):
            if future.done():
                continue
            mode = modes[(kind, plugin_id)]
            last = last_good(kind, plugin_id, mode)
            if last is not None:
                stale = cache.get(_failed_key(kind, plugin_id, mode, stamps[plugin_id])) is not None
                results[(kind, plugin_id)] = {**last, "stale": stale, "refreshing": True}
                del pending[(kind, plugin_id)]
    if pending:
        wait(pending.values(), timeout=max(0, timeout - (time.monotonic() - started)))
    for (kind, plugin_id), future in pending.items():
        if future.done() and future.exception() is None:
            results[(kind, plugin_id)] = {"stale": False, **future.result()}
            continue
        if future.done():
            logger.warning("%s hook for %s failed: %s", kind, plugin_id, future.exception())
        else:
            logger.warning("%s hook for %s timed out", kind, plugin_id)
        last = last_good(kind, plugin_id, modes[(kind, plugin_id)])
        if last is not None:
            results[(kind, plugin_id)] = {**last, "stale": True}
        if grace is not None and not future.done():
            results.setdefault((kind, plugin_id), {"value": None, "missing": True})["refreshing"] = True
    # Every result again, at delivery (#505): fresh hits, last good ones and
    # finished calls alike are dropped if the app's build changed meanwhile.
    ok = {}
    for key in list(results):
        plugin_id = key[1]
        if plugin_id not in ok:
            ok[plugin_id] = _deliverable(plugin_id, stamps[plugin_id])
        if not ok[plugin_id]:
            del results[key]
    return results


def _visible(spec, mode):
    return any(mode in tile.modes for tile in spec.tiles)


def _usable(mode):
    """The apps a viewer in ``mode`` may use (``hub.guest_access``)."""
    from .guest_access import visible

    return visible(plugins(), mode)


def _offered(shortcuts, mode):
    return [sc for sc in shortcuts if mode in sc["modes"]]


def _status_job(spec, mode):
    return ("status", spec.id, spec.status, _status_value, _status_ttl,
            mode if _takes_mode(spec.status) else None)


def home_data(mode, timeout=TIMEOUT):
    """Status lines and shortcuts for the homepage in ``mode``.

    ``refreshing`` is true when some hook is still running in the background,
    so asking again in a few seconds will get newer results.
    """
    specs = _usable(mode)
    jobs = [
        _status_job(s, mode) for s in specs if s.status and _visible(s, mode)
    ] + [
        ("shortcuts", s.id, s.shortcuts, _shortcuts_value, SHORTCUTS_TTL)
        for s in specs if s.shortcuts
    ]
    results = _gather(jobs, timeout, grace=REFRESH_GRACE)
    bar = quick.prefs()
    labels = {s.id: quick.app_label(s) for s in specs}
    pinned = set(bar["pinned"])

    status = {}
    shortcuts = []
    refreshing = False
    for (kind, plugin_id), entry in results.items():
        refreshing = refreshing or entry.get("refreshing", False)
        if entry.get("missing"):
            continue
        if kind == "status":
            if entry.get("invalidated"):
                # Never the old text: the hub's generic line, grey, no rows or actions.
                status[plugin_id] = {
                    "text": CHECKING_TEXT, "level": INFO, "checking": True,
                    "updated": entry["updated"], "stale": False, "rev": rev_value(entry.get("rev")),
                }
            elif entry["value"] is not None:
                status[plugin_id] = {
                    **entry["value"],
                    "updated": entry["updated"],
                    "stale": entry["stale"],
                    # The revision its hook started under (#542).
                    "rev": rev_value(entry.get("rev")),
                }
        elif quick.app_allows(bar, plugin_id, mode):
            for sc in _offered(entry["value"], mode):
                shortcuts.append({
                    "plugin": plugin_id,
                    "app": labels.get(plugin_id, plugin_id),
                    "id": sc["id"],
                    "title": sc["title"],
                    "icon": sc["icon"],
                    "order": sc["order"],
                    "pinned": f"{plugin_id}/{sc['id']}" in pinned,
                })
    rank = quick.app_rank(bar, labels)
    shortcuts.sort(key=lambda sc: (rank(sc["plugin"]), sc["order"], sc["title"]))
    return {"status": status, "shortcuts": shortcuts, "grouped": bar["grouped"], "refreshing": refreshing,
            # Lets the screen tick countdowns (ends_at) on the hub's clock.
            "now": time.time()}


def pull(plugin_id, timeout=TIMEOUT):
    """Ask ``plugin_id``'s status again now, for every mode it is asked in
    (after the hub woke it: its invalidated lines are replaced at once).
    Returns how many pulls finished."""
    futures = []
    for spec in plugins():
        if spec.id != plugin_id or not spec.status:
            continue
        stamp = _stamp(plugin_id)
        modes = sorted(ALL_MODES) if _takes_mode(spec.status) else [None]
        for mode in modes:
            futures.append(_submit("status", plugin_id, spec.status, _status_value, _status_ttl, mode,
                                   stamp=stamp))
    if not futures:
        return 0
    done, _ = wait(futures, timeout=timeout)
    return sum(1 for f in done if f.exception() is None)


def wake_hidden(timeout=TIMEOUT):
    """Poll the status of apps with no tile, which the homepage never asks.

    Background apps (a feed, say) refresh whenever they're woken; for a
    sleeping one whose last status is older than its ``wake_every`` (or that
    has none) this asks ``broker.wake`` for a wake, which is conditional on
    the supervisor's desired state (an admin's stop stands). It never starts
    an app itself.
    Returns the ids polled.
    """
    specs = [s for s in plugins() if s.status and not s.tiles]
    _gather([("status", s.id, s.status, _status_value, _status_ttl) for s in specs], timeout)
    return [s.id for s in specs]


def all_shortcuts(timeout=TIMEOUT):
    """Every app's shortcuts in every mode, for Settings: ``{plugin_id: [shortcut]}``.

    An app whose hook failed (and has nothing cached) is left out.
    """
    specs = [s for s in plugins() if s.shortcuts]
    results = _gather(
        [("shortcuts", s.id, s.shortcuts, _shortcuts_value, SHORTCUTS_TTL) for s in specs], timeout)
    return {
        plugin_id: entry["value"]
        for (_kind, plugin_id), entry in results.items() if not entry.get("missing")
    }


def lodge_card(mode, timeout=STAY_TIMEOUT):
    """The lodge card from the first app with a card hook, or None.

    During a stay, guests get the header and readings only: alerts and the
    link are for admins and, between stays, whoever is at the screen.
    """
    spec = next((s for s in plugins() if s.card), None)
    if spec is None:
        return None
    entry = _gather(
        [("card", spec.id, spec.card, _card_value, CARD_TTL)], timeout
    ).get(("card", spec.id))
    card = entry["value"] if entry else None
    if card is None:
        return None
    card = {**card, "stale": entry["stale"]}
    if mode == GUEST and current_stay() is not None:
        card.update(alerts=[], url=None,
                    level=INFO if card["level"] == WARN else card["level"])
    if card.get("url") and not _url_allowed(card["url"], mode):
        # The card itself is always shown; its link only to someone who may open it.
        card["url"] = None
    return card


def _url_allowed(url, mode):
    """Whether a viewer in ``mode`` may open ``url``: an app's page needs that app."""
    from .guest_access import allowed

    match = re.match(r"^/apps/([^/]+)/", url or "")
    return match is None or allowed(match.group(1), mode)


def current_stay(timeout=STAY_TIMEOUT, now=None):
    """The stay reported by the first app with a stay hook, or None.

    When a hook fails its last good answer is used, but never past that
    stay's checkout, so a broken hook can't keep a stay in progress.
    """
    specs = [s for s in plugins() if s.stay]
    if not specs:
        return None
    results = _gather(
        [("stay", s.id, s.stay, _stay_value, STAY_TTL) for s in specs], timeout
    )
    now = now or timezone.now()
    for spec in specs:
        entry = results.get(("stay", spec.id))
        stay = entry["value"] if entry else None
        if stay is None:
            continue
        if stay["checkout"] is not None and stay["checkout"] <= now:
            continue
        return stay
    return None


def run_shortcut(plugin_id, shortcut_id, mode, timeout=TIMEOUT):
    """Run a shortcut if ``plugin_id`` offers it in ``mode``.

    Raises ShortcutNotFound when it isn't offered; anything the app's
    handler raises propagates.
    """
    spec = next((s for s in _usable(mode) if s.id == plugin_id and s.shortcuts), None)
    if spec is None or not quick.app_allows(quick.prefs(), plugin_id, mode):
        raise ShortcutNotFound(plugin_id)
    entry = _gather(
        [("shortcuts", spec.id, spec.shortcuts, _shortcuts_value, SHORTCUTS_TTL)],
        timeout,
    ).get(("shortcuts", spec.id))
    offered = _offered(entry["value"], mode) if entry else []
    if not any(sc["id"] == shortcut_id for sc in offered):
        raise ShortcutNotFound(f"{plugin_id}/{shortcut_id}")

    message = _resolve(spec.run_shortcut)(shortcut_id)
    # The shortcut probably changed the status line and which shortcuts apply.
    cache.delete_many([_fresh_key("status", spec.id, m) for m in (None, *ALL_MODES)])
    cache.delete(_fresh_key("shortcuts", spec.id))
    return message


def forget_units():
    """Drop cached answers that show temperatures etc., after the hub's units change.

    The next request refreshes them; until then the last good answer is served.
    """
    keys = []
    for spec in plugins():
        keys += [_fresh_key("status", spec.id, m) for m in (None, *ALL_MODES)]
        keys += [_fresh_key("card", spec.id), _fresh_key("provide:stats", spec.id)]
    cache.delete_many(keys)


def run_action(plugin_id, row_id, action_id, mode, timeout=TIMEOUT, homepage=False):
    """Run a button from ``plugin_id``'s status as shown in ``mode``.

    ``row_id`` is "" for a tile-wide action. Raises ActionNotFound unless
    the app's current status (cached, as the homepage last saw it) offers
    that button, enabled, on a tile visible in ``mode``; anything the app's
    handler raises propagates. A row's stepper buttons count only with
    ``homepage=True`` (the tile itself): never for the assistant or MCP.
    """
    spec = next((s for s in _usable(mode) if s.id == plugin_id), None)
    if spec is None or not (spec.status and spec.run_action) or not _visible(spec, mode):
        raise ActionNotFound(plugin_id)
    entry = _gather([_status_job(spec, mode)], timeout).get(("status", spec.id))
    status = (entry or {}).get("value") or {}
    if row_id:
        row = next((r for r in status.get("rows", ()) if r["id"] == row_id), None)
        actions = list(row["actions"]) if row else []
        if row and homepage and isinstance(row.get("stepper"), dict):
            actions += [row["stepper"]["down"], row["stepper"]["up"]]
    else:
        actions = status.get("actions", ())
    found = next((a for a in actions if a["id"] == action_id), None)
    if found is None or found.get("disabled"):
        raise ActionNotFound(f"{plugin_id}/{row_id}/{action_id}")

    hook = _resolve(spec.run_action)
    if _takes_mode(spec.run_action):
        message = hook(row_id, action_id, mode=mode)
    else:
        message = hook(row_id, action_id)
    cache.delete_many([_fresh_key("status", spec.id, m) for m in (None, *ALL_MODES)])
    return message


@dataclass
class TileActionResult:
    ok: bool
    http_status: int
    message: str = ""
    error: str = ""
    rev: tuple = None


def run_tile_action(plugin_id, row_id, action_id, mode, timeout=TIMEOUT):
    """A home tile's button press, with the revision the page waits for (#542).

    The app's revision is bumped before the handler runs and again when it
    has returned or failed; the second value goes back to the page, which
    treats a status as showing the press only once it was read under that
    revision or later.
    """
    bump(plugin_id)
    rev = None
    try:
        message = run_action(plugin_id, row_id, action_id, mode, timeout, homepage=True)
        result = TileActionResult(True, 200, message=message or "")
    except ActionNotFound:
        result = TileActionResult(False, 404, error="That isn't available any more")
    except Exception:
        logger.exception("Action %s/%s/%s failed", plugin_id, row_id, action_id)
        result = TileActionResult(False, 502, error="That didn't work, please try again")
    finally:
        rev = bump(plugin_id)
    result.rev = rev
    return result
