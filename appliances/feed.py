"""Live hints for the Appliances app (M8 plan §2.4): ``_appliances/changed`` ``{rev, keys}``.

The database keeps the record (migration ``0012_feed``): every table :mod:`appliances.control.view` reads has a
row trigger, and each committed transaction that touched one bumps ``ViewRev`` once and merges what it touched
into one ``PendingChange`` row per install that may read appliances. Nothing in Python has to remember to call
anything, and a rolled-back writer leaves nothing.

:func:`flush` (about once a second, from :func:`start`) sends each pending row to its install, filtered to what
that install may see by itself under its effective cap (the ticketless view; plan §2.2, live-hints ruling):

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

#: The tables ``appliances.view`` reads for what it shows; each has the ``appliances_feed`` trigger
#: (``0012_feed.TRIGGERS``; appliances/tests/test_app_feed.py holds the two to each other and to the view).
WATCHED = frozenset({
    "appliances_appliance", "appliances_currentvalue", "appliances_activesignal", "appliances_incident",
    "appliances_delivery", "appliances_controlapproval", "appliances_command", "appliances_intent",
    "appliances_controloverride", "appliances_mapping", "appliances_binding", "broker_appinstall",
    "hub_settings_guestshares", "hub_settings_appsetting",
})

_lock = threading.Lock()
_thread = None


def settle():
    """Fold this transaction's notes now instead of at commit (tests run inside one transaction)."""
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cur:
        cur.execute("SET CONSTRAINTS appliances_feed_commit IMMEDIATE")
        cur.execute("SET CONSTRAINTS appliances_feed_commit DEFERRED")


def payload(row):
    """``(generation, {rev, keys})`` for one PendingChange row, or ``(None, None)``: nothing to send. Read in
    one snapshot, as the install's own view would be."""
    from broker.models import AppInstall

    from .control import access, view

    with view.snapshot():
        fresh = AppInstall.objects.filter(pk=row["install_id"]).first()
        if fresh is None or not fresh.enabled or not fresh.generation:
            return None, None
        if row["all_keys"]:
            return fresh.generation, {"rev": row["rev"], "keys": ALL}
        capped = access.capped(fresh.app_id, access.shared_list())
        keys, every = [], False
        app = view.Principal()
        for key in sorted(set(row["keys"] or ())):
            if key == HUB:
                every = every or not capped
            elif isinstance(key, str) and view.viewable(fresh, app, key):
                keys.append(key)
    if every:
        return fresh.generation, {"rev": row["rev"], "keys": ALL}
    if not keys:
        return None, None
    return fresh.generation, {"rev": row["rev"], "keys": keys}


def flush():
    """Send every pending hint once; returns how many were sent. A row is cleared only at the rev it was read
    at, so a change merged into it meanwhile is sent on the next flush. A full send queue keeps it."""
    from broker import events_bridge

    from .models import PendingChange

    sent = 0
    for row in list(PendingChange.objects.order_by("pk").values("pk", "install_id", "keys", "all_keys", "rev")):
        try:
            generation, data = payload(row)
        except Exception:  # noqa: BLE001 - one install never stops the others
            log.exception("appliances: a live hint for install %s failed", row["install_id"])
            continue
        if data is not None and not events_bridge.send_to_install(row["install_id"], generation, TOPIC, data):
            continue
        sent += data is not None
        with transaction.atomic():
            PendingChange.objects.filter(pk=row["pk"], rev=row["rev"]).delete()
    return sent


def _run():
    from django.db import close_old_connections

    from .models import PendingChange

    while True:
        time.sleep(PERIOD)
        try:
            close_old_connections()
            if PendingChange.objects.exists():
                flush()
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
