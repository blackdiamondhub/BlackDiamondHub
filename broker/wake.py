"""Hub-originated wakes of sleeping on-demand apps (M8 plan §2.10).

When something an app's tile status depends on changes while the app sleeps (an appliance's verdict, an
incident, a share or a grant: ``appliances.feed``), the hub marks the tile "Checking..." (``hub.status``) and
asks here for the app to be woken so it can answer. Only hub code asks: an app's ``events.publish`` can't
carry ``wake`` (``broker.rpc``). Generic: nothing here knows any app.

- **One wake per install per** :data:`WINDOW`. A request inside the window is coalesced into one deferred
  wake at the window's end (``WakeState``); :func:`run_due` (a background thread, :func:`start`) runs it. So
  a flood costs at most one cold start per install per window, and never several at once.
- **Rechecked before every start** (:func:`_why_not`): the install is enabled, its build confirmed
  (``remote.dispatchable``), still on the token generation the request was made for, still reads appliances
  under its current grants, has a status hook, and the supervisor's view says it is idle (an admin's stop or a
  crash backoff is never undone). The memory budget is the install's own reservation, checked when it was
  installed (``hub.site`` ``memory_budget_mb``), so a wake doesn't change it.
- **Conditional start:** the supervisor starts it only while its desired state is still ``idle``, compared
  under the app's lock (``supervisor.start(if_desired="idle")``): an admin stop between the check and the
  hand-off wins (409 ``desired_changed``). A supervisor without ``conditional_start`` gets no wake at all.
- **Audited:** one ``app.wake`` entry per wake and one per dropped wake, with the reason and how many
  requests it stood for. Coalesced requests are counted, not audited one by one.
"""
import logging
import threading
import time
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

log = logging.getLogger(__name__)

#: Seconds between two hub wakes of one install.
WINDOW = 300
#: Seconds between :func:`run_due` passes.
PERIOD = 5.0
#: The supervisor state an app must be in to be woken: stopped for idleness, not by an admin or a crash.
IDLE = "idle"
#: The grants that make an install a recipient (as ``appliances_feed_wants``, for what it holds now).
READS = ("appliances.read", "appliances.history", "appliances.control")
OP = "app.wake"

_lock = threading.Lock()
_thread = None
_kick = threading.Event()


def _reads(install):
    return any(p == r or p.startswith(r + ":") for p in install.grants for r in READS)


def request(install, event, now=None):
    """Ask for a wake of ``install`` because of ``event`` (a short name). Returns ``"due"`` (it runs on the
    next :func:`run_due`) or ``"coalesced"`` (folded into the one already due, or deferred to the end of the
    window after the last wake)."""
    from .models import WakeState

    now = now or timezone.now()
    for _attempt in range(2):
        try:
            with transaction.atomic():
                state = WakeState.objects.select_for_update().filter(install_id=install.pk).first()
                if state is None:
                    state = WakeState.objects.create(install_id=install.pk)
                if state.deferred_until is not None:
                    state.coalesced += 1
                    outcome = "coalesced"
                else:
                    last = state.last_wake_at
                    if last is not None and now - last < timedelta(seconds=WINDOW):
                        state.deferred_until = last + timedelta(seconds=WINDOW)
                        state.coalesced += 1
                        outcome = "coalesced"
                    else:
                        state.deferred_until = now
                        outcome = "due"
                state.deferred_gen = install.generation
                state.deferred_event = str(event)[:64]
                state.save()
            break
        except IntegrityError:  # two first requests at once: the other created the row
            continue
    else:
        return "coalesced"
    _kick.set()
    return outcome


def run_due(now=None, wake=None):
    """Run every wake that is due by ``now``; returns ``[(app_id, outcome)]``. ``wake``: the function that
    does one (tests)."""
    from .models import WakeState

    now = now or timezone.now()
    out = []
    while True:
        with transaction.atomic():
            state = (WakeState.objects.select_for_update(skip_locked=True)
                     .filter(deferred_until__lte=now).order_by("deferred_until", "pk").first())
            if state is None:
                break
            claim = (state.install_id, state.deferred_gen, state.deferred_event or "event", state.coalesced)
            # The window starts now, whatever becomes of this wake: a dropped one doesn't make the next free.
            state.last_wake_at = now
            state.deferred_until = None
            state.coalesced = 0
            state.save()
        out.append((wake or _wake)(*claim))
    return out


