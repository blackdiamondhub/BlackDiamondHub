"""One install, update or uninstall per app at a time, across every hub process.

The web job registry (``broker.jobs``) only knows its own process, but apps
are also changed by the nightly auto-update loop, management commands and
MCP. A lease is a row in ``AppLease``: whoever holds it may change the app.

- Taking a held lease raises :class:`Busy`. It is only taken over when the
  holder can't still be working: it was taken before the hub last started
  (``boot_id`` differs), or its heartbeat is stale **and** the supervisor has
  no install running for the app. Age alone is never enough.
- An operation that fails while the supervisor may still be working (a wait
  that timed out) doesn't free its lease; it stops beating and the rule above
  frees it once the supervisor is idle.
- A held lease beats on its own, every ``BEAT_EVERY`` seconds, from a small
  thread (:class:`_Beater`), whatever the holder is doing (a supervisor call,
  fetching the manifest, waiting in a job queue). It keeps beating across the
  handoff to ``finish`` (for at most ``PENDING_BEAT_MAX``), and stops when the
  lease is released, left to the supervisor or taken over. Every write to the app
  (its record, a supervisor install or delete, its appliances) runs inside
  :func:`fence`, which locks the lease row by token for the write: a holder
  that was taken over can't write, and nothing can take the lease over while
  a write runs.
- ``install``/``update_to`` with ``wait=False`` hand the lease to ``finish``.
  The handoff is single-use and belongs to that install attempt: ``adopt``
  needs its token, only while the lease is still pending, and gives the lease
  a new token, so neither the handing-off caller nor a second ``adopt`` with
  the same token can use it again.
"""
import logging
import os
import socket
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from .errors import ServiceError

log = logging.getLogger(__name__)

BEAT_EVERY = 10.0  # seconds between heartbeats while waiting on the supervisor
STALE_AFTER = 60.0  # a heartbeat older than this may be taken over (if the supervisor is idle)
PENDING = "pending"  # the op of a lease handed from install/update to finish
# A handed-off lease that ``finish`` never adopts stops beating after this
# long, so a job that died before it started can't hold the app forever.
PENDING_BEAT_MAX = 600.0

_local = threading.local()
_boot = None


class LeaseError(ServiceError):
    pass


class Busy(LeaseError):
    """Someone else is changing the app."""

    def __init__(self, app_id, op):
        self.app_id, self.op = app_id, op
        doing = {"uninstall": "being uninstalled", "install": "installing",
                 PENDING: "finishing an install"}.get(op, "updating")
        super().__init__(f"{app_id} is {doing}; try again when it's finished")


class Lost(LeaseError):
    """The lease was taken over; the old holder must not change the app."""


def boot_id():
    """Changes whenever the hub (its container) starts; the same in all its processes."""
    global _boot
    if _boot is None:
        parts = []
        for path, pick in (("/proc/sys/kernel/random/boot_id", None), ("/proc/1/stat", 21)):
            try:
                with open(path) as f:
                    text = f.read().strip()
                parts.append(text if pick is None else text.rsplit(")", 1)[1].split()[pick - 2])
            except (OSError, IndexError):
                parts = []
                break
        # Without /proc (not Linux), each process counts as its own start.
        _boot = ":".join(parts) if parts else f"pid-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    return _boot


def _holder(op):
    return f"{os.environ.get('BDH_PROCESS') or 'web'}@{socket.gethostname()}:{os.getpid()} {op}"[:120]


def _supervisor_busy(app_id):
    """Whether the supervisor is still installing ``app_id`` (unreachable counts as busy)."""
    from . import supervisor

    try:
        view = supervisor.get_app(app_id) or {}
    except supervisor.SupervisorDisabled:
        return False
    except supervisor.NotFound as exc:
        return not exc.app_gone(app_id)  # only the explicit "unknown app" says it isn't installing
    except supervisor.SupervisorError:
        return True
    return view.get("status") == "installing" or bool(view.get("upgrade"))


