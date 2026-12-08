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


def settle():
    """Fold this transaction's notes now instead of at commit (tests run inside one transaction)."""
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cur:
        cur.execute("SET CONSTRAINTS appliances_feed_commit IMMEDIATE")
        cur.execute("SET CONSTRAINTS appliances_feed_commit DEFERRED")


def _data(fresh, row, shares):
    """``{rev, keys}`` for one PendingChange row as ``fresh`` may see it by itself (module docstring), or
    None: nothing to send. Any doubt is ``"*"``: it names nothing."""
    from .control import access, view

    if row["all_keys"]:
        return {"rev": row["rev"], "keys": ALL}
    try:
        capped = access.capped(fresh.app_id, shares)
        keys, every = [], False
        app = view.Principal()
        for key in sorted(set(row["keys"] or ())):
            if key == HUB:
                every = every or not capped
            elif isinstance(key, str) and view.viewable(fresh, app, key):
                keys.append(key)
    except Exception:  # noqa: BLE001 - not certain what it may see: say only that rev moved
        log.exception("appliances: a live hint for install %s fell back to everything", fresh.pk)
        return {"rev": row["rev"], "keys": ALL}
    if every:
        return {"rev": row["rev"], "keys": ALL}
    if not keys:
        return None
    return {"rev": row["rev"], "keys": keys}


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
    change has settled. A hint sent twice is harmless (the app re-reads)."""
    from broker import events_bridge, fence
    from broker.models import AppInstall
    from hub import guest_access

    from .control import access
    from .models import PendingChange

    with transaction.atomic():
        shares = guest_access.share_row_for_share()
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
    """Start the flusher (once, in the server process). Rows written while it was down are sent then."""
    global _thread
    with _lock:
        if _thread is not None:
            return
        _thread = threading.Thread(target=_run, name="appliances-feed", daemon=True)
    _thread.start()
