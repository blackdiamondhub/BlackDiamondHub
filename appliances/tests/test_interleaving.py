"""The write fence across a change of connector (plan §12.2, §18.4): one lock order everywhere, and no
write from work that started under a connector the appliance no longer has."""
import re
import threading
from contextlib import contextmanager
from datetime import timezone as dt_timezone
from unittest import mock

from bdh_sdk import appliances as ap
from django.db import close_old_connections, connection, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from appliance_history import store
from appliances import apply, bindings, outbox, remove, rules
from appliances.models import Appliance, Binding, CurrentValue, Incident
from broker import leases

from .base import GOOD_VALUES, SPEC, appliance, approved_mapping, connector_install, signal

# The global order (plan §18.4). Python locks first, then rows in this table order.
ORDER = ["broker_appinstall", "appliances_appliance", "appliances_binding", "appliances_mapping",
         "appliances_incident", "appliances_delivery"]
_FROM = re.compile(r'FROM "(\w+)"')
WAIT = 10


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
    "appliances_delivery": {"incident_id": "appliances_incident"},
}
# Rows of these tables belong to one appliance and are only locked while that appliance's row is held,
# so going back from one to another (the next appliance's mapping after this one's incident) is fine.
CHILDREN = {"appliances_mapping", "appliances_incident", "appliances_delivery"}
TOP = [t for t in ORDER if t not in CHILDREN]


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

    def _txid(self, context):
        with context["connection"].connection.cursor() as raw:
            raw.execute("SELECT txid_current()")
            return raw.fetchone()[0]

    def _take(self, txid, table, rows):
        held = self.held.setdefault(txid, set())
        if rows is None:  # a write: the table, unless this transaction holds rows of it already
            if any(t == table for t, _pk in held):
                return
            rows = [(table, "*")]
        new = [r for r in rows if r not in held]
        if not new:
            return
        self.by_txn.setdefault((self.op, txid), []).append(table)
        self.pks.setdefault((self.op, txid, table), []).extend(pk for _t, pk in new if pk != "*")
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
                with context["connection"].connection.cursor() as raw:
                    raw.execute(f'SELECT "{col}" FROM "{table}" WHERE id = %s', [params[-1]])
                    row = raw.fetchone()
                if row is not None and row[0] == params[i]:
                    continue
            out.append(parent)
        return out

    def __call__(self, execute, sql, params, many, context):
        if not connection.atomic_blocks or many:
            return execute(sql, params, many, context)
        write = _WRITE.match(sql)
        if write:
            kind, table = write.group(1), write.group(2)
            parents = self._key_shares(context, kind, table, sql, params)
            if parents or (table in ORDER and kind != "INSERT INTO"):
                txid = self._txid(context)
                for parent in parents:
                    if parent in ORDER:
                        self._take(txid, parent, None)
                if table in ORDER and kind != "INSERT INTO":
                    self._take(txid, table, None)
            return execute(sql, params, many, context)
        out = execute(sql, params, many, context)
        if "FOR UPDATE" in sql:
            m = _FROM.search(sql)
            if m and m.group(1) in ORDER:
                # The database's own transaction id: a decorator's Atomic object is reused across calls.
                table = m.group(1)
                txid = self._txid(context)
                with context["connection"].connection.cursor() as raw:
                    # The rows it locked (already ours, so this can't wait), in the order it locked them.
                    # Its pks, whatever it selects (.exists() selects a constant, values_list() a column).
                    head = re.match(r'^\s*SELECT .*? FROM ', sql, re.S).group(0)
                    raw.execute(f'SELECT "{table}"."id" FROM ' + sql[len(head):],
                                list(params or [])[head.count('%s'):])  # (.exists() selects %s AS "a")
                    rows = [(table, r[0]) for r in raw.fetchall()]
                self._take(txid, table, rows)
        return out

    def violations(self):
        out = []
        for (op, _txid), tables in self.by_txn.items():
            max_rank = -1
            for t in tables:
                rank = ORDER.index(t)
                if rank < max_rank and not (t in CHILDREN and ORDER[max_rank] in CHILDREN):
                    out.append([op] + tables)
                    break
                max_rank = max(max_rank, rank)
        for (op, _txid, table), pks in self.pks.items():
            if table in TOP and pks != sorted(pks):
                out.append([op, table, "pk order"] + pks)
        return out + self.inverted


@contextmanager
def recording(test):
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

    with mock.patch.object(rules, "_lock", Lock()), mock.patch.object(leases, "fence", fence), \
            connection.execute_wrapper(rec):
        yield rec


