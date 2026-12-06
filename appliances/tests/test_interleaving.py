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

from .base import GOOD_VALUES, SPEC, appliance, approved_mapping, connector_install

# The global order (plan §18.4). Python locks first, then rows in this table order.
ORDER = ["broker_appinstall", "appliances_appliance", "appliances_binding", "appliances_mapping",
         "appliances_incident", "appliances_delivery"]
_FROM = re.compile(r'FROM "(\w+)"')
WAIT = 10


class LockRecorder:
    """Records the tables each transaction locks (``SELECT … FOR UPDATE``), in order, and whether the
    fence was ever taken while ``rules._lock`` was held."""

    def __init__(self):
        self.by_txn = {}
        self.held = {}
        self.depth = 0
        self.inverted = []
        self.op = ""

    def __call__(self, execute, sql, params, many, context):
        out = execute(sql, params, many, context)
        if "FOR UPDATE" in sql and connection.atomic_blocks:
            m = _FROM.search(sql)
            if m and m.group(1) in ORDER:
                # The database's own transaction id: a decorator's Atomic object is reused across calls.
                table = m.group(1)
                with context["connection"].connection.cursor() as raw:
                    raw.execute("SELECT txid_current()")
                    txid = raw.fetchone()[0]
                    # The rows it locked (already ours, so this can't wait). Taking a row this
                    # transaction already holds again can't deadlock; only new rows count.
                    raw.execute(sql, params)
                    rows = {(table, r[0]) for r in raw.fetchall()}
                held = self.held.setdefault(txid, set())
                if rows - held:
                    self.by_txn.setdefault((self.op, txid), []).append(table)
                held |= rows
        return out

    def violations(self):
        out = []
        for (op, _txid), tables in self.by_txn.items():
            ranks = [ORDER.index(t) for t in tables]
            if ranks != sorted(ranks):
                out.append([op] + tables)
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
        with recording(self) as rec:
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
        self.assertTrue(rec.by_txn, "nothing was recorded")
        self.assertEqual(rec.violations(), [], f"global order: fence, rules._lock, then {ORDER}")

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
    def setUp(self):
        self.setup()

    def test_a_rollback_buffers_no_history(self):
        with self.assertRaises(RuntimeError), transaction.atomic():
            apply.apply(self.heater, self.decoded(), "esphome", evaluate=False)
            raise RuntimeError
        self.assertEqual(self.buffered(), 0)

    def test_history_is_dropped_when_the_connector_ends_between_commit_and_append(self):
        real = store.append_if

        def late(check, write):
            bindings.end(Appliance.objects.get(pk=self.heater.pk), Binding.UNINSTALL)
            return real(check, write)

        with mock.patch.object(store, "append_if", late):
            apply.apply(self.heater, self.decoded(), "esphome", evaluate=False)
        self.assertTrue(CurrentValue.objects.exists(), "committed while connected")
        self.assertEqual(self.buffered(), 0)

    def test_work_started_before_a_removal_writes_nothing_after_it(self):
        held = bindings.ticket(self.heater)
        remove.mark(Appliance.objects.get(pk=self.heater.pk))
        with self.assertRaises(bindings.Stale):
            apply.apply(self.heater, self.decoded(), "esphome", ticket=held)
        from appliances import history

        history.ingest(self.heater, GOOD_VALUES, 1.0, "esphome", ticket=held)
        self.assertEqual((CurrentValue.objects.count(), self.buffered()), (0, 0))

    def test_a_heartbeat_across_a_lost_connector_writes_nothing(self):
        apply.apply(self.heater, self.decoded(), "esphome", evaluate=False)
        store.reset()
        store._state.started = True
        real = store.append_if

        def late(check, write):
            bindings.end(Appliance.objects.get(pk=self.heater.pk), Binding.UNINSTALL)
            return real(check, write)

        with mock.patch.object(store, "append_if", late):
            store.heartbeats(now=timezone.now().timestamp() + store.HEARTBEAT + 1)
        self.assertEqual(self.buffered(), 0)
        store.heartbeats(now=timezone.now().timestamp() + store.HEARTBEAT + 1)
        self.assertEqual(self.buffered(), 0, "no connector: no heartbeat at all")

    def test_a_status_write_with_an_old_ticket_changes_nothing(self):
        held = bindings.ticket(self.heater)
        bindings.end(self.heater, Binding.UNINSTALL)
        with self.assertRaises(bindings.Stale):
            apply.write_status(held, {"last_error": "boom"}, False)
        self.assertEqual(self.heater.mapping.__class__.objects.get().last_error, "")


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

        def slow_lock(pk, ticket):
            out = real(pk, ticket)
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
