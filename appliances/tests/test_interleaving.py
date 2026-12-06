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