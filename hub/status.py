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
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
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


def _actions_value(actions):
    items = []
    for a in actions:
        if not isinstance(a, Action):
            raise TypeError(f"status action is {type(a).__name__}")
        if not _SLUG.fullmatch(a.id):
            logger.warning("Skipping status action with invalid id %r", a.id)
            continue
        items.append({"id": a.id, "icon": a.icon, "label": a.label,
                      "primary": bool(a.primary)})
    return items


def _status_value(result):
    if _converted(result):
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
        rows.append({
            "id": row.id,
            "title": row.title,
            **countdown("detail", row.detail, row.ends_at),
            "image": _image_url(row.image),
            "dimmed": bool(row.dimmed),
            "actions": _actions_value(row.actions),
        })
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
    try:
        hook = _resolve(path)
        try:
            value = convert(_call(hook, mode))
        except Asleep as asleep:
            if not _deliverable(plugin_id, stamp):
                # Checked again before the fallback read (#505): the view may
                # have gone during the call. No cache read, no wake.
                raise Held(f"{plugin_id} {kind}: its running build isn't confirmed")
            last = cache.get(last_key)
            if last is not None and time.time() - last["updated"] < asleep.wake_every \
                    and _deliverable(plugin_id, stamp):
                # Keep showing what it said last time; don't start it just for a tile.
                cache.set(fresh_key, last, ttl(last["value"]) if callable(ttl) else ttl)
                return last
            with waking():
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
        entry = {"value": value, "updated": time.time(), "stamp": stamp}
        cache.set(fresh_key, entry, ttl(value) if callable(ttl) else ttl)
        cache.set(last_key, entry, _keep_for(hook))
        cache.delete(failed_key)
        return entry
    finally:
        close_old_connections()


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
            results[(kind, plugin_id)] = {**future.result(), "stale": False}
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
            if entry["value"] is not None:
                status[plugin_id] = {
                    **entry["value"],
                    "updated": entry["updated"],
                    "stale": entry["stale"],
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


def wake_hidden(timeout=TIMEOUT):
    """Poll the status of apps with no tile, which the homepage never asks.

    Background apps (a feed, say) refresh whenever they're woken; this wakes a
    sleeping one once its last status is older than its ``wake_every``.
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


def run_action(plugin_id, row_id, action_id, mode, timeout=TIMEOUT):
    """Run a button from ``plugin_id``'s status as shown in ``mode``.

    ``row_id`` is "" for a tile-wide action. Raises ActionNotFound unless
    the app's current status (cached, as the homepage last saw it) offers
    that button on a tile visible in ``mode``; anything the app's handler
    raises propagates.
    """
    spec = next((s for s in _usable(mode) if s.id == plugin_id), None)
    if spec is None or not (spec.status and spec.run_action) or not _visible(spec, mode):
        raise ActionNotFound(plugin_id)
    entry = _gather([_status_job(spec, mode)], timeout).get(("status", spec.id))
    status = (entry or {}).get("value") or {}
    if row_id:
        row = next((r for r in status.get("rows", ()) if r["id"] == row_id), None)
        actions = row["actions"] if row else ()
    else:
        actions = status.get("actions", ())
    if not any(a["id"] == action_id for a in actions):
        raise ActionNotFound(f"{plugin_id}/{row_id}/{action_id}")

    hook = _resolve(spec.run_action)
    if _takes_mode(spec.run_action):
        message = hook(row_id, action_id, mode=mode)
    else:
        message = hook(row_id, action_id)
    cache.delete_many([_fresh_key("status", spec.id, m) for m in (None, *ALL_MODES)])
    return message
