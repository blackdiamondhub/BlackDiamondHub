"""The journal of image-changing supervisor requests (hub M2, :class:`broker.models.PendingOp`).

Every request that can change an app's build (an install, an update, a rebuild, a rollback) carries an
operation id, and the supervisor keeps each operation's outcome. The hub writes the id here and commits it
BEFORE it sends the request (:func:`begin`), and deletes it once the outcome is final (:func:`finish`).
So a hub that restarts, or loses a reply, still knows which requests may be on their way. Anything that
re-pairs an app's token or rolls it back first settles every operation of that app with the supervisor
(:func:`settle`: asked, and marked dead if never seen, so a late arrival is refused) and holds while one
can't be settled. ``broker.supervisor`` refuses to send an image-changing request whose operation isn't
journaled (:func:`journaled`): that is the one enforcement point.
"""
import logging

from django.db import transaction

log = logging.getLogger(__name__)

FINAL = ("applied", "refused", "dead")


class NotOutside(RuntimeError):
    """:func:`begin` inside a transaction: the journal row would be durable only after the request."""


def _outside_transactions():
    conn = transaction.get_connection()
    blocks = getattr(conn, "atomic_blocks", None)
    if blocks is None:  # a Django without the list: only the flag
        inside = conn.in_atomic_block
    else:  # the test case's own blocks don't count (each test runs in one)
        inside = any(not getattr(b, "_from_testcase", False) for b in blocks)
    if inside:
        raise NotOutside("an operation is journaled before its request, outside any transaction "
                         "(inside one it would be on record only after the request was sent)")


def begin(app_id, kind, image="", generation=None):
    """A new operation id for ``app_id``'s request ``kind``, on record (committed) before it is sent."""
    from . import supervisor
    from .models import PendingOp

    _outside_transactions()
    op = supervisor.new_op()
    PendingOp.objects.create(app_id=app_id, op=op, kind=kind, image=image or "",
                             generation=generation or None)
    return op


def journaled(op):
    from .models import PendingOp

    return bool(op) and PendingOp.objects.filter(op=op).exists()


def finish(op):
    """``op``'s outcome is final (its reply came, or the supervisor's record says so): off the journal."""
    from .models import PendingOp

    if op:
        PendingOp.objects.filter(op=op).delete()


def outstanding(app_id):
    from .models import PendingOp

    return list(PendingOp.objects.filter(app_id=app_id).order_by("created", "pk"))


def settle(app_id, view=None):
    """Settle every journaled operation of ``app_id`` with the supervisor (``supervisor.settle_op``: one
    never seen is marked dead first, so it is refused if it arrives late). True when none is left; False
    (hold: nothing may be re-paired) while one's outcome can't be told (the supervisor can't be reached,
    the operation is still running, or its outcome is ``unknown``).

    An ``applied`` operation changed the build while the hub may not have followed it (it stopped, or lost
    the reply, before ``services._follow_live``): it comes off the journal only in the transaction that
    puts the row on the version installed (``services.close_applied``, the one close of an applied
    operation), read from ``view`` (the supervisor's, when the caller has one) or asked now; while that
    can't be told it stays (False: held)."""
    from . import services, supervisor

    for row in outstanding(app_id):
        outcome = supervisor.settle_op(row.op, app_id)
        if outcome not in FINAL:
            log.warning("%s: operation %s (%s) is %s; held until it is settled", app_id, row.op, row.kind,
                        outcome)
            return False
        if outcome == "applied":
            try:
                followed = services.close_applied(app_id, [row.op], view=view)
            except services.OutcomeUnknown as exc:
                followed = None
                log.warning("%s", exc)
            if followed is None:
                log.warning("%s: operation %s (%s) applied, but what is installed can't be told yet; held",
                            app_id, row.op, row.kind)
                return False
            log.info("%s: operation %s (%s) settled: applied, followed", app_id, row.op, row.kind)
            continue
        log.info("%s: operation %s (%s) settled: %s", app_id, row.op, row.kind, outcome)
        finish(row.op)
    return True
