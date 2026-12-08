"""Hub-originated wakes of sleeping on-demand apps (M8 plan §2.10).

Two kinds of request, one path:

- **Scoped** (``scope={check: [keys]}``): something an app's tile status depends on changed while it sleeps (an
  appliance's verdict or incident, a share or a grant: ``appliances.feed``). The hub marks the tile
  "Checking..." (``hub.status``) and asks here for a wake. The scope is the keys the app could see when it was
  asked; ``check`` (a dotted ``(install, keys) -> bool``) is asked again when the wake runs, so a key the app
  lost meanwhile (an unshare, an unbind, a lost grant) wakes nothing.
- **Unscoped** (``scope=None``): a time-driven status read (``hub.status``: no last good line, or one older
  than the app's ``wake_every``). It carries no information about any change.

Only hub code asks: an app's ``events.publish`` can't carry ``wake`` (``broker.rpc``). Generic: nothing here
knows any app.

- **One wake per install per** :data:`WINDOW`. A request inside the window is coalesced into one deferred
  wake at the window's end (``WakeState``), its scope merged (unscoped wins; scoped keys are unioned, at most
  :data:`MAX_KEYS` per check). :func:`run_due` (a background thread, :func:`start`) runs it.
- **Claimed, not consumed.** :func:`run_due` moves the request into ``claim`` with a lease
  (:data:`LEASE`) in one transaction and clears it only after the wake has an outcome. A restart in between
  leaves the claim, which runs again once the lease has passed (at most :data:`MAX_TRIES` times).
- **Rechecked before every start** (:func:`_why_not`, then the scope): the install is enabled, its build
  confirmed (``remote.dispatchable``), still on the token generation the request was made for, has a status
  hook, and the supervisor's view says it is idle (an admin's stop or a crash backoff is never undone).
- **Handed off under the authority locks** (r2 H2, :func:`_handoff`): after the supervisor's view is read,
  the install and the scope are read again, and the start handed to the supervisor, in one transaction
  holding what every revocation orders against, in the live hints' order: the guest list ``FOR SHARE``
  (sharing), the install's fence shared (its token) and its row ``FOR SHARE`` (its grants, enabled state),
  then whatever the scope check takes (``appliances.feed``: the appliances' visibility fences). A revocation
  either commits before (seen: nothing starts) or waits until the start is handed off (it then revokes a
  running app, as any revocation does). Each lock after the guest list waits at most
  :data:`LOCK_TIMEOUT_MS`; a busy one (or a check raising :class:`Busy`) keeps the claim for a retry after
  the lease. Health is waited for after the locks are released.
- **Conditional start:** ``supervisor.start(if_desired="idle")`` goes to the supervisor's conditional route,
  which compares the desired state under the app's lock. An admin stop between the check and the hand-off
  wins (409 ``desired_changed``). A supervisor without the route (an old or rolled-back one) answers 404 and
  starts nothing: the wake is dropped (fails closed).
- **Audited:** one ``app.wake`` entry per wake and one per dropped wake, with the reason and how many
  requests it stood for. Coalesced requests are counted, not audited one by one.
"""
import logging
import secrets
import threading
import time
from datetime import timedelta
from importlib import import_module

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

log = logging.getLogger(__name__)

#: Seconds between two hub wakes of one install.
WINDOW = 300
#: Seconds between :func:`run_due` passes.
PERIOD = 5.0
#: Seconds a claimed wake may run before another pass takes it over (a start waits up to the supervisor's
#: start timeout, well under this).
LEASE = 180
#: Times a claimed wake is tried before it is given up (audited ``abandoned``).
MAX_TRIES = 3
#: Keys kept per check in a deferred scope.
MAX_KEYS = 256
#: The supervisor state an app must be in to be woken: stopped for idleness, not by an admin or a crash.
IDLE = "idle"
OP = "app.wake"

#: Each lock :func:`_handoff` takes after the guest list waits at most this long.
LOCK_TIMEOUT_MS = 200
#: Seconds to wait for a woken app's health check, after the hand-off.
HEALTH_WAIT = 45.0
HEALTH_POLL = 0.5
#: Off only in the negative-control test, to show what the hand-off locks prevent.
HANDOFF_LOCKS = True
#: Tests: called inside the hand-off, after the scope check and before the start.
_after_scope = None

_lock = threading.Lock()
_thread = None
_kick = threading.Event()


#: Seconds added to a conditional start's deadline before the hub lets go of the authority locks after
#: a lost reply (rounding; the hub and the supervisor read the same host clock).
CLOCK_MARGIN = 0.25
#: Test switch (negative control): False lets go of the locks at once after a lost reply.
WAIT_OUT = True


class Busy(Exception):
    """A lock the hand-off needs is held by a writer: try again later (the claim stays)."""


def merge_scope(a, b):
    """The scope of two coalesced requests: unscoped (None) if either is, else the keys unioned per check."""
    if a is None or b is None:
        return None
    out = {}
    for scope in (a, b):
        for check, keys in scope.items():
            have = out.setdefault(check, [])
            for k in keys:
                if k not in have and len(have) < MAX_KEYS:
                    have.append(k)
    return out


