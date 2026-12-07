"""The person behind an app's command (M3 PR2, plan §3): re-validated under row locks, never trusted.

A page ticket names a session (and, for an admin, the user). :func:`hold` checks, from rows it locks
``FOR SHARE`` until the transaction ends, that this principal still stands:

1. the ``django_session`` row is read **without** a lock to learn the wall screen it names, if any;
2. for a wall screen: its ``ScreenLease`` ``FOR SHARE``, then the session row ``FOR SHARE`` (the order
   every wall-screen path takes them in: lease, then session);
3. both are re-validated from the locked rows: the session exists and hasn't expired, it still names
   the same screen, and for an admin the lease is this session's and hasn't ended;
4. for an admin, the user row ``FOR SHARE``: the session's backend is one this hub uses, the user is
   active and staff, it is the ticket's user, and the session's auth hash matches (a password change
   ends every other session; Django's fallback hashes count, as ``get_user`` counts them).

It never writes a session (no ``get_user``, which flushes one whose hash fails). Held from accept to
commit, and again in the final check through the handoff, so a sign-out, a lease change, a password
change, a demotion or a deactivation either committed first (and :class:`Gone` is raised: nothing is
sent) or waits until the write was handed over. Returns ``principal_until``: when the session or the
lease ends, the latest the Runner may write for it (time ends them without a row changing).

A guest's ticket names its (anonymous or non-staff) session only: the session must still exist and not
have expired. The lease is only an admin's: a signed-out wall screen is a guest's screen.

The session key is kept with an open command, encrypted (:func:`seal`, HKDF info
``bdh.command-principal.v1``), for the final check; cleared once the command ends; never logged.
"""
from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY, get_user_model
from django.contrib.sessions.models import Session
from django.db import connection
from django.utils import timezone
from django.utils.crypto import constant_time_compare

ADMIN, GUEST = "admin", "guest"
REF_INFO = b"bdh.command-principal.v1"


class Gone(Exception):
    """The principal doesn't stand any more (no detail: the caller says ``bad_ticket`` or
    ``authority_changed``)."""


def _decode(data):
    from importlib import import_module

    try:
        return import_module(settings.SESSION_ENGINE).SessionStore().decode(data) or {}
    except Exception:  # noqa: BLE001 - a session that can't be read is no principal
        return {}


def _session_row(sk, lock):
    table = Session._meta.db_table
    with connection.cursor() as cur:
        cur.execute(f"SELECT session_data, expire_date FROM {table} WHERE session_key = %s"
                    + (" FOR SHARE" if lock else ""), [sk])
        return cur.fetchone()


def _lease_row(public_id, lock=True):
    from wallscreens.models import ScreenLease, WallScreen

    lease, screen = ScreenLease._meta.db_table, WallScreen._meta.db_table
    with connection.cursor() as cur:
        cur.execute(f"SELECT l.session_key, l.expires FROM {lease} l JOIN {screen} s ON s.id = l.screen_id "
                    f"WHERE s.public_id = %s" + (" FOR SHARE OF l" if lock else ""), [public_id])
        return cur.fetchone()


def _lock_user(uid, lock=True):
    if lock:
        table = get_user_model()._meta.db_table
        with connection.cursor() as cur:
            cur.execute(f"SELECT id FROM {table} WHERE id = %s FOR SHARE", [uid])
            if cur.fetchone() is None:
                return None
    return get_user_model().objects.filter(pk=uid).first()


def _hash_ok(user, got):
    if not isinstance(got, str) or not got:
        return False
    if constant_time_compare(got, user.get_session_auth_hash()):
        return True
    fallbacks = getattr(user, "get_session_auth_fallback_hash", None)
    return bool(fallbacks) and any(constant_time_compare(got, h) for h in fallbacks())


def hold(sk, uid, cls, now=None):
    """Lock and re-validate the principal (module docstring); its ``principal_until``. In a transaction.
    Raises :class:`Gone`."""
    return _stands(sk, uid, cls, now, lock=True)


def check(sk, uid, cls, now=None):
    """:func:`hold`'s checks with plain reads and no row lock (plan §2.1): for read ops, which hold no
    locks and must not take any. The same predicate as :func:`hold` (one function, so the two can't
    drift); the answer is as of now, and a write re-checks with :func:`hold`. Raises :class:`Gone`."""
    return _stands(sk, uid, cls, now, lock=False)


def _stands(sk, uid, cls, now, *, lock):
    from wallscreens.core import SESSION_DEVICE

    now = now or timezone.now()
    if not isinstance(sk, str) or not sk or cls not in (ADMIN, GUEST):
        raise Gone()
    first = _session_row(sk, lock=False)
    if first is None:
        raise Gone()
    screen = _decode(first[0]).get(SESSION_DEVICE) or None
    lease = None
    if screen:
        lease = _lease_row(screen, lock=lock)
    row = _session_row(sk, lock=lock) if lock else first
    if row is None or row[1] is None or row[1] <= now:
        raise Gone()
    data = _decode(row[0])
    if (data.get(SESSION_DEVICE) or None) != screen:
        raise Gone()  # it names another screen now: decided again from scratch, by the next ticket
    until = row[1]
    if cls == GUEST:
        return until
    if screen:
        if lease is None or not lease[0] or not constant_time_compare(lease[0], sk):
            raise Gone()
        if lease[1] is not None:
            if lease[1] <= now:
                raise Gone()
            until = min(until, lease[1])
    if data.get(BACKEND_SESSION_KEY) not in tuple(settings.AUTHENTICATION_BACKENDS):
        raise Gone()
    try:
        session_uid = get_user_model()._meta.pk.to_python(data.get(SESSION_KEY))
    except Exception:  # noqa: BLE001
        raise Gone() from None
    if session_uid is None or session_uid != uid:
        raise Gone()
    user = _lock_user(session_uid, lock=lock)
    if user is None or not user.is_active or not user.is_staff or not _hash_ok(user, data.get(HASH_SESSION_KEY)):
        raise Gone()
    return until


# -- the session key kept with an open command ---------------------------------------------------------

def _f():
    from broker.tickets import derive

    return Fernet(derive(REF_INFO))


def seal(sk):
    return _f().encrypt(sk.encode()).decode() if sk else ""


def unseal(ref):
    """The session key in ``ref``, or "" (none, or not readable: the final check then refuses)."""
    if not ref:
        return ""
    try:
        return _f().decrypt(ref.encode()).decode()
    except (InvalidToken, ValueError):
        return ""