def _takeable(row, now):
    if row.boot_id != boot_id():
        return True
    if now - row.heartbeat < timedelta(seconds=STALE_AFTER):
        return False
    return not _supervisor_busy(row.app_id)


class _Beater(threading.Thread):
    """Beats one lease (app and token) every ``BEAT_EVERY`` s until stopped.

    Stops by itself when the row under its token is gone (released, adopted
    under a new token, taken over) or, once handed off, after ``PENDING_BEAT_MAX``.
    """

    def __init__(self, app_id, token):
        super().__init__(name=f"lease-beat-{app_id}", daemon=True)
        self.app_id, self.token = app_id, token
        self.halt = threading.Event()
        self.until = None  # monotonic deadline once handed off

    def run(self):
        from django.db import connection

        from .models import AppLease

        try:
            while not self.halt.wait(BEAT_EVERY):
                if self.until is not None and time.monotonic() >= self.until:
                    log.warning("%s: the handed-off lease wasn't adopted; it stops beating", self.app_id)
                    return
                try:
                    if not AppLease.objects.filter(app_id=self.app_id, token=self.token).update(
                            heartbeat=timezone.now()):
                        return
                except Exception:  # noqa: BLE001 - a lost beat is retried; the holder's own checks fence it
                    log.warning("%s: lease heartbeat failed", self.app_id, exc_info=True)
                finally:
                    connection.close()  # don't hold a connection between beats
        finally:
            connection.close()


class Lease:
    def __init__(self, app_id, op, token):
        self.app_id, self.op, self.token = app_id, op, token
        self._beat_at = timezone.now()
        self.handed_off = False
        self._beater = _Beater(app_id, token)
        self._beater.start()

    def stop_beating(self):
        """Stop the heartbeat, waiting briefly (up to 2 s) for a beat already in flight to land."""
        self._beater.halt.set()
        if self._beater is not threading.current_thread() and self._beater.is_alive():
            self._beater.join(timeout=2)

    def _row(self):
        from .models import AppLease

        return AppLease.objects.filter(app_id=self.app_id, token=self.token)

    def check(self):
        """Raise :class:`Lost` unless this lease is still held."""
        if not self._row().exists():
            raise Lost(f"{self.app_id}: the {self.op} lease was taken over")

    @contextmanager
    def fence(self):
        """A transaction that holds this lease's row locked; :class:`Lost` if it was taken over.

        A takeover locks the same row, so it waits until the block ends; the
        block's database writes commit only if the lease was still ours.
        """
        with transaction.atomic():
            if not self._row().select_for_update().exists():
                raise Lost(f"{self.app_id}: the {self.op} lease was taken over")
            yield self

    def beat(self, force=False):
        now = timezone.now()
        if not force and (now - self._beat_at).total_seconds() < BEAT_EVERY:
            return
        self._beat_at = now
        if not self._row().update(heartbeat=now):
            raise Lost(f"{self.app_id}: the {self.op} lease was taken over")

    def hand_off(self):
        """Keep the lease for ``finish`` after the caller returns; returns the handoff token.

        From here this object is only the caller's record of the handoff: once
        ``adopt`` takes the lease the token changes and this object can't write.
        """
        if not self._row().update(op=PENDING, heartbeat=timezone.now()):
            self.stop_beating()
            raise Lost(f"{self.app_id}: the {self.op} lease was taken over")
        self.op, self.handed_off = PENDING, True
        # Keeps beating until finish adopts it (a new token stops this beater).
        self._beater.until = time.monotonic() + PENDING_BEAT_MAX
        return self.token

    def release(self):
        self.stop_beating()
        self._row().delete()

    def leave_to_supervisor(self):
        """Stop holding without freeing: the supervisor may still be working on the app.

        The row stays with its last heartbeat and stops beating, so once it is
        stale it is taken over only when the supervisor is idle for the app (or
        after a hub restart), never while the install it started still runs.
        """
        self.stop_beating()
        if not self._row().update(holder=(_holder(self.op) + " (left to the supervisor)")[:120]):
            return  # taken over: it's the new holder's now
        log.warning("%s: the %s ended while the supervisor may still be working; "
                    "its lease is kept until the supervisor is idle", self.app_id, self.op)


