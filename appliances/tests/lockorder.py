"""The one lock order (plan §18.4): fence, ``rules._lock``, then rows of install → appliance → auth epoch →
binding → mapping → control approval → command → attempt → intent → override → incident → delivery, several
rows of one table in pk order.

:func:`recording` records one test's transactions in detail. :data:`SUITE` watches every transaction of
every test the hub's test runner runs (``hub.test_runner``): a path that takes rows out of order fails
the test that ran it, wherever that test lives."""
import itertools
import os
import re
import threading
from contextlib import closing, contextmanager
from unittest import mock

from django.db import connection, transaction
from django.db.backends.signals import connection_created

from appliances import rules
from broker import leases

# The global order (plan §18.4). Python locks first, then rows in this table order.
ORDER = ["broker_appinstall", "appliances_appliance", "appliances_authepoch", "appliances_binding",
         "appliances_mapping", "appliances_controlapproval", "appliances_command", "appliances_commandattempt",
         "appliances_intent", "appliances_controloverride", "appliances_incident", "appliances_delivery"]
_FROM = re.compile(r'FROM "(\w+)"')


# Writes lock too: an UPDATE or DELETE locks its rows like FOR UPDATE, and an INSERT, or an UPDATE that
# sets a foreign key to a new non-null value, takes a KEY SHARE lock on the parent row, which waits for
# a FOR UPDATE on it. The rows an UPDATE/DELETE touches aren't parsed here, so it counts as a lock on
# the table unless the transaction already locked one of its rows.
_WRITE = re.compile(r'^\s*(UPDATE|DELETE FROM|INSERT INTO) "(\w+)"')
_BY_PK = re.compile(r'^\s*UPDATE "(\w+)" SET (.*) WHERE "\1"\."id" = %s$', re.S)
PARENTS = {  # child table: {foreign key column: parent table}
    "appliances_binding": {"install_id": "broker_appinstall", "appliance_id": "appliances_appliance"},
    "appliances_appliance": {"install_id": "broker_appinstall"},
    "appliances_mapping": {"appliance_id": "appliances_appliance"},
    "appliances_currentvalue": {"appliance_id": "appliances_appliance"},
    "appliances_activesignal": {"appliance_id": "appliances_appliance"},
    "appliances_incident": {"appliance_id": "appliances_appliance"},
    "appliances_authepoch": {"appliance_id": "appliances_appliance"},  # M5's table: a real FK
    "appliances_delivery": {"incident_id": "appliances_incident"},
    # Control (M3): no database constraint on the appliance, so no KEY SHARE lock on it; within control,
    # an attempt, request or intent row takes one on its command.
    "appliances_commandattempt": {"command_id": "appliances_command"},
    "appliances_commandrequest": {"command_id": "appliances_command"},
    "appliances_intent": {"command_id": "appliances_command"},
}
# Rows of these tables belong to one appliance and are only locked while that appliance's row is held,
# so going back from one to another (the next appliance's mapping after this one's incident) is fine.
CHILDREN = {"appliances_authepoch", "appliances_mapping", "appliances_controlapproval", "appliances_command",
            "appliances_commandattempt", "appliances_intent", "appliances_controloverride",
            "appliances_incident", "appliances_delivery"}
TOP = [t for t in ORDER if t not in CHILDREN]
PK_COLUMN = {"appliances_command": "command_id", "appliances_commandattempt": "attempt_id",
             "appliances_authepoch": "appliance_id"}


def _raw_cursor(context):
    """The backend's own cursor, past the execute wrappers (so this recorder isn't re-entered), still
    taking ``%s`` params on every backend. Closed with ``closing``: sqlite3's cursor is no context
    manager (#543)."""
    return closing(context["connection"].create_cursor())


def _set_param(set_clause, column):
    """The index (among the SET clause's params) of ``"column" = %s``, or None."""
    m = re.search(rf'"{column}" = %s', set_clause)
    return set_clause[:m.start()].count("%s") if m else None


