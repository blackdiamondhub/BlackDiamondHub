"""S15's authority values (seam ``seam-S15``): ``binding_gen`` and ``auth_epoch``.

- ``binding_gen`` is the pk of the appliance's active :class:`~appliances.models.Binding`. Every bind,
  rebind and unbind makes or ends a row, and pks are never reused, so it changes whenever the binding
  does.
- ``auth_epoch`` is :class:`~appliances.models.AuthEpoch` (one row per appliance: 0009 seeds the ones
  there were, :func:`ensure` makes it with each new one and again at approval). A missing row reads as
  ``authority_changed``: :func:`share` gives None for it, which never equals a captured value.

Lock order: the appliance row, then its epoch row (``FOR SHARE`` to read it for a command, ``FOR
UPDATE`` in pk order to bump it, F() increment), then its binding. A bump waiting for a command's share
lock lands after that command's write; one that commits first makes the command
``refused(authority_changed)``.
"""
from django.db import connection
from django.db.models import F
from django.utils import timezone

from ..models import AuthEpoch, Binding

MISSING = None


def _gen(appliance_pk):
    return (Binding.objects.filter(appliance_id=appliance_pk, until__isnull=True)
            .values_list("pk", flat=True).first())


def share(appliance_pk):
    """In a transaction, under the appliance's lock: take its epoch row ``FOR SHARE`` (held to commit)
    and return ``(binding_gen, auth_epoch)``; ``auth_epoch`` is None when the row is missing,
    ``binding_gen`` None with no active binding."""
    with connection.cursor() as cur:
        cur.execute(f"SELECT auth_epoch FROM {AuthEpoch._meta.db_table} WHERE appliance_id = %s FOR SHARE",
                    [appliance_pk])
        row = cur.fetchone()
    return _gen(appliance_pk), (int(row[0]) if row else MISSING)


def current(appliance_pk):
    """``(binding_gen, auth_epoch)`` now, without a lock (display and tests)."""
    epoch = AuthEpoch.objects.filter(appliance_id=appliance_pk).values_list("auth_epoch", flat=True).first()
    return _gen(appliance_pk), (int(epoch) if epoch is not None else MISSING)


def usable(pair):
    """Whether a captured pair can authorise anything (a binding and an epoch row)."""
    return pair[0] is not None and pair[1] is not MISSING


def ensure(appliance_pk):
    """In a transaction, under the appliance's lock (or in the transaction that made it): give the
    appliance its epoch row if it has none. :func:`~appliances.bindings.create_appliance` calls it, and so
    does :func:`~appliances.control.policy.approve`, which every command needs first, so an appliance an
    older image made during a rollback gets its row before it can be commanded."""
    AuthEpoch.objects.bulk_create([AuthEpoch(appliance_id=appliance_pk)], ignore_conflicts=True)


def bump(*appliance_pks):
    """In a transaction: lock the appliances' epoch rows ``FOR UPDATE`` in pk order, then + 1 each.
    Callers that also hold appliance rows took those first (the one lock order)."""
    pks = sorted({int(pk) for pk in appliance_pks})
    if not pks:
        return
    list(AuthEpoch.objects.select_for_update().filter(appliance_id__in=pks).order_by("appliance_id")
         .values_list("appliance_id", flat=True))
    AuthEpoch.objects.filter(appliance_id__in=pks).update(auth_epoch=F("auth_epoch") + 1, updated=timezone.now())
