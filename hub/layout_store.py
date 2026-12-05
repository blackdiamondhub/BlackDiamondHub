"""The hub-wide home layout (``AppSetting hub/home_layout``) with revisions.

Settings → Home layout and the home screen's edit mode both write it through
:func:`write`, which only succeeds against the revision the writer started
from; otherwise it raises :class:`Conflict` with what is stored now.
"""
import hashlib
import json

from django.db import IntegrityError, transaction

from .modes import LAYOUT_APP, LAYOUT_KEY

NONE = "none"  # the revision when nothing is saved (the default layout)
RESET = object()  # write() value that deletes the saved layout


class Conflict(Exception):
    def __init__(self, value, rev):
        self.value, self.rev = value, rev
        super().__init__(f"the home layout changed (now {rev})")


def rev_of(value):
    if value is None:
        return NONE
    canon = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha1(canon.encode()).hexdigest()[:16]


def _row(lock=False):
    from hub_settings.models import AppSetting

    rows = AppSetting.objects.filter(app_id=LAYOUT_APP, key=LAYOUT_KEY)
    if lock:
        rows = rows.select_for_update()
    return rows.first()


def read():
    """``(value or None, rev)`` straight from the database (not the settings cache)."""
    row = _row()
    value = row.value if row is not None and isinstance(row.value, dict) else None
    return value, rev_of(value)


def _clear_cache():
    from hub_settings import store

    store.clear()


def write(base_rev, value, user=None):
    """Save ``value`` (or delete the row for :data:`RESET`) if the stored rev is ``base_rev``.

    ``value`` may be a function of the stored value, called under the lock
    (it may raise to refuse the write). Returns the new rev; raises
    :class:`Conflict` when the layout changed since ``base_rev``.
    """
    from hub_settings.models import AppSetting

    with transaction.atomic():
        row = _row(lock=True)
        current = row.value if row is not None and isinstance(row.value, dict) else None
        if rev_of(current) != base_rev:
            raise Conflict(current, rev_of(current))
        if callable(value):
            value = value(current)
        by = user if getattr(user, "is_authenticated", False) else None
        if value is RESET:
            if row is not None:
                row.delete()
            new = None
        elif row is not None:
            row.value, row.updated_by = value, by
            row.save(update_fields=["value", "updated_by", "updated_at"])
            new = value
        else:
            try:
                with transaction.atomic():
                    AppSetting.objects.create(app_id=LAYOUT_APP, key=LAYOUT_KEY, value=value, updated_by=by)
            except IntegrityError:  # another first save won the race
                now, _rev = read()
                raise Conflict(now, rev_of(now)) from None
            new = value
        transaction.on_commit(_clear_cache)
    return rev_of(new)