def _why_not(install, generation):
    """Why ``install`` mustn't be woken now (a short reason), else None, and the supervisor's view of it."""
    from . import remote, supervisor

    if install is None:
        return "not_installed", None
    if not install.enabled:
        return "disabled", None
    if not remote.can_sleep(install):
        return "not_on_demand", None
    if generation is not None and install.generation != generation:
        return "generation_changed", None
    if not remote.dispatchable(install):
        return "held", None
    if not _reads(install):
        return "not_recipient", None
    if "status" not in ((install.manifest or {}).get("hooks") or ()):
        return "no_status", None
    try:
        view = supervisor.get_app(install.app_id)
    except supervisor.SupervisorError:
        return "supervisor_unavailable", None
    if view.get("running") is True:
        return "awake", view
    if view.get("desired") != IDLE:
        # An admin's stop, a crash backoff or anything else the hub didn't put it in: never undone here.
        return f"desired_{view.get('desired') or 'unknown'}", view
    return None, view


def _audit(app_id, allowed, reason, event, coalesced):
    from .models import AuditEntry

    detail = f"actor=hub; reason={reason}; event={event}; coalesced={coalesced}"
    AuditEntry.record(app_id, OP, allowed, detail)


def _wake(install_pk, generation, event, coalesced):
    """One wake, rechecked first. Returns ``(app_id, outcome)``: ``"woken"`` or the reason it was dropped."""
    from hub import status

    from . import lifecycle, supervisor
    from .models import AppInstall

    install = AppInstall.objects.filter(pk=install_pk).first()
    app_id = install.app_id if install is not None else f"#{install_pk}"
    reason, _view = _why_not(install, generation)
    if reason == "awake":
        # Absorbed: it got the change itself; only its tile needs reading again.
        lifecycle.seen(install)
        _pull(status, app_id)
    if reason is not None:
        if install is not None:
            _audit(app_id, False, reason, event, coalesced)
        log.info("%s: hub wake dropped (%s)", app_id, reason)
        return app_id, reason
    try:
        view = supervisor.start(app_id, wait=True, if_desired=IDLE)
    except supervisor.Unsupported:
        reason = "supervisor_unsupported"
    except supervisor.Conflict as exc:
        reason = "desired_changed" if exc.kind == "desired_changed" else "conflict"
    except supervisor.SupervisorError as exc:
        log.info("%s: hub wake failed: %s", app_id, exc)
        reason = "start_failed"
    else:
        if view.get("healthy") is False:
            reason = "unhealthy"
    if reason is not None:
        _audit(app_id, False, reason, event, coalesced)
        log.info("%s: hub wake dropped (%s)", app_id, reason)
        return app_id, reason
    lifecycle.seen(install)
    _audit(app_id, True, "event", event, coalesced)
    _pull(status, app_id)
    return app_id, "woken"


def _pull(status, app_id):
    try:
        status.pull(app_id)
    except Exception:  # noqa: BLE001 - the homepage asks again anyway
        log.exception("%s: reading its status after a wake failed", app_id)


def _run():
    from django.db import close_old_connections

    while True:
        _kick.wait(PERIOD)
        _kick.clear()
        try:
            close_old_connections()
            run_due()
        except Exception:  # noqa: BLE001 - the loop must survive anything
            log.exception("hub wakes: a pass failed")
            time.sleep(PERIOD)


def start():
    """Start the wake runner (once, in the server process). Wakes deferred before a restart run then."""
    global _thread
    with _lock:
        if _thread is not None:
            return
        _thread = threading.Thread(target=_run, name="hub-wakes", daemon=True)
    _thread.start()