def _clean_scope(scope):
    if scope is None:
        return None
    return {str(c): [str(k) for k in keys][:MAX_KEYS] for c, keys in scope.items() if keys}


def request(install, event, now=None, scope=None):
    """Ask for a wake of ``install`` because of ``event`` (a short name), for ``scope`` (module docstring).
    Returns ``"due"`` (it runs on the next :func:`run_due`), ``"coalesced"`` (folded into the one already
    due, or deferred to the end of the window after the last wake) or ``"empty"`` (a scope with no keys:
    nothing to wake for). Call it inside the caller's transaction to make the hand-off atomic with it: the
    runner is kicked only once that commits."""
    from .models import WakeState

    scope = _clean_scope(scope)
    if scope is not None and not scope:
        return "empty"
    now = now or timezone.now()
    for _attempt in range(2):
        try:
            with transaction.atomic():
                state = WakeState.objects.select_for_update().filter(install_id=install.pk).first()
                if state is None:
                    state = WakeState.objects.create(install_id=install.pk)
                if state.deferred_until is not None:
                    state.coalesced += 1
                    # Never merged across a token rotation (r2 M3): what was asked for the old generation
                    # would be dropped anyway (generation_changed); only this request stands.
                    same = state.deferred_gen == install.generation
                    state.deferred_scope = merge_scope(state.deferred_scope, scope) if same else scope
                    outcome = "coalesced"
                else:
                    state.deferred_scope = scope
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
    transaction.on_commit(_kick.set)
    return outcome


def _claim(now):
    """Claim the next wake due by ``now`` (or one whose lease has passed); returns ``(state pk, claim)`` or
    None. One transaction: the request moves into ``claim`` and the window starts, whatever becomes of it."""
    from .models import WakeState

    with transaction.atomic():
        state = (WakeState.objects.select_for_update(skip_locked=True)
                 .filter(Q(claimed_until__isnull=True, deferred_until__lte=now) | Q(claimed_until__lt=now))
                 .order_by("deferred_until", "pk").first())
        if state is None:
            return None
        if state.claimed_until is not None:
            # A pass that claimed it never finished (a restart, a crash): take it over.
            claim = dict(state.claim or {})
            claim["tries"] = int(claim.get("tries") or 1) + 1
        else:
            claim = {"gen": state.deferred_gen, "event": state.deferred_event or "event",
                     "scope": state.deferred_scope, "coalesced": state.coalesced, "tries": 1}
            # The window starts now: a dropped wake doesn't make the next free.
            state.last_wake_at = now
            state.deferred_until = None
            state.deferred_scope = None
            state.coalesced = 0
        claim["token"] = secrets.token_hex(8)
        state.claim = claim
        state.claimed_until = now + timedelta(seconds=LEASE)
        state.save()
        return state.pk, claim


def _finish(pk, token):
    """Clear the claim ``token`` (only that one: a pass that took it over owns it now)."""
    from .models import WakeState

    with transaction.atomic():
        state = WakeState.objects.select_for_update().filter(pk=pk).first()
        if state is not None and (state.claim or {}).get("token") == token:
            state.claim = None
            state.claimed_until = None
            state.save(update_fields=["claim", "claimed_until"])


def run_due(now=None, wake=None):
    """Run every wake that is due by ``now``; returns ``[(app_id, outcome)]``. ``wake``: the function that
    does one (tests)."""
    from .models import AppInstall, WakeState

    now = now or timezone.now()
    out = []
    while True:
        got = _claim(now)
        if got is None:
            break
        pk, claim = got
        install_pk = WakeState.objects.filter(pk=pk).values_list("install_id", flat=True).first()
        if claim["tries"] > MAX_TRIES:
            install = AppInstall.objects.filter(pk=install_pk).first()
            if install is not None:
                _audit(install.app_id, False, "abandoned", claim["event"], claim["coalesced"])
            out.append((install.app_id if install is not None else f"#{install_pk}", "abandoned"))
        else:
            got = (wake or _wake)(install_pk, claim["gen"], claim["event"], claim["coalesced"], claim.get("scope"))
            out.append(got)
            if got[1] == "busy":
                continue  # the claim stays: tried again once its lease has passed (at most MAX_TRIES)
        _finish(pk, claim["token"])
    return out


def _static_why_not(install, generation):
    """The reasons not to wake that the hub's own rows decide (no supervisor), else None."""
    from . import remote

    if install is None:
        return "not_installed"
    if not install.enabled:
        return "disabled"
    if not remote.can_sleep(install):
        return "not_on_demand"
    if generation is not None and install.generation != generation:
        return "generation_changed"
    if not remote.dispatchable(install):
        return "held"
    if "status" not in ((install.manifest or {}).get("hooks") or ()):
        return "no_status"
    return None