class _Fixture:
    # Connect, reconnect and a mapping save take the history fence strictly (refused if it can't be taken).
    databases = {"default", "history"}

    def setup(self):
        patcher = mock.patch("appliances.worker.nudge")
        patcher.start()
        self.addCleanup(patcher.stop)
        for name, value in (("site_tz", dt_timezone.utc), ("night_window", (0, 0))):
            patcher = mock.patch.object(outbox, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        store.reset()
        store._state.started = True
        self.addCleanup(store.reset)
        self.install = connector_install()
        self.heater = appliance(self.install)
        approved_mapping(self.heater)

    def decoded(self):
        return ap.Decoded(values=GOOD_VALUES, observed_at=timezone.now().timestamp())

    def buffered(self):
        return len(store._state.obs) + len(store._state.events)


class LockOrderTests(_Fixture, TransactionTestCase):
    def setUp(self):
        self.setup()

    def test_every_path_takes_locks_in_the_one_order(self):
        boiler = appliance(self.install, key="boiler", name="Boiler")
        approved_mapping(boiler)
        attic = appliance(self.install, key="attic", name="Attic")
        approved_mapping(attic)
        with recording(self) as rec:
            rec.op = "create_appliance"
            bindings.create_appliance("cellar", self.install, "water_heater/1", "Cellar")
            rec.op = "reconcile"
            bindings.reconcile()
            rec.op = "apply"
            apply.apply(self.heater, self.decoded(), "esphome")
            rec.op = "write_status"
            apply.write_status(bindings.ticket(self.heater), {"last_error": ""}, True)
            inc = Incident.objects.create(appliance=self.heater, family=ap.VENDOR_ALARM, severity=ap.CRITICAL,
                                          headline="Fault.", opened_at=timezone.now())
            rec.op = "on_open"
            outbox.on_open(inc, timezone.now())
            rec.op = "run_due"
            outbox.run_due(timezone.now(), mock.Mock(return_value=(True, "HTTP 200")))
            rec.op = "end"
            bindings.end(self.heater, Binding.UNINSTALL)
            spec = ap.MappingSpec.from_dict(SPEC).to_dict()
            heater = Appliance.objects.get(pk=self.heater.pk)
            rec.op = "bind"
            bindings.bind("heater", "econet", by=None, token=bindings.preview_token(heater, self.install, spec),
                          spec=spec)
            rec.op = "unbind_all"
            bindings.unbind_all(self.install, Binding.UNINSTALL)
            rec.op = "reconnect_after_install"
            bindings.reconnect_after_install(self.install)
            rec.op = "remove.mark"
            remove.mark(Appliance.objects.get(pk=self.heater.pk))
            rec.op = "uninstall"
            from broker import services

            services.uninstall("econet", appliances=services.KEEP)
        self.assertTrue(rec.by_txn, "nothing was recorded")
        bad = rec.violations()
        self.assertEqual(bad, [], f"global order: fence, rules._lock, then {ORDER}:\n" + "\n".join(map(str, bad)))

    def test_a_remove_uninstall_of_several_appliances_with_live_incidents_and_queued_pushes(self):
        """Uninstall with "Remove them": every target's binding is locked (pk order) before any
        mapping, incident or delivery work for the first one."""
        from broker import services
        from broker.models import AppInstall

        targets = [self.heater]
        for key in ("boiler", "attic", "cellar"):
            a = appliance(self.install, key=key, name=key.title())
            approved_mapping(a)
            targets.append(a)
        AppInstall.objects.filter(pk=self.install.pk).update(runtime=AppInstall.CONTAINER)
        for a in targets:
            for family in (ap.VENDOR_ALARM, ap.STALE):
                inc = Incident.objects.create(appliance=a, family=family, severity=ap.CRITICAL,
                                              headline="Fault.", opened_at=timezone.now())
                outbox.on_open(inc, timezone.now())
        from appliances.models import Delivery

        self.assertGreaterEqual(Delivery.objects.filter(status="pending").count(), len(targets))
        token = bindings.uninstall_token(AppInstall.objects.get(pk=self.install.pk))
        from broker import supervisor

        with mock.patch.object(supervisor, "delete_app", return_value={"deleted": True}), \
                mock.patch.object(supervisor, "enabled", return_value=True), \
                mock.patch.object(remove.store, "ping"):
            with recording(self) as rec:
                rec.op = "uninstall REMOVE"
                result = services.uninstall("econet", appliances=services.REMOVE, expect=token)
        self.assertEqual(sorted(result["appliances"]["removed"] + result["appliances"]["still_removing"]),
                         sorted(a.key for a in targets))
        self.assertTrue(rec.by_txn, "nothing was recorded")
        bad = rec.violations()
        self.assertEqual(bad, [], f"global order: fence, rules._lock, then {ORDER}:\n" + "\n".join(map(str, bad)))

    def test_the_recorder_sees_a_write_and_a_foreign_key_inversion(self):
        boiler = appliance(self.install, key="boiler", name="Boiler")
        T = timezone.now()
        with recording(self) as rec:
            with transaction.atomic():
                rec.op = "fk"
                list(Appliance.objects.select_for_update().filter(pk=self.heater.pk))
                # A binding insert takes KEY SHARE on the install row, after an appliance: inverted.
                Binding.objects.create(appliance=boiler, install=self.install, app_id="econet",
                                       contract="water_heater/1", since=T, until=T, approval="admin")
            with transaction.atomic():
                rec.op = "pk"
                list(Appliance.objects.select_for_update().filter(pk=boiler.pk))
                list(Appliance.objects.select_for_update().filter(pk=self.heater.pk))
            with transaction.atomic():
                rec.op = "update"
                list(Binding.objects.select_for_update().filter(appliance=self.heater))
                Appliance.objects.filter(pk=boiler.pk).update(name="Boiler 2")
        found = {v[0] for v in rec.violations()}
        self.assertEqual(found, {"fk", "pk", "update"}, rec.violations())

    def test_the_recorder_sees_an_inversion(self):
        with recording(self) as rec:
            with transaction.atomic():
                list(Binding.objects.select_for_update().all())
                list(Appliance.objects.select_for_update().all())
            with rules._lock:
                with leases.fence():
                    pass
        self.assertEqual(len(rec.violations()), 2)


class FenceTests(_Fixture, TransactionTestCase):
    """Writes are fenced by the ticket captured when the work started (one snapshot) and checked again
    under the appliance's row lock at commit; history is buffered only after that commit, tagged with the
    appliance pk, and the store writes it only while that appliance still owns its key."""

    databases = {"default", "history"}

    def setUp(self):
        self.setup()

    def obs(self):
        from appliance_history.models import Obs

        return Obs.objects.filter(series__appliance_key="heater").count()

    def decoded_all(self):
        """A reading with values, an event and a signal: every kind of report write."""
        return ap.Decoded(
            values=GOOD_VALUES, observed_at=timezone.now().timestamp(),
            events=(ap.Event("alarm", timezone.now().timestamp(), {"code": "A1"}),),
            signals=(ap.Signal.from_dict(signal("A1", ap.VENDOR_ALARM, ap.CHECK)),))

    def rebind(self):
        """End the connector and connect the same one again: a new binding, the same mapping version."""
        bindings.end(Appliance.objects.get(pk=self.heater.pk), Binding.UNINSTALL)
        heater = Appliance.objects.get(pk=self.heater.pk)
        spec = ap.MappingSpec.from_dict(SPEC).to_dict()
        bindings.bind("heater", "econet", by=None, token=bindings.preview_token(heater, self.install, spec),
                      spec=spec)

    def test_a_rollback_buffers_no_history(self):
        with self.assertRaises(RuntimeError), transaction.atomic():
            apply.apply(self.heater, self.decoded(), "esphome", evaluate=False)
            raise RuntimeError
        self.assertEqual(self.buffered(), 0)

    def test_a_reading_accepted_before_a_keep_is_kept(self):
        apply.apply(self.heater, self.decoded(), "esphome", evaluate=False)
        bindings.end(Appliance.objects.get(pk=self.heater.pk), Binding.UNINSTALL)
        store.flush(force=True)
        self.assertGreater(self.obs(), 0)

    def test_a_reading_accepted_before_a_rebind_is_kept(self):
        apply.apply(self.heater, self.decoded(), "esphome", evaluate=False)
        self.rebind()
        store.flush(force=True)
        self.assertGreater(self.obs(), 0)

    def test_a_reading_buffered_before_a_removal_is_never_written(self):
        apply.apply(self.heater, self.decoded(), "esphome", evaluate=False)
        remove.mark(Appliance.objects.get(pk=self.heater.pk))
        store.flush(force=True)
        self.assertEqual(self.obs(), 0)

    def test_a_late_row_for_a_removed_appliance_is_not_written_under_a_reused_key(self):
        """Another process buffered a row for the old appliance; the key now belongs to a new one."""
        apply.apply(self.heater, self.decoded(), "esphome", evaluate=False)
        late = list(store._state.obs)
        self.assertTrue(late)
        remove.remove(Appliance.objects.get(pk=self.heater.pk))
        new = appliance(self.install)  # the key, reused at once
        self.assertNotEqual(new.pk, self.heater.pk)
        store._state.obs.extend(late)
        store.ingest("heater", {"upper_tank_temp": 40.0}, timezone.now().timestamp(), "esphome", appliance_pk=new.pk)
        store.flush(force=True)
        from appliance_history.models import Obs

        self.assertEqual(list(Obs.objects.filter(series__appliance_key="heater").values_list("num", flat=True)),
                         [40.0])

    def test_every_report_write_with_a_ticket_from_before_a_rebind_is_refused(self):
        """A rebind that keeps the mapping version still changes the ticket (binding and install)."""
        apply.apply(self.heater, self.decoded(), "esphome", evaluate=False)
        held = bindings.ticket(self.heater)
        version = held.version
        self.rebind()
        self.assertEqual(bindings.ticket(self.heater).version, version)
        self.assertNotEqual(bindings.ticket(self.heater), held)
        events = list(Appliance.objects.get(pk=self.heater.pk).recent_events or [])
        values = {cv.sensor: cv.observed_at for cv in CurrentValue.objects.all()}
        buffered = self.buffered()
        with self.assertRaises(bindings.Stale):
            apply.apply(self.heater, self.decoded_all(), "esphome", ticket=held, evaluate=False)
        with self.assertRaises(bindings.Stale):
            apply.write_status(held, {"last_error": "late"}, False)
        self.assertEqual(list(Appliance.objects.get(pk=self.heater.pk).recent_events or []), events)
        self.assertEqual({cv.sensor: cv.observed_at for cv in CurrentValue.objects.all()}, values)
        from appliances.models import ActiveSignal, Mapping

        self.assertFalse(ActiveSignal.objects.exists())
        self.assertEqual(Mapping.objects.get().last_error, "")
        self.assertEqual(self.buffered(), buffered)

    def test_work_started_before_a_removal_writes_nothing_after_it(self):
        held = bindings.ticket(self.heater)
        remove.mark(Appliance.objects.get(pk=self.heater.pk))
        with self.assertRaises(bindings.Stale):
            apply.apply(self.heater, self.decoded_all(), "esphome", ticket=held)
        self.assertEqual((CurrentValue.objects.count(), self.buffered()), (0, 0))

    def test_capture_and_ticket_are_one_snapshot(self):
        """The broker's capture gives the same ticket the write checks, or None for another connector."""
        held = bindings.capture(self.install, "heater")
        self.assertEqual(held, bindings.ticket(self.heater))
        self.rebind()
        self.assertIsNotNone(bindings.capture(self.install, "heater"))
        self.assertNotEqual(bindings.capture(self.install, "heater"), held)
        other = connector_install("other")
        self.assertIsNone(bindings.capture(other, "heater"))

    def test_a_heartbeat_after_a_removal_writes_nothing(self):
        apply.apply(self.heater, self.decoded(), "esphome", evaluate=False)
        store.reset()
        store._state.started = True
        real = bindings.still

        def removed_meanwhile(t):
            ok = real(t)
            remove.mark(Appliance.objects.get(pk=self.heater.pk))
            return ok

        with mock.patch.object(bindings, "still", removed_meanwhile):
            store.heartbeats(now=timezone.now().timestamp() + store.HEARTBEAT + 1)
        store.flush(force=True)
        self.assertEqual(self.obs(), 0)
        store.heartbeats(now=timezone.now().timestamp() + 2 * store.HEARTBEAT + 1)
        self.assertEqual(self.buffered(), 0, "being removed: no heartbeat at all")

    def test_no_heartbeat_with_no_connector(self):
        apply.apply(self.heater, self.decoded(), "esphome", evaluate=False)
        store.reset()
        store._state.started = True
        bindings.end(Appliance.objects.get(pk=self.heater.pk), Binding.UNINSTALL)
        store.heartbeats(now=timezone.now().timestamp() + store.HEARTBEAT + 1)
        self.assertEqual(self.buffered(), 0)

    def test_a_status_write_with_an_old_ticket_changes_nothing(self):
        held = bindings.ticket(self.heater)
        bindings.end(self.heater, Binding.UNINSTALL)
        with self.assertRaises(bindings.Stale):
            apply.write_status(held, {"last_error": "boom"}, False)
        self.assertEqual(self.heater.mapping.__class__.objects.get().last_error, "")

    def test_the_worker_error_path_is_fenced(self):
        """A connector error recorded by a worker started under the old binding writes nothing."""
        from appliances import connector, worker
        from appliances.models import Mapping

        runner = worker.Runner(worker.Manager().wanted()[Mapping.objects.get().pk])
        self.rebind()
        with mock.patch.object(connector, "decode", side_effect=connector.ConnectorError("boom")):
            runner._default_decode_apply({"x": 1}, "esphome")
        self.assertEqual(runner.error, "connector: boom")
        self.assertEqual(Mapping.objects.get().last_error, "")

class ThreadTests(_Fixture, TransactionTestCase):
    """Real interleavings on two connections. A deadlock would fail on the 5 s lock timeout."""

    def setUp(self):
        self.setup()

    def run_threads(self, *targets):
        errors, done = [], []

        def wrap(fn):
            def run():
                try:
                    with connection.cursor() as c:
                        c.execute("SET lock_timeout = '5s'")
                    done.append((fn.__name__, fn()))
                except Exception as exc:  # noqa: BLE001
                    errors.append((fn.__name__, exc))
                finally:
                    close_old_connections()
            return run

        threads = [threading.Thread(target=wrap(fn)) for fn in targets]
        for t in threads:
            t.start()
        return threads, errors, done

    def test_an_apply_paused_inside_its_lock_holds_off_the_unbind_then_both_finish(self):
        paused, go = threading.Event(), threading.Event()
        real = apply._lock

        def slow_lock(*a, **k):
            out = real(*a, **k)
            paused.set()
            go.wait(WAIT)
            return out

        def applying():
            with mock.patch.object(apply, "_lock", slow_lock):
                return apply.apply(Appliance.objects.get(pk=self.heater.pk), self.decoded(), "esphome",
                                   evaluate=False)

        def unbinding():
            return bindings.end(Appliance.objects.get(pk=self.heater.pk), Binding.UNINSTALL)

        threads, errors, done = self.run_threads(applying)
        self.assertTrue(paused.wait(WAIT))
        more, errors2, done2 = self.run_threads(unbinding)
        more[0].join(0.5)
        self.assertTrue(more[0].is_alive(), "the unbind waits for the appliance row")
        go.set()
        for t in threads + more:
            t.join(WAIT)
        self.assertEqual(errors + errors2, [])
        self.assertIsNone(bindings.active(self.heater))
        self.assertTrue(CurrentValue.objects.exists(), "the apply committed while it was connected")

    def test_connect_unbind_and_apply_in_any_order_never_deadlock(self):
        spec = ap.MappingSpec.from_dict(SPEC).to_dict()
        for round_ in range(3):
            bindings.end(Appliance.objects.get(pk=self.heater.pk), Binding.UNINSTALL)
            heater = Appliance.objects.get(pk=self.heater.pk)
            token = bindings.preview_token(heater, self.install, spec)
            start = threading.Barrier(3)

            def connecting():
                start.wait(WAIT)
                return bindings.bind("heater", "econet", by=None, token=token, spec=spec)

            def unbinding():
                start.wait(WAIT)
                return bindings.end(Appliance.objects.get(pk=self.heater.pk), Binding.UNINSTALL)

            def applying():
                start.wait(WAIT)
                try:
                    return apply.apply(Appliance.objects.get(pk=self.heater.pk), self.decoded(), "esphome",
                                       evaluate=False)
                except bindings.Stale:
                    return "stale"

            order = [connecting, unbinding, applying][round_:] + [connecting, unbinding, applying][:round_]
            threads, errors, _done = self.run_threads(*order)
            for t in threads:
                t.join(WAIT)
            self.assertFalse(any(t.is_alive() for t in threads))
            self.assertEqual([e for e in errors if not isinstance(e[1], (bindings.BindError, leases.Busy))], [])
            self.assertLessEqual(Binding.objects.filter(until__isnull=True).count(), 1)

    def test_connect_racing_a_reinstall_reconnect_leaves_one_connector(self):
        spec = ap.MappingSpec.from_dict(SPEC).to_dict()
        bindings.unbind_all(self.install, Binding.UNINSTALL)
        heater = Appliance.objects.get(pk=self.heater.pk)
        token = bindings.preview_token(heater, self.install, spec)
        start = threading.Barrier(2)

        def connecting():
            start.wait(WAIT)
            return bindings.bind("heater", "econet", by=None, token=token, spec=spec)

        def reconnecting():
            start.wait(WAIT)
            return bindings.reconnect_after_install(self.install)

        threads, errors, _done = self.run_threads(connecting, reconnecting)
        for t in threads:
            t.join(WAIT)
        self.assertEqual([e for e in errors if not isinstance(e[1], (bindings.BindError, leases.Busy))], [])
        self.assertLessEqual(Binding.objects.filter(until__isnull=True).count(), 1)


class UninstallRaceTests(ThreadTests):
    """Manage's uninstall against an appliance added, moved or connected at the same moment: the
    uninstall either refuses (its list is stale) or runs first and the other step refuses. No appliance
    is ever removed that the page didn't list, and none is left half-connected."""

    def race(self, other, mode):
        from broker import services

        token = bindings.uninstall_token(self.install)
        start = threading.Barrier(2)

        def uninstalling():
            start.wait(WAIT)
            return services.uninstall("econet", expect=token, appliances=mode)

        def racing():
            start.wait(WAIT)
            return other()

        threads, errors, done = self.run_threads(uninstalling, racing)
        for t in threads:
            t.join(WAIT)
        self.assertFalse(any(t.is_alive() for t in threads))
        from broker import services

        allowed = (bindings.BindError, bindings.KeyTaken, leases.Busy, services.UninstallStale,
                   services.ServiceError)
        self.assertEqual([e for e in errors if not isinstance(e[1], allowed)], [])
        self.assertLessEqual(Binding.objects.filter(until__isnull=True).values("appliance").distinct().count(),
                             Appliance.objects.count())
        return dict(done), dict(errors)

    def test_an_appliance_added_during_a_remove_uninstall_is_never_removed(self):
        from broker import services

        for round_ in range(3):
            Appliance.objects.filter(key="boiler").delete()

            def adding():
                return bindings.create_appliance("boiler", self.install, "water_heater/1", "Boiler")

            done, errors = self.race(adding, services.REMOVE)
            if "adding" in done:
                self.assertTrue(Appliance.objects.filter(key="boiler").exists(), "added, then removed unlisted")
            if "uninstalling" in done:
                return  # the econet install is gone; later rounds have nothing to race

    def test_an_appliance_moved_during_a_remove_uninstall_stays_with_its_new_connector(self):
        from broker import services

        other = connector_install("rheem")
        spec = ap.MappingSpec.from_dict(SPEC).to_dict()
        heater = Appliance.objects.get(pk=self.heater.pk)
        token = bindings.preview_token(heater, other, spec)

        def moving():
            return bindings.bind("heater", "rheem", by=None, token=token, spec=spec)

        done, errors = self.race(moving, services.REMOVE)
        if "moving" in done:
            self.assertEqual(bindings.active(Appliance.objects.get(pk=self.heater.pk)).install_id, other.pk)
            self.assertTrue(Appliance.objects.filter(pk=self.heater.pk, remove_requested_at__isnull=True).exists())
        elif "uninstalling" in done:  # removed, or being removed (its history is deleted next)
            self.assertFalse(Appliance.objects.filter(pk=self.heater.pk, remove_requested_at__isnull=True).exists())
        else:
            self.assertEqual(bindings.active(Appliance.objects.get(pk=self.heater.pk)).install_id,
                             self.install.pk, errors)

    def test_an_appliance_connected_during_a_keep_uninstall_is_never_lost(self):
        from broker import services

        loose = appliance(self.install, key="boiler", name="Boiler")
        bindings.end(loose, Binding.UNINSTALL)
        spec = ap.MappingSpec.from_dict(SPEC).to_dict()
        token = bindings.preview_token(Appliance.objects.get(pk=loose.pk), self.install, spec)

        def connecting():
            return bindings.bind("boiler", "econet", by=None, token=token, spec=spec)

        done, _errors = self.race(connecting, services.KEEP)
        self.assertEqual(Appliance.objects.count(), 2, "Keep never removes an appliance")
        if "uninstalling" in done:
            self.assertFalse(Binding.objects.filter(install_id=self.install.pk, until__isnull=True).exists())


class HistoryBoundaryTests(ThreadTests):
    """Background history writes (heartbeats through the flusher, a direct backfill) hold a ticket and
    check it under the shared history fence; a Keep or a rebind takes the exclusive fence around its hub
    transaction. A write that passed its check commits before the change (accepted before the
    boundary); one that hadn't writes nothing."""

    databases = {"default", "history"}

    def obs(self):
        from appliance_history.models import Obs

        return Obs.objects.filter(series__appliance_key="heater").count()

    def keep(self):
        return bindings.end(Appliance.objects.get(pk=self.heater.pk), Binding.UNINSTALL)

    def rebind(self):
        FenceTests.rebind(self)

    def heartbeat_rows(self):
        apply.apply(self.heater, self.decoded(), "esphome", evaluate=False)
        store.flush(force=True)
        written = self.obs()
        store._state.last.clear()
        store.heartbeats(now=timezone.now().timestamp())
        self.assertGreater(self.buffered(), 0)
        return written

    def test_a_flush_paused_after_its_check_finishes_before_a_keep(self):
        self._paused(self.keep)

    def test_a_flush_paused_after_its_check_finishes_before_a_rebind(self):
        self._paused(self.rebind)

    def _paused(self, change):
        written = self.heartbeat_rows()
        held = bindings.ticket(self.heater)
        paused, go = threading.Event(), threading.Event()
        real = store._tickets_hold

        def checked_then_paused(tickets):
            out = real(tickets)
            paused.set()
            go.wait(WAIT)
            return out

        def flushing():
            with mock.patch.object(store, "_tickets_hold", checked_then_paused):
                return store.flush(force=True)

        def changing():
            return change()

        threads, errors, _done = self.run_threads(flushing)
        self.assertTrue(paused.wait(WAIT))
        more, errors2, _ = self.run_threads(changing)
        more[0].join(1.0)
        self.assertTrue(more[0].is_alive(), "the change waits for the write that passed its check")
        go.set()
        for t in threads + more:
            t.join(WAIT)
        self.assertEqual(errors + errors2, [])
        self.assertGreater(self.obs(), written, "accepted before the boundary: kept")
        # A row still buffered with the old ticket (another heartbeat, or a flush that hadn't checked
        # yet) is never written after the change.
        before = self.obs()
        store.ingest("heater", {"upper_tank_temp": 1.0}, timezone.now().timestamp() + 999, "esphome",
                     mapping_version=held.version, appliance_pk=self.heater.pk, ticket=held)
        store.flush(force=True)
        self.assertEqual(self.obs(), before)

    def save_mapping(self):
        """Approve the mapping again as the page would (a new mapping version), through _save_mapping."""
        from appliances import views

        heater = Appliance.objects.get(pk=self.heater.pk)
        spec = ap.MappingSpec.from_dict(SPEC)
        pin = bindings.current_pin(heater)
        stamp = views._mapping_stamp(heater, spec.to_dict(), pin)
        return views._save_mapping(mock.Mock(user=None), heater, stamp, {}, "k", False, "", 6053, "", "",
                                   [], spec, pin)

    def test_a_flush_paused_after_its_check_finishes_before_a_mapping_save(self):
        self._paused(self.save_mapping)

    def test_a_mapping_save_that_cant_take_the_fence_is_refused_and_changes_nothing(self):
        """A writer holds the shared fence on another connection; the save can't take the exclusive one in
        time: refused (``FenceUnavailable``, the page says to try again), nothing saved. Once the writer is
        done the same save goes through."""
        from appliances.models import Mapping

        version = Mapping.objects.get(appliance=self.heater).version
        holding, done = threading.Event(), threading.Event()

        def writer():
            from django.db import connections

            with transaction.atomic(using="history"), connections["history"].cursor() as c:
                c.execute("SELECT pg_advisory_xact_lock_shared(%s, hashtext(%s))", [store.FENCE_CLASS, "heater"])
                holding.set()
                done.wait(WAIT)
            connections["history"].close()

        threads, errors, _ = self.run_threads(writer)
        self.assertTrue(holding.wait(WAIT))
        try:
            with mock.patch.object(store, "FENCE_WAIT", 0.3), self.assertRaises(store.FenceUnavailable):
                self.save_mapping()
            self.assertEqual(Mapping.objects.get(appliance=self.heater).version, version)
        finally:
            done.set()
            for t in threads:
                t.join(WAIT)
        self.assertEqual(errors, [])
        self.save_mapping()
        self.assertEqual(Mapping.objects.get(appliance=self.heater).version, version + 1)

    def test_a_change_that_narrows_goes_ahead_without_the_fence(self):
        """Not strict: an unbind (Keep) isn't blocked by a history outage."""
        with mock.patch.object(store, "_fence", side_effect=RuntimeError("history down")):
            self.keep()
        self.assertIsNone(bindings.active(self.heater))
    def test_a_heartbeat_takes_its_ticket_with_its_liveness_in_one_snapshot(self):
        """The connector changes (same mapping version) between the heartbeat's liveness read and the
        rest of its work: the row carries the old connection's ticket and is never written."""
        from appliances.models import CurrentValue

        apply.apply(self.heater, self.decoded(), "esphome", evaluate=False)
        store.flush(force=True)
        written = self.obs()
        store._state.last.clear()
        before = bindings.ticket(self.heater)
        real_filter = CurrentValue.objects.filter
        changed = []

        def after_the_snapshot(*a, **kw):
            if not changed:
                changed.append(True)
                self.rebind()
            return real_filter(*a, **kw)

        with mock.patch.object(CurrentValue.objects, "filter", side_effect=after_the_snapshot):
            store.heartbeats(now=timezone.now().timestamp())
        self.assertEqual(changed, [True])
        after = bindings.ticket(self.heater)
        self.assertNotEqual(before, after)
        self.assertEqual(after.version, before.version, "the rebind kept the mapping version")
        tickets = {row[7] for row in store._state.obs}
        self.assertEqual(tickets, {before}, "the ticket came from the liveness snapshot, not after it")
        store.flush(force=True)
        self.assertEqual(self.obs(), written, "a heartbeat from the old connection is never written")

    def test_a_backfill_paused_after_its_check_finishes_before_a_keep(self):
        self._backfill(self.keep)

    def test_a_backfill_paused_after_its_check_finishes_before_a_rebind(self):
        self._backfill(self.rebind)

    def _backfill(self, change):
        from appliance_history.models import Event

        held = bindings.ticket(self.heater)
        paused, go = threading.Event(), threading.Event()

        def still():
            ok = bindings.still(held)
            paused.set()
            go.wait(WAIT)
            return ok

        def write(tag):
            return lambda: Event.objects.create(appliance_key="heater", kind=tag, observed_at=timezone.now(),
                                                data={}, source="backfill", provenance="backfill")

        def backfilling():
            return store.fenced("heater", still, write("before"))

        threads, errors, done = self.run_threads(backfilling)
        self.assertTrue(paused.wait(WAIT))
        more, errors2, _ = self.run_threads(change)
        more[0].join(1.0)
        self.assertTrue(more[0].is_alive(), "the change waits for the backfill that passed its check")
        go.set()
        for t in threads + more:
            t.join(WAIT)
        self.assertEqual(errors + errors2, [])
        self.assertEqual(dict(done)["backfilling"], True)
        # Started under the old connector, checked after the change: writes nothing.
        self.assertFalse(store.fenced("heater", lambda: bindings.still(held), write("after")))
        self.assertEqual(sorted(Event.objects.filter(appliance_key="heater", source="backfill")
                                .values_list("kind", flat=True)), ["before"])


from .test_bindings import legacy_appliance  # noqa: E402 - the column's own tests own the helper


class ReconcileRaceTests(ThreadTests):
    """reconcile() takes install, then appliance, then binding locks, like an uninstall: run together
    they never deadlock, and nothing ends up connected to a removed install."""

    def test_reconcile_against_an_uninstall_never_deadlocks(self):
        from broker import services

        for round_ in range(3):
            install = connector_install(f"legacy{round_}")
            for n in range(3):
                # Written by the previous image: a shadow column and no binding rows.
                legacy_appliance(install, f"old{round_}-{n}", f"Old {n}")
            start = threading.Barrier(2)

            def reconciling():
                start.wait(WAIT)
                return bindings.reconcile()

            def uninstalling(app_id=install.app_id):
                start.wait(WAIT)
                return services.uninstall(app_id, appliances=services.KEEP)

            threads, errors, done = self.run_threads(reconciling, uninstalling)
            for t in threads:
                t.join(WAIT * 2)
            self.assertFalse(any(t.is_alive() for t in threads))
            self.assertEqual([e for e in errors if not isinstance(e[1], (leases.Busy,))], [])
            self.assertFalse(Binding.objects.filter(until__isnull=True, install__isnull=True).exists())
            self.assertFalse(Binding.objects.filter(until__isnull=True, app_id=install.app_id).exists()
                             and not type(install).objects.filter(pk=install.pk).exists())

