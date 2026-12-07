"""The install fence (M3 PR2, plan §2 lock 1): a transaction-scoped advisory lock per install.

Every change of an install's approved identity takes it **exclusively** first, before the install row
(``appliances.bindings.lock_identity``: token rotation and confirmation, reinstall, uninstall, image
changes). A result push takes it **shared** (``broker.events_bridge.send_to_install``) and only reads the
install row, so a push and an identity change never overlap, pushes never wait for each other, and no
row lock is held by a push (no cycle with the row order).

It is taken after ``rules._lock`` and ``GuestShares`` and before any ``AppInstall`` row. PostgreSQL only;
on another database (none in production or CI) it is a no-op.
"""
from django.db import connection

#: The advisory lock class (``history_fence`` uses 0x0B0D).
CLASS = 0x0B0E


def install(pk, shared=False):
    """Take install ``pk``'s fence to the end of the current transaction."""
    if connection.vendor != "postgresql" or pk is None:
        return
    fn = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
    with connection.cursor() as cur:
        cur.execute(f"SELECT {fn}(%s, %s)", [CLASS, int(pk)])