class LockRecorder:
    """Records the rows each transaction locks, in order: ``SELECT … FOR UPDATE`` (with the pks, so
    several rows of install, appliance or binding must come in pk order), UPDATE/DELETE (the table) and
    the KEY SHARE lock a write takes on a parent row. Also whether the fence was ever taken while
    ``rules._lock`` was held."""

    def __init__(self):
        self.by_txn = {}
        self.pks = {}
        self.held = {}
        self.depth = 0
        self.inverted = []
        self.op = ""
        self.trace = {}  # transaction: [(table, the statement that took it)], to say where it went wrong

    def _key(self, context):
        """The transaction a statement runs in, or None to ignore it (outside any atomic block). Keyed
        by the database's own transaction id: a decorator's Atomic object is reused across calls."""
        if not context["connection"].atomic_blocks:
            return None
        with _raw_cursor(context) as raw:
            raw.execute("SELECT txid_current()")
            return (self.op, raw.fetchone()[0])

    def _take(self, txid, table, rows, sql=""):
        held = self.held.setdefault(txid, set())
        if rows is None:  # a write: the table, unless this transaction holds rows of it already
            if any(t == table for t, _pk in held):
                return
            rows = [(table, "*")]
        new = [r for r in rows if r not in held]
        if not new:
            return
        self.by_txn.setdefault(txid, []).append(table)
        self.trace.setdefault(txid, []).append(f"{table}: {' '.join(sql.split())[:240]}")
        self.pks.setdefault((txid, table), []).extend(pk for _t, pk in new if pk != "*")
        held |= set(new)

    def _key_shares(self, context, kind, table, sql, params):
        """The parent tables a write to ``table`` takes KEY SHARE locks in."""
        fks = PARENTS.get(table, {})
        if not fks or kind == "DELETE FROM":
            return []
        params = list(params or [])
        out = []
        if kind == "INSERT INTO":
            cols = re.findall(r'"(\w+)"', sql[sql.index("(") + 1:sql.index(")")])
            width = len(cols)
            for col, parent in fks.items():
                if col in cols:
                    i = cols.index(col)
                    if any(params[j] is not None for j in range(i, len(params), width)):
                        out.append(parent)
            return out
        by_pk = _BY_PK.match(sql)
        set_clause = by_pk.group(2) if by_pk else sql.split(" SET ", 1)[1].split(" WHERE ", 1)[0]
        for col, parent in fks.items():
            i = _set_param(set_clause, col)
            if i is None or params[i] is None:
                continue  # not set, or set to NULL: no lock on a parent
            if by_pk:  # unchanged keys aren't checked again
                with _raw_cursor(context) as raw:
                    raw.execute(f'SELECT "{col}" FROM "{table}" WHERE id = %s', [params[-1]])
                    row = raw.fetchone()
                if row is not None and row[0] == params[i]:
                    continue
            out.append(parent)
        return out

    def __call__(self, execute, sql, params, many, context):
        if many or self.paused():
            return execute(sql, params, many, context)
        txid = self._key(context)
        if txid is None:
            return execute(sql, params, many, context)
        write = _WRITE.match(sql)
        if write:
            kind, table = write.group(1), write.group(2)
            parents = self._key_shares(context, kind, table, sql, params)
            if parents or (table in ORDER and kind != "INSERT INTO"):
                for parent in parents:
                    if parent in ORDER:
                        self._take(txid, parent, None, sql)
                if table in ORDER and kind != "INSERT INTO":
                    self._take(txid, table, None, sql)
            return execute(sql, params, many, context)
        out = execute(sql, params, many, context)
        if "FOR UPDATE" in sql or "FOR SHARE" in sql:  # a share lock waits on an update lock too
            m = _FROM.search(sql)
            if m and m.group(1) in ORDER:
                # The database's own transaction id: a decorator's Atomic object is reused across calls.
                table = m.group(1)
                with _raw_cursor(context) as raw:
                    # The rows it locked (already ours, so this can't wait), in the order it locked them.
                    # Its pks, whatever it selects (.exists() selects a constant, values_list() a column).
                    head = re.match(r'^\s*SELECT .*? FROM ', sql, re.S).group(0)
                    raw.execute(f'SELECT "{table}"."{PK_COLUMN.get(table, "id")}" FROM ' + sql[len(head):],
                                list(params or [])[head.count('%s'):])  # (.exists() selects %s AS "a")
                    rows = [(table, r[0]) for r in raw.fetchall()]
                self._take(txid, table, rows, sql)
        return out

    def paused(self):
        return False

    def violations(self):
        out = []
        self.explained = []
        for txid, tables in self.by_txn.items():
            op = txid[0]
            max_rank = -1
            for t in tables:
                rank = ORDER.index(t)
                if rank < max_rank and not (t in CHILDREN and ORDER[max_rank] in CHILDREN):
                    out.append([op] + tables)
                    self.explained.append("\n    ".join([str([op] + tables)] + self.trace.get(txid, [])))
                    break
                max_rank = max(max_rank, rank)
        for ((op, *_txid), table), pks in self.pks.items():
            if table in TOP and pks != sorted(pks):
                out.append([op, table, "pk order"] + pks)
        return out + self.inverted


@contextmanager
def recording(test):
    """Record one test's transactions in detail (``rec.op`` labels them; ``rec.violations()``). The
    suite-wide recorder (:data:`SUITE`) stands aside meanwhile, so a test may invert the order on purpose
    to show this one sees it."""
    rec = LockRecorder()
    real_lock, real_fence = rules._lock, leases.fence

    class Lock:
        def __enter__(self):
            real_lock.acquire()
            rec.depth += 1

        def __exit__(self, *exc):
            rec.depth -= 1
            real_lock.release()

        def acquire(self, *a, **k):
            return real_lock.acquire(*a, **k)

        def release(self):
            real_lock.release()

    @contextmanager
    def fence(*a, **k):
        if rec.depth:
            rec.inverted.append(["rules._lock", "fence"])
        with real_fence(*a, **k):
            yield

    SUITE.pause += 1
    try:
        with mock.patch.object(rules, "_lock", Lock()), mock.patch.object(leases, "fence", fence), \
                connection.execute_wrapper(rec):
            yield rec
    finally:
        SUITE.pause -= 1