def acquire(app_id, op):
    """Take the lease on ``app_id`` for ``op`` or raise :class:`Busy`."""
    from .models import AppLease

    token = uuid.uuid4().hex
    now = timezone.now()
    fields = {"op": op, "token": token, "boot_id": boot_id(), "heartbeat": now, "holder": _holder(op)}
    with transaction.atomic():
        row = AppLease.objects.select_for_update().filter(app_id=app_id).first()
        if row is None:
            try:
                with transaction.atomic():
                    AppLease.objects.create(app_id=app_id, **fields)
            except IntegrityError:
                raise Busy(app_id, "install") from None
        elif _takeable(row, now):
            log.warning("%s: taking over the %s lease of %s (boot %s, heartbeat %s)",
                        app_id, row.op, row.holder, row.boot_id, row.heartbeat)
            for name, value in fields.items():
                setattr(row, name, value)
            row.save()
        else:
            raise Busy(app_id, row.op)
    return Lease(app_id, op, token)


def adopt(app_id, token=None):
    """``finish`` takes the lease install/update handed off with ``token``.

    Single-use: the lease must still be pending under ``token`` (else
    :class:`Lost`), and it gets a new token, so the handoff can't be adopted
    twice and the caller that handed it off can't write any more. Without a
    token (finishing an install the hub lost track of) this is a plain
    :func:`acquire`, which raises :class:`Busy` while any lease is live.
    """
    from .models import AppLease

    if token is None:
        return acquire(app_id, "finish")
    with transaction.atomic():
        row = AppLease.objects.select_for_update().filter(app_id=app_id).first()
        if row is None or row.token != token or row.op != PENDING:
            raise Lost(f"{app_id}: the install lease was taken over or already finished")
        row.token = uuid.uuid4().hex
        row.op, row.heartbeat, row.holder = "finish", timezone.now(), _holder("finish")
        row.save()
        return Lease(app_id, "finish", row.token)


def busy(app_id):
    """Whether an install, update or uninstall of ``app_id`` holds a live lease."""
    from .models import AppLease

    row = AppLease.objects.filter(app_id=app_id).first()
    return row is not None and not _takeable(row, timezone.now())


def current():
    """The lease the running operation holds in this thread, or None."""
    return getattr(_local, "lease", None)


@contextmanager
def holding(lease):
    """Make ``lease`` current while the block runs; release it after unless handed off.

    A block that fails (a wait that timed out, a request that broke) may leave
    the supervisor still installing the app: then the lease isn't freed but
    left to go stale (:meth:`Lease.leave_to_supervisor`), so nothing else
    changes the app until the supervisor is idle.
    """
    outer = current()
    _local.lease = lease
    failed = True
    try:
        yield lease
        failed = False
    finally:
        _local.lease = outer
        if not lease.handed_off:
            try:
                if failed and _supervisor_busy(lease.app_id):
                    lease.leave_to_supervisor()
                else:
                    lease.release()
            except Exception:  # noqa: BLE001 - never hide the real error
                log.exception("%s: couldn't release the %s lease", lease.app_id, lease.op)


@contextmanager
def held(app_id, op):
    """Take the lease on ``app_id`` for the block, unless this thread already holds it."""
    lease = current()
    if lease is not None and lease.app_id == app_id:
        yield lease
        return
    with holding(acquire(app_id, op)) as lease:
        yield lease


def beat():
    lease = current()
    if lease is not None:
        lease.beat()


def check():
    lease = current()
    if lease is not None:
        lease.check()


@contextmanager
def fence():
    """:meth:`Lease.fence` for this thread's lease (just a transaction when it holds none)."""
    lease = current()
    if lease is None:
        with transaction.atomic():
            yield None
    else:
        with lease.fence():
            yield lease
