"""Live hints for the Appliances app (M8 plan §2.4): ``_appliances/changed`` ``{rev, keys}``.

The database keeps the record (migration ``0012_feed``): every table :mod:`appliances.control.view` reads has a
row trigger, and each committed transaction that touched one bumps ``ViewRev`` once and merges what it touched
into one ``PendingChange`` row per install that may read appliances. Nothing in Python has to remember to call
anything, and a rolled-back writer leaves nothing.

:func:`flush` (about once a second, from :func:`start`) hands each pending row to :func:`deliver`, which sends it
to its install under the locks authority changes take, filtered to what that install may see by itself under
its effective cap (the ticketless view; plan §2.2, live-hints ruling), and clears it only once the app took it:

- a named key only if :func:`~appliances.control.view.viewable` answers it for the app itself: an appliance it
  can't read, or one outside the guest share for a guest-capped app, is dropped, never escalated;
- ``""`` (the hub's own incidents) becomes ``"*"`` only for an uncapped install: a capped one never reads them;
- ``"*"`` (anything that can change who sees which appliances: an install, a binding, a mapping's state, the
  guest list, the site's units or time zone) goes as is. It says only that ``rev`` moved, which every read
  says too.

Nothing left: nothing is sent. A hint is only a hint: the app re-reads through the broker, which decides.

Tile status lines (f2, plan §2.10): a row's ``status_keys`` (a verdict or an incident changed) or ``"*"``
invalidate the install's cached status (``hub.status.invalidate``: "Checking...") for the roles that can see
the key, once per row revision, before anything is sent. An on-demand app the supervisor reports stopped gets
no push (it re-reads everything when it starts, plan §3.2): its row is cleared unsent and, when its status
may have changed, the hub asks for a wake (``broker.wake``: capped, rechecked, conditional).
"""
import logging
import threading
import time

from django.db import connection, transaction

log = logging.getLogger(__name__)

TOPIC = "_appliances/changed"
ALL = "*"
HUB = ""
#: Seconds between flushes.
PERIOD = 1.0
#: Installs sent to at once (each send ends by ``broker.remote.PUSH_DEADLINE``).
WORKERS = 4
#: Each lock :func:`deliver` takes after the guest list waits at most this long (``SET LOCAL lock_timeout``);
#: then everything is released and the row waits for the next flush (r2 M2).
LOCK_TIMEOUT_MS = 200
#: The visibility fence (migration ``0012_feed``, ``appliances_visibility_fence``): its advisory lock class,
#: how long a named hint tries for it, and after how many misses in a row it goes as ``"*"`` instead.
VISIBILITY_CLASS = 0x0B0F
#: The connector fence's class (``appliances_connector_fence``): binding writes hold it shared, a change of
#: the connector install exclusively, before any appliance fence. Delivery never takes it.
CONNECTOR_CLASS = 0x0B10
FENCE_WAIT = 0.2
FENCE_MISSES = 3
#: Off only in the negative-control test, to show what the fence prevents.
VISIBILITY_FENCE = True
#: What :func:`_data` answers when the fence is busy: release everything, keep the row, try again.
RETRY = object()

#: The tables ``appliances.view`` reads for what it shows; each has the ``appliances_feed`` trigger
#: (``0012_feed.TRIGGERS``; appliances/tests/test_app_feed.py holds the two to each other and to the view).
WATCHED = frozenset({
    "appliances_appliance", "appliances_currentvalue", "appliances_activesignal", "appliances_incident",
    "appliances_delivery", "appliances_controlapproval", "appliances_command", "appliances_intent",
    "appliances_controloverride", "appliances_commandattempt", "appliances_mapping", "appliances_binding",
    "broker_appinstall", "hub_settings_guestshares", "hub_settings_appsetting",
})

_lock = threading.Lock()
_thread = None
_inflight = set()
_misses = {}
#: install pk -> the row rev whose status keys were invalidated (once per rev, however many retries).
_status_done = {}
#: Seconds to wait for the supervisor's view of a possibly sleeping app.
ASLEEP_DEADLINE = 1.0


def settle():
    """Fold this transaction's notes now instead of at commit (tests run inside one transaction)."""
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cur:
        cur.execute("SET CONSTRAINTS appliances_feed_commit IMMEDIATE")
        cur.execute("SET CONSTRAINTS appliances_feed_commit DEFERRED")


def _fence(keys):
    """Hold the visibility fence of the appliances ``keys`` name, shared, to the end of the transaction
    (r2 H1): no write that can change who sees them commits until the hint has gone. Returns ``{key: pk}``
    of those that exist (a key without an appliance names nothing: it is dropped, never checked), None when
    it can't be certain (no fence on this database, or a key moved to another appliance before the fence
    was held), or :data:`RETRY` when a writer holds one of them for longer than :data:`FENCE_WAIT`.

    Only tried, never waited on: a writer takes the fence after its own row locks, so waiting here could
    close a cycle; trying can't, and the time the guest list is held stays bounded."""
    from .models import Appliance

    if connection.vendor != "postgresql" or not VISIBILITY_FENCE:
        return None if VISIBILITY_FENCE else dict(Appliance.objects.filter(key__in=keys).values_list("key", "pk"))
    pks = dict(Appliance.objects.filter(key__in=keys).values_list("key", "pk"))
    todo = sorted(set(pks.values()))
    end = time.monotonic() + FENCE_WAIT
    while todo:
        with connection.cursor() as cur:
            cur.execute("SELECT x FROM unnest(%s::bigint[]) AS x "
                        "WHERE NOT pg_try_advisory_xact_lock_shared(%s, (x %% 2147483647)::integer) ORDER BY x",
                        [todo, VISIBILITY_CLASS])
            todo = [r[0] for r in cur.fetchall()]
        if todo:
            if time.monotonic() >= end:
                return RETRY
            time.sleep(0.02)
    # Held: none of these can be removed, re-keyed or re-bound now. One that changed before it was held is
    # read as it is now; a key that moved to another appliance can't be vouched for.
    if dict(Appliance.objects.filter(key__in=keys).values_list("key", "pk")) != pks:
        return None
    return pks


def _data(fresh, row, shares):
    """``{rev, keys}`` for one PendingChange row as ``fresh`` may see it by itself (module docstring), or
    None: nothing to send, or :data:`RETRY`. Any doubt is ``"*"``: it names nothing. A named key is checked
    and sent under its visibility fence (:func:`_fence`)."""
    from .control import access, view

    if row["all_keys"]:
        return {"rev": row["rev"], "keys": ALL}
    try:
        capped = access.capped(fresh.app_id, shares)
        keys, every = [], False
        app = view.Principal()
        named = sorted({k for k in (row["keys"] or ()) if isinstance(k, str) and k != HUB})
        held = _fence(named) if named else {}
        if held is RETRY:
            with _lock:
                _misses[fresh.pk] = _misses.get(fresh.pk, 0) + 1
                give_up = _misses[fresh.pk] >= FENCE_MISSES
            if not give_up:
                return RETRY
            log.info("appliances: a live hint for install %s went as everything (an appliance stayed busy)",
                     fresh.pk)
            return {"rev": row["rev"], "keys": ALL}
        if held is None:
            return {"rev": row["rev"], "keys": ALL}
        for key in sorted(set(row["keys"] or ())):
            if key == HUB:
                every = every or not capped
            elif key in held and view.viewable(fresh, app, key):
                keys.append(key)
    except Exception:  # noqa: BLE001 - not certain what it may see: say only that rev moved
        log.exception("appliances: a live hint for install %s fell back to everything", fresh.pk)
        return {"rev": row["rev"], "keys": ALL}
    if every:
        return {"rev": row["rev"], "keys": ALL}
    if not keys:
        return None
    return {"rev": row["rev"], "keys": keys}


def _status_modes(fresh, row):
    """The roles whose tile status the row can change: None for every one, else a set (maybe empty). Only
    a role that can see a key is invalidated (no guest "Checking..." for an appliance guests can't see)."""
    from hub.plugins import ADMIN, GUEST

    from .control import view

    if row["all_keys"]:
        return None
    modes = set()
    try:
        for key in row.get("status_keys") or ():
            if key == HUB:
                modes.add(ADMIN)  # the hub's own incidents: admins only
                continue
            if ADMIN not in modes and view.viewable(fresh, view.Principal(view.ADMIN_P), key):
                modes.add(ADMIN)
            if GUEST not in modes and view.viewable(fresh, view.Principal(view.GUEST_P), key):
                modes.add(GUEST)
    except Exception:  # noqa: BLE001 - not certain: every role re-reads ("Checking..." is harmless)
        log.exception("appliances: status roles for install %s", fresh.pk)
        return None
    return modes


def invalidate_status(fresh, row):
    """Invalidate ``fresh``'s tile status for what ``row`` changed, once per row revision. Returns whether
    anything was invalidated."""
    from hub import status

    with _lock:
        if _status_done.get(fresh.pk) == row["rev"]:
            return False
    modes = _status_modes(fresh, row)
    if modes is not None and not modes:
        touched = False
    else:
        touched = bool(status.invalidate([fresh.app_id], "appliances",
                                         modes=None if modes is None else (None, *sorted(modes))))
    with _lock:
        _status_done[fresh.pk] = row["rev"]
    return touched


#: The check a scoped wake is asked again with when it runs (``broker.wake.in_scope``).
WAKE_CHECK = "appliances.feed.wake_scope_ok"


def wake_keys(fresh, row):
    """The keys a wake for ``row`` may stand for: the status keys ``fresh`` may see by itself under its
    effective cap (the live-hint rule: a wake must not tell an app of a change its own reads wouldn't show).
    ``[]`` when nothing it may see changed its status, or when that can't be told (no wake: fails closed).

    ``"*"`` never stands for a wake by itself (r2 H1): it is raised by changes the app may not see (an
    unrelated install's update, a mapping of an appliance it isn't shared). It invalidates the tile
    (keyless, harmless) and the tile is read again on its own clock (``hub.status``: an aged line asks for
    a time-driven wake). A row that is ``"*"`` and also names status keys the app may see wakes for those."""
    try:
        return [k for k in sorted(set(row.get("status_keys") or ())) if _sees(fresh, k)]
    except Exception:  # noqa: BLE001 - not certain: no wake
        log.exception("appliances: wake keys for install %s", fresh.pk)
        return []


def _sees(install, key, shares=None):
    from .control import access, view

    if key == ALL:
        return False  # never a cause by itself (r2 H1; wake_keys)
    if key == HUB:
        return not access.capped(install.app_id, shares)  # the hub's own incidents: uncapped apps only
    return bool(view.viewable(install, view.Principal(), key))


def _recipient(install):
    reads = ("appliances.read", "appliances.history", "appliances.control")
    return any(p == r or p.startswith(r + ":") for p in install.grants for r in reads)


def wake_scope_ok(install, keys):
    """``broker.wake``'s recheck when a scoped wake runs: ``install`` still reads appliances and still may
    see one of ``keys`` by itself (an unshare, an unbind, a removal or a lost grant since the request
    leaves nothing to wake for).

    Called inside ``broker.wake``'s hand-off, which holds the guest list, the install's fence and its row
    (r2 H2). The named appliances are checked under their visibility fences, held shared to the end of
    that transaction like a live hint's (:func:`_fence`), so an unbind, a rebind or a removal can't commit
    between this check and the start. A fence a writer holds: ``broker.wake.Busy`` (tried again later); one
    that can't be vouched for (no fence, or the key moved): that key doesn't count (fails closed)."""
    if not _recipient(install):
        return False
    from broker import wake

    from .control import access

    shares = access.shared_list()
    named = sorted({k for k in keys if isinstance(k, str) and k not in (HUB, ALL)})
    held = _fence(named) if named else {}
    if held is RETRY:
        raise wake.Busy("an appliance's visibility fence is held")
    held = held or {}
    return any(_sees(install, k, shares) for k in keys if k == HUB or k in held)


def _asleep(fresh):
    """Whether ``fresh`` is an on-demand app the supervisor says is stopped (unknown: False)."""
    from broker import lifecycle, remote, supervisor

    if not remote.can_sleep(fresh) or lifecycle.known_running(fresh.app_id):
        return False
    try:
        view = supervisor.running_view(fresh.app_id, deadline=time.monotonic() + ASLEEP_DEADLINE)
    except Exception:  # noqa: BLE001 - unknown: deliver as usual
        return False
    return view is not None and view.get("running") is False


def _before(install_pk):
    """The status and sleep handling that needs no lock (module docstring). True when the row was cleared
    for an app that sleeps."""
    from broker import wake
    from broker.models import AppInstall

    from .models import PendingChange

    row = PendingChange.objects.filter(install_id=install_pk).values(
        "pk", "keys", "all_keys", "status_keys", "rev").first()
    fresh = AppInstall.objects.filter(pk=install_pk).first()
    if row is None or fresh is None or not fresh.enabled or not fresh.generation:
        return False
    invalidate_status(fresh, row)
    if not _asleep(fresh):
        return False
    keys = wake_keys(fresh, row)
    # Nothing to push to: it re-reads everything when it starts. Cleared at the rev seen, never a newer one,
    # and in the same transaction as the wake it stands for (a restart between them loses neither).
    with transaction.atomic():
        cleared = PendingChange.objects.filter(pk=row["pk"], rev=row["rev"]).delete()[0]
        if cleared and keys:
            wake.request(fresh, "appliances_changed", scope={WAKE_CHECK: keys})
    return True


def deliver(install_pk):
    """Send install ``install_pk``'s pending hint now, in this thread; True if the app took one.

    Decided and sent under the locks every authority change orders against (r1 H1): the guest list
    ``FOR SHARE`` (sharing and unsharing a connector, the app's guest cap), the install's fence shared (its
    token and identity) and its row ``FOR SHARE`` (its grants and enabled state), in that order (plan §2).
    So what a hint names is what the install could see when it went out: a revocation waits for the send
    and its own ``"*"`` follows. Read committed, not the view's snapshot: the locks are what make it
    current.

    The row is cleared only after the app answered 2xx (or when there is nothing to send to), and only at
    the rev that was sent (r1 M4): a refusal, a timeout, a crash or a restart before the send keeps it for
    the next flush. A token change in flight keeps it too; it goes out signed with the new token once the
    change has settled. A hint sent twice is harmless (the app re-reads).

    A key it names is checked and sent under that appliance's visibility fence, held shared (r2 H1): an
    unbind, rebind or removal commits only after the send, and its own ``"*"`` follows. Every lock after
    the guest list waits at most :data:`LOCK_TIMEOUT_MS` (the fence: :data:`FENCE_WAIT`), so the guest list
    is held at most about their sum plus ``remote.PUSH_DEADLINE`` (r2 M2); a lock that isn't free in time
    releases everything and the row waits for the next flush (an appliance busy for
    :data:`FENCE_MISSES` flushes in a row: ``"*"``)."""
    from broker import events_bridge, fence
    from broker.models import AppInstall
    from hub import guest_access

    from .control import access
    from .models import PendingChange

    if _before(install_pk):
        return False
    with transaction.atomic():
        shares = guest_access.share_row_for_share()
        if connection.vendor == "postgresql":
            with connection.cursor() as cur:  # every lock after the guest list: bounded (r2 M2)
                cur.execute(f"SET LOCAL lock_timeout = '{int(LOCK_TIMEOUT_MS)}ms'")
        fence.install(install_pk, shared=True)
        access.lock_installs([install_pk])
        row = PendingChange.objects.filter(install_id=install_pk).values("pk", "keys", "all_keys", "rev").first()
        if row is None:
            return False
        fresh = AppInstall.objects.filter(pk=install_pk).first()
        sent = False
        if fresh is not None and fresh.enabled and fresh.generation:
            if fresh.settings_pending:
                return False
            data = _data(fresh, row, shares)
            if data is RETRY:
                return False
            with _lock:
                _misses.pop(install_pk, None)
            if data is not None:
                if not events_bridge.push_now(fresh, fresh.generation, TOPIC, data):
                    return False
                sent = True
    with transaction.atomic():
        PendingChange.objects.filter(pk=row["pk"], rev=row["rev"]).delete()
    return sent


def _deliver_logged(install_pk):
    try:
        return deliver(install_pk)
    except Exception as exc:  # noqa: BLE001 - one install never stops the others; its row stays
        log.info("appliances: a live hint for install %s not sent yet: %s", install_pk, exc)
        return False


def flush(pool=None):
    """Send every pending hint once (or with ``pool``, queue one delivery per install not already being
    sent to); returns how many were sent in this thread."""
    from .models import PendingChange

    pks = list(PendingChange.objects.order_by("install_id").values_list("install_id", flat=True))
    if pool is None:
        return sum(1 for pk in pks if _deliver_logged(pk))
    for pk in pks:
        with _lock:
            if pk in _inflight:
                continue
            _inflight.add(pk)
        pool.submit(_job, pk)
    return 0


def _job(install_pk):
    from django.db import close_old_connections

    try:
        _deliver_logged(install_pk)
    finally:
        close_old_connections()
        with _lock:
            _inflight.discard(install_pk)


def _run():
    from concurrent.futures import ThreadPoolExecutor

    from django.db import close_old_connections

    from .models import PendingChange

    pool = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="appliances-hint")
    while True:
        time.sleep(PERIOD)
        try:
            close_old_connections()
            if PendingChange.objects.exists():
                flush(pool)
        except Exception:  # noqa: BLE001 - the loop must survive anything
            log.exception("appliances: flushing live hints failed")


def start():
    """Start the flusher (once, in the server process). Rows written while it was down are sent then. Also
    the hub's wake runner (``broker.wake``), whose deferred wakes outlive a restart."""
    global _thread
    from broker import wake

    wake.start()
    with _lock:
        if _thread is not None:
            return
        _thread = threading.Thread(target=_run, name="appliances-feed", daemon=True)
    _thread.start()