class SuiteRecorder(LockRecorder):
    """:class:`LockRecorder` for the whole suite: on every connection (``connection_created``), keyed by
    the outermost atomic block the code under test opened (a ``TestCase``'s own blocks don't count, so
    each logical transaction is checked by itself even inside a test's rollback transaction)."""

    def __init__(self):
        super().__init__()
        self.op = "suite"
        self.pause = 0
        self.mutex = threading.Lock()
        # Per thread: the connections Django is flushing in it right now (_skip_sqlite_flush).
        self._flushing = threading.local()

    def paused(self):
        return self.pause > 0

    @contextmanager
    def flushing(self, conn):
        """Ignore ``conn``'s statements in this thread meanwhile (Django's own flush, #543)."""
        conns = self._flushing.__dict__.setdefault("conns", [])
        conns.append(conn)
        try:
            yield
        finally:
            conns.remove(conn)

    def _key(self, context):
        conn = context["connection"]
        if any(c is conn for c in getattr(self._flushing, "conns", ())):
            return None
        blocks = conn.atomic_blocks
        if len(blocks) <= _testcase_blocks(blocks):
            return None
        return (self.op, conn.alias, getattr(conn, "_lockorder_serial", None))

    def _take(self, txid, table, rows, sql=""):
        with self.mutex:
            super()._take(txid, table, rows, sql)

    def take_violations(self):
        """``(violations, the statements behind each)``, and forget them."""
        with self.mutex:
            out = self.violations()
            explained = self.explained
            self.by_txn, self.pks, self.held, self.inverted, self.trace = {}, {}, {}, [], {}
        return out, explained


SUITE = SuiteRecorder()
_serial = itertools.count(1)


def _testcase_blocks(blocks):
    """How many of ``blocks`` (outermost first) a ``TestCase`` opened itself."""
    n = 0
    for block in blocks:
        if not getattr(block, "_from_testcase", False):
            break
        n += 1
    return n


def _install_on(conn):
    if SUITE not in conn.execute_wrappers:
        conn.execute_wrappers.append(SUITE)


def install():
    """Watch every connection, and number each outermost atomic block the code under test opens."""
    from django.db import connections

    real_enter = transaction.Atomic.__enter__
    if getattr(real_enter, "_lockorder", False):
        return

    def enter(self):
        real_enter(self)
        conn = transaction.get_connection(self.using)
        blocks = conn.atomic_blocks
        if blocks and blocks[-1] is self and len(blocks) == _testcase_blocks(blocks) + 1:
            conn._lockorder_serial = next(_serial)

    enter._lockorder = True
    transaction.Atomic.__enter__ = enter
    if os.environ.get("BDH_LOCKORDER_RECORD_SQLITE_FLUSH") != "1":  # "1": test_lockorder_suite's control
        _skip_sqlite_flush()
    connection_created.connect(_created, weak=False, dispatch_uid="appliances.lockorder")
    for conn in connections.all(initialized_only=True):
        _install_on(conn)


def _skip_sqlite_flush():
    """Don't record the statements of Django's own SQLite flush (``execute_sql_flush``): a
    ``DELETE FROM`` per table, in set order, in one transaction. ``TransactionTestCase`` flushes in
    ``_post_teardown``, after the test's cleanups, so a recorded flush was blamed on the next test,
    whatever that test did (#543). Only that call's SQL on that connection in that thread is skipped:
    what runs around it (``post_migrate`` handlers, fixture loading), other threads and other
    connections are still recorded. Other backends are untouched (Postgres flushes with one
    ``TRUNCATE``, which is never recorded) and nothing is patched unless a database is SQLite."""
    from django.conf import settings

    if not any(db["ENGINE"] == "django.db.backends.sqlite3" for db in settings.DATABASES.values()):
        return
    from django.db.backends.sqlite3.base import DatabaseWrapper  # (operations alone is a circular import)

    DatabaseOperations = DatabaseWrapper.ops_class
    real = DatabaseOperations.execute_sql_flush
    if getattr(real, "_lockorder", False):
        return

    def execute_sql_flush(self, sql_list):
        with SUITE.flushing(self.connection):
            return real(self, sql_list)

    execute_sql_flush._lockorder = True
    DatabaseOperations.execute_sql_flush = execute_sql_flush


def _created(sender, connection, **kwargs):
    _install_on(connection)


def exempt(fn):
    """For a test that takes rows out of order on purpose outside :func:`recording`."""
    fn._lockorder_exempt = True
    return fn


def check(test):
    """After each test: fail it if any transaction it ran took rows out of order."""
    bad, explained = SUITE.take_violations()
    if bad and not getattr(getattr(test, test._testMethodName, None), "_lockorder_exempt", False):
        raise AssertionError(f"lock order (fence, rules._lock, then {ORDER}; pk order within install, "
                             "appliance and binding) broken by:\n" + "\n".join(map(str, bad))
                             + "\n" + "\n".join(explained))
