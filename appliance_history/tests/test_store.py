import time
from datetime import timedelta
from unittest import mock

from bdh_sdk import appliances as ap
from django.db import OperationalError
from django.test import Client, SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from appliance_history import store
from appliance_history.models import Agg1m, Agg15m, Event, Obs, Series
from appliance_history.router import HistoryRouter
from appliances import apply, rules
from appliances.models import RESOLVED, CurrentValue, Delivery, Incident, Mapping
from appliances.tests.base import GOOD_VALUES, appliance, approved_mapping, connector_install

T0 = 1_764_000_000 - 1_764_000_000 % 900  # a 15-minute boundary


def started():
    store.reset()
    store._state.started = True


class AggregateTests(SimpleTestCase):
    def test_mean_is_time_weighted(self):
        (b, mean, lo, hi, last, cov, gap), = store._aggregates([(0, 10.0), (15, 20.0)], 0, 60, 60)
        self.assertEqual((mean, lo, hi, last, cov, gap), (17.5, 10.0, 20.0, 20.0, 60, False))

    def test_a_value_holds_for_at_most_max_hold_then_the_bucket_has_a_gap(self):
        rows = store._aggregates([(0, 5.0)], 0, 1800, 60)
        self.assertEqual(len(rows), store.MAX_HOLD // 60)
        self.assertFalse(any(r[6] for r in rows))
        partial = store._aggregates([(30, 5.0)], 0, 60, 60)[0]
        self.assertEqual((partial[5], partial[6]), (30, True))

    def test_unknown_ends_the_hold_and_points_before_the_window_carry_in(self):
        (row,) = store._aggregates([(-100, 4.0), (30, None)], 0, 60, 60)
        self.assertEqual((row[1], row[5], row[6]), (4.0, 30, True))

    def test_bools_aggregate_as_a_duty_cycle(self):
        self.assertEqual(store.number(True), 1.0)
        self.assertIsNone(store.number(float("nan")))
        (row,) = store._aggregates([(0, 1.0), (45, 0.0)], 0, 60, 60)
        self.assertEqual(row[1], 0.75)


class IngestTests(SimpleTestCase):
    def setUp(self):
        started()

    def tearDown(self):
        store.reset()

    def rows(self):
        return [(r[0][1], r[1], r[2]) for r in store._state.obs]

    def test_unchanged_values_wait_for_the_heartbeat(self):
        store.ingest("heater", {"temp": 50.0}, T0, "esphome")
        store.ingest("heater", {"temp": 50.0}, T0 + 30, "esphome")
        store.ingest("heater", {"temp": 51.0}, T0 + 60, "esphome")
        store.ingest("heater", {"temp": 51.0}, T0 + 60 + store.HEARTBEAT, "esphome")
        self.assertEqual(self.rows(), [("temp", T0, 50.0), ("temp", T0 + 60, 51.0),
                                       ("temp", T0 + 60 + store.HEARTBEAT, 51.0)])

    def test_unknown_is_recorded_under_the_last_kind(self):
        store.ingest("heater", {"temp": None}, T0, "esphome")  # nothing known yet: skipped
        store.ingest("heater", {"temp": 50.0, "alarms": ("A1",)}, T0 + 1, "esphome")
        store.ingest("heater", {"temp": None}, T0 + 2, "esphome")
        kinds = [(r[0][1], r[0][2], r[2]) for r in store._state.obs]
        self.assertEqual(kinds, [("temp", "num", 50.0), ("alarms", "list", ["A1"]), ("temp", "num", None)])

    def test_disabled_store_buffers_nothing(self):
        store.reset()
        store.ingest("heater", {"temp": 50.0}, T0, "esphome")
        store.ingest_event("heater", "alarm", T0, {}, "esphome")
        self.assertEqual(store.status()["buffered"], 0)

    def test_the_buffer_is_capped(self):
        with mock.patch.object(store, "MAX_BUFFER", 3):
            for i in range(5):
                store.ingest("heater", {"temp": float(i)}, T0 + i, "esphome")
        self.assertEqual([r[2] for r in store._state.obs], [2.0, 3.0, 4.0])
        self.assertEqual(store.status()["dropped"], 2)


class RouterTests(SimpleTestCase):
    def test_history_tables_live_only_in_the_history_database(self):
        r = HistoryRouter()
        self.assertTrue(r.allow_migrate("history", "appliance_history"))
        self.assertFalse(r.allow_migrate("default", "appliance_history"))
        self.assertFalse(r.allow_migrate("history", "appliances"))
        self.assertIsNone(r.allow_migrate("default", "appliances"))
        self.assertEqual(r.db_for_write(Obs), "history")
        self.assertIsNone(r.db_for_write(Incident))


class StoreTests(TestCase):
    databases = {"default", "history"}

    def setUp(self):
        started()

    def tearDown(self):
        store.reset()

    def test_flush_writes_rows_and_ignores_duplicates(self):
        store.ingest("heater", {"temp": 50.0, "on": True}, T0, "esphome", units={"temp": "°C"}, mapping_version=2)
        store.ingest_event("heater", "alarm", T0, {"code": "A1"}, "esphome")
        self.assertEqual(store.flush(force=True), 3)
        store._state.last.clear()
        store.ingest("heater", {"temp": 50.0}, T0, "esphome", units={"temp": "°C"}, mapping_version=2)
        store.ingest_event("heater", "alarm", T0, {"code": "A1"}, "esphome")
        store.flush(force=True)
        self.assertEqual(Obs.objects.count(), 2)
        self.assertEqual(Event.objects.count(), 1)
        temp = Series.objects.get(sensor="temp")
        self.assertEqual((temp.kind, temp.unit, temp.mapping_version), ("num", "°C", 2))

    def test_rollup_builds_1m_and_15m_and_reopens_buckets_for_late_rows(self):
        now = T0 + 1800
        store.ingest("heater", {"temp": 40.0}, T0, "esphome")
        store.ingest("heater", {"temp": 50.0}, T0 + 600, "esphome")
        store.flush(force=True)
        store.rollup(now)
        first = Agg15m.objects.get(bucket=store._dt(T0))
        self.assertAlmostEqual(first.mean, (40 * 600 + 50 * 300) / 900)
        self.assertEqual(Agg1m.objects.get(bucket=store._dt(T0 + 60)).mean, 40.0)
        store.ingest("heater", {"temp": 60.0}, T0 + 30, "ha")  # arrives late
        store.flush(force=True)
        store.rollup(now + 60)
        self.assertEqual(Agg1m.objects.get(bucket=store._dt(T0)).mean, 50.0)
        self.assertEqual(Agg1m.objects.get(bucket=store._dt(T0 + 60)).mean, 60.0)

    def test_text_series_are_not_aggregated(self):
        store.ingest("heater", {"mode": "eco"}, T0, "esphome")
        store.flush(force=True)
        store.rollup(T0 + 1800)
        self.assertFalse(Agg1m.objects.exists())
        self.assertEqual(store.series_values("heater", "mode", store._dt(T0), store._dt(T0 + 60)),
                         [(store._dt(T0), "eco")])

    def test_retention_drops_old_raw_rows_and_keeps_15m(self):
        old = time.time() - store.RETENTION.total_seconds() - 3600
        old -= old % 900
        store.ingest("heater", {"temp": 40.0}, old, "esphome")
        store.ingest("heater", {"temp": 41.0}, time.time(), "esphome")
        store.flush(force=True)
        store.rollup(old + 1800)
        self.assertTrue(Agg1m.objects.exists())
        expected = 1 + Agg1m.objects.filter(bucket__lt=store._dt(old + 1800)).count()
        self.assertEqual(store.retention(), expected)
        self.assertEqual(Obs.objects.count(), 1)
        self.assertFalse(Agg1m.objects.exists())
        self.assertTrue(Agg15m.objects.exists())

    def test_raw_queries_are_capped(self):
        with self.assertRaises(ValueError):
            store.series_values("heater", "temp", store._dt(T0), store._dt(T0) + timedelta(days=32))

    def test_forget_deletes_one_appliances_stored_and_buffered_history(self):
        for key in ("heater", "boiler"):
            store.ingest(key, {"temp": 40.0}, T0, "esphome")
            store.ingest_event(key, "alarm", T0, {}, "esphome")
        store.flush(force=True)
        store.rollup(T0 + 1800)
        store.ingest("heater", {"temp": 45.0}, T0 + 600, "esphome")  # still buffered
        store.forget("heater")
        store.flush(force=True)
        self.assertEqual(set(Series.objects.values_list("appliance_key", flat=True)), {"boiler"})
        self.assertEqual(set(Event.objects.values_list("appliance_key", flat=True)), {"boiler"})
        self.assertFalse(Agg1m.objects.exclude(series__appliance_key="boiler").exists())
        store.ingest("heater", {"temp": 40.0}, T0 + 1200, "esphome")  # a new appliance with the old key
        store.flush(force=True)
        self.assertEqual(Obs.objects.filter(series__appliance_key="heater").count(), 1)


class OutageTests(TestCase):
    databases = {"default", "history"}

    def setUp(self):
        started()
        self.heater = appliance(connector_install())
        approved_mapping(self.heater)

    def tearDown(self):
        store.reset()

    def test_an_unreachable_database_keeps_rows_and_raises_one_hub_check_after_the_grace(self):
        store.ingest("heater", {"temp": 50.0}, T0, "esphome")
        with mock.patch.object(Obs.objects, "bulk_create", side_effect=OperationalError("down")):
            self.assertEqual(store.flush(force=True), 0)
        self.assertEqual(store.status()["buffered"], 1)
        self.assertIsNone(rules.settle_history())  # within the grace
        store._state.down_since -= store.DOWN_GRACE
        CurrentValue.objects.create(appliance=self.heater, sensor="upper_tank_temp", value=50.0,
                                    observed_at=timezone.now(), source="esphome")
        rules.tick()
        rules.tick()
        inc = Incident.objects.get(family=rules.HISTORY)
        self.assertIsNone(inc.appliance_id)
        self.assertEqual(inc.severity, ap.CHECK)
        self.assertEqual(Delivery.objects.filter(incident=inc).count(), 1)
        self.heater.refresh_from_db()
        self.assertEqual(self.heater.verdict, ap.GOOD)  # live health never depends on history
        self.assertContains(self.staff().get(reverse("appliances")), "Not recording appliance history")

        store._state.last_attempt = 0.0
        self.assertEqual(store.flush(force=True), 1)
        self.assertIsNone(store.down_since())
        self.assertEqual(Obs.objects.count(), 1)
        now = timezone.now()
        rules.settle_history(now)
        rules.settle_history(now + rules.CLEAR_AFTER)
        inc.refresh_from_db()
        self.assertEqual(inc.state, RESOLVED)

    def staff(self):
        from django.contrib.auth.models import User

        client = Client()
        client.force_login(User.objects.create_user("staff", is_staff=True))
        return client

    def test_apply_feeds_history_with_the_mapping_version_and_units(self):
        # History is written only once the hub's own transaction has committed.
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            apply.apply(self.heater, ap.Decoded(values=GOOD_VALUES, observed_at=T0,
                                                events=(ap.Event("alarm", T0, {"code": "A1"}),)), "esphome",
                        evaluate=False)
        self.assertTrue(callbacks)
        store.flush(force=True)
        temp = Series.objects.get(sensor="upper_tank_temp")
        self.assertEqual((temp.mapping_version, temp.unit), (1, ap.get_type("water_heater/1")
                                                             .sensors["upper_tank_temp"].unit))
        self.assertEqual(Obs.objects.filter(source="esphome").count(), len(GOOD_VALUES))
        self.assertEqual(Event.objects.get().data, {"code": "A1"})

    def test_a_broken_store_never_breaks_apply(self):
        with mock.patch.object(store, "ingest", side_effect=RuntimeError("boom")):
            apply.apply(self.heater, ap.Decoded(values=GOOD_VALUES, observed_at=T0), "esphome", evaluate=False)
        self.assertTrue(CurrentValue.objects.filter(appliance=self.heater).exists())

    def test_heartbeats_rerecord_unchanged_values_of_live_sources(self):
        CurrentValue.objects.create(appliance=self.heater, sensor="upper_tank_temp", value=50.0,
                                    observed_at=timezone.now(), source="esphome")
        now = time.time()
        store.heartbeats(now)
        store.heartbeats(now + 10)
        Mapping.objects.filter(appliance=self.heater).update(alive_at=now + store.HEARTBEAT)
        store.heartbeats(now + store.HEARTBEAT)
        self.assertEqual([r[1] for r in store._state.obs], [now, now + store.HEARTBEAT])
        Mapping.objects.filter(appliance=self.heater).update(alive_at=now)
        store.heartbeats(now + 2 * store.HEARTBEAT)  # its source went quiet: no heartbeat
        self.assertEqual(len(store._state.obs), 2)