def _why_not(install, generation):
    """Why ``install`` mustn't be woken now (a short reason), else None, and the supervisor's view of it."""
    from . import supervisor

    reason = _static_why_not(install, generation)
    if reason is not None:
        return reason, None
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


def in_scope(install, scope):
    """Whether a wake for ``scope`` is still justified for ``install`` now: unscoped, or some check still
    passes for its keys. A check that fails to load or raises counts as no (fails closed)."""
    if scope is None:
        return True
    for check, keys in scope.items():
        try:
            mod, _, name = check.rpartition(".")
            if getattr(import_module(mod), name)(install, list(keys)):
                return True
        except Busy:
            raise
        except Exception:  # noqa: BLE001 - not certain: no wake
            log.exception("%s: wake scope check %s failed", install.app_id, check)
    return False


def _audit(app_id, allowed, reason, event, coalesced):
    from .models import AuditEntry

    detail = f"actor=hub; reason={reason}; event={event}; coalesced={coalesced}"
    AuditEntry.record(app_id, OP, allowed, detail)


def _wake(install_pk, generation, event, coalesced, scope=None):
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
        reason = _handoff(install_pk, generation, scope)
    except Busy:
        log.info("%s: hub wake waits (a lock it needs is busy)", app_id)
        return app_id, "busy"
    except supervisor.Unsupported:
        reason = "supervisor_unsupported"
    except supervisor.Conflict as exc:
        if exc.kind == "deadline_passed":  # queued at the supervisor past its deadline: nothing started
            log.info("%s: hub wake waits (the supervisor got to it too late)", app_id)
            return app_id, "busy"
        reason = "desired_changed" if exc.kind == "desired_changed" else "conflict"
    except supervisor.SupervisorError as exc:
        log.info("%s: hub wake failed: %s", app_id, exc)
        reason = "start_failed"
    if reason is None and not _healthy(app_id):
        reason = "unhealthy"
    if reason is not None:
        _audit(app_id, False, reason, event, coalesced)
        log.info("%s: hub wake dropped (%s)", app_id, reason)
        return app_id, reason
    lifecycle.seen(install)
    _audit(app_id, True, "event", event, coalesced)
    _pull(status, app_id)
    return app_id, "woken"


def _handoff(install_pk, generation, scope):
    """Read the install and the scope again and hand the start to the supervisor, in one transaction under
    the authority locks (module docstring, r2 H2). Returns the reason it wasn't handed off, or None. Raises
    :class:`Busy` when a lock isn't free in time, and the supervisor's errors."""
    from django.db import OperationalError, connection

    from hub import guest_access

    from . import fence, supervisor
    from .models import AppInstall

    try:
        with transaction.atomic():
            if HANDOFF_LOCKS:
                guest_access.share_row_for_share()
                if connection.vendor == "postgresql":
                    with connection.cursor() as cur:
                        cur.execute(f"SET LOCAL lock_timeout = '{int(LOCK_TIMEOUT_MS)}ms'")
                        fence.install(install_pk, shared=True)
                        cur.execute(f"SELECT id FROM {AppInstall._meta.db_table} WHERE id = %s FOR SHARE",
                                    [install_pk])
                        cur.fetchall()
            install = AppInstall.objects.filter(pk=install_pk).first()
            reason = _static_why_not(install, generation)
            if reason is None and not in_scope(install, scope):
                reason = "out_of_scope"
            if reason is not None:
                return reason
            if _after_scope is not None:
                _after_scope()
            # f2 r3 H1: the supervisor acts on this only if it decides by ``not_after``. If no answer comes
            # (it may still be queued there), the locks stay held until it can't any more, so a revoke or
            # an unshare commits only after the last moment the supervisor could have started the app.
            not_after = time.time() + supervisor.WAKE_DEADLINE
            try:
                supervisor.start(install.app_id, wait=False, if_desired=IDLE, not_after=not_after)
            except supervisor.NotSent:
                raise  # never reached it
            except supervisor.SupervisorUnavailable:
                if WAIT_OUT:
                    _wait_until(not_after + CLOCK_MARGIN)
                raise
    except OperationalError as exc:
        if "lock" in str(exc).lower():
            raise Busy(str(exc)) from exc
        raise
    return None


def _wait_until(at):
    """Sleep until wall-clock time ``at`` (the locks stay held)."""
    while True:
        left = at - time.time()
        if left <= 0:
            return
        time.sleep(min(left, 0.5))


def _healthy(app_id):
    """Whether ``app_id`` answers its health check within :data:`HEALTH_WAIT` (no lock held)."""
    from . import supervisor

    end = time.monotonic() + HEALTH_WAIT
    while True:
        try:
            if supervisor.health(app_id).get("healthy"):
                return True
        except supervisor.SupervisorError:
            pass
        if time.monotonic() >= end:
            return False
        time.sleep(HEALTH_POLL)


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
    """Start the wake runner (once, in the server process). Wakes deferred or claimed before a restart run
    then."""
    global _thread
    with _lock:
        if _thread is not None:
            return
        _thread = threading.Thread(target=_run, name="hub-wakes", daemon=True)
    _thread.start()