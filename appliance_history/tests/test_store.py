import contextlib
import threading
import time
from datetime import timedelta
from unittest import mock

from bdh_sdk import appliances as ap
from django.db import OperationalError
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase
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

    def test_every_paired_companion_is_recorded_with_each_change_of_its_trigger(self):
        """A trigger's change carries its companions' values: in the same report, or the next one within
        PAIR_WITHIN, recorded even when unchanged since the last row (a second feed of the same size)."""
        self.assertTrue(store.PAIRED)
        for trigger, companions in store.PAIRED.items():
            for c in companions:
                with self.subTest(trigger=trigger, companion=c):
                    started()
                    store.ingest("k", {trigger: 1.0, c: 2}, T0, "x")
                    store.ingest("k", {trigger: 2.0, c: 2}, T0 + 100, "x")  # same report, same size
                    store.ingest("k", {trigger: 3.0}, T0 + 200, "x")
                    store.ingest("k", {c: 2}, T0 + 200 + store.PAIR_WITHIN, "x")  # the next report, in time
                    store.ingest("k", {trigger: 4.0}, T0 + 400, "x")
                    store.ingest("k", {c: 2}, T0 + 400 + store.PAIR_WITHIN + 1, "x")  # too late: not its
                    store.ingest("k", {c: 2}, T0 + 500, "x")  # no change of the trigger: waits for the heartbeat
                    got = [(t - T0, v) for s_, t, v in self.rows() if s_ == c]
                    self.assertEqual(got, [(0, 2), (100, 2), (200 + store.PAIR_WITHIN, 2)])

    def test_out_of_order_companions_never_take_or_clear_another_changes_pairing(self):
        """r3 M1, over random delivery orders: feeds of the same size, each with its portions somewhere in its
        own window, plus stray older and late portions reports. Whatever the order they arrive in (a portions
        report may even arrive before its feed's), every feed's in-window portions row is recorded, once."""
        import random

        rnd = random.Random(5)
        for trigger, companions in store.PAIRED.items():
            c = companions[0]
            for _ in range(150):
                started()
                reports, wanted = [], []
                t = T0
                for n in range(rnd.randint(1, 6)):
                    t += rnd.choice([30, 61, 200, 400])
                    lag = rnd.choice([0, 0, 10, 59, 60])
                    if lag == 0:
                        reports.append((t, {trigger: float(n + 1), c: 2}))
                    else:
                        reports.append((t, {trigger: float(n + 1)}))
                        reports.append((t + lag, {c: 2}))
                    wanted.append(t + lag)
                for _s in range(rnd.randint(0, 3)):  # strays: older than everything, or after every window
                    reports.append((rnd.choice([T0 - 500, t + store.PAIR_WITHIN + 1000]), {c: 2}))
                order = reports[:]
                rnd.shuffle(order)
                for at, values in order:
                    store.ingest("k", values, at, "x")
                rows = [at for s_, at, _v in self.rows() if s_ == c]
                got = set(rows)
                with self.subTest(trigger=trigger, order=[(at - T0, sorted(v)) for at, v in order]):
                    self.assertLessEqual(set(wanted), got)
                    for at in set(wanted):  # each feed's row once: never twice, never shared
                        self.assertEqual(rows.count(at), wanted.count(at))

    def test_past_both_caps_a_feed_gets_its_own_size_or_unknown_never_another_reports(self):
        """r4 L2: 20 feeds (more than PAIR_PENDING windows) in runs of the same size, a portions poll every
        10 s carrying the latest feed's size (far more skipped polls than PAIR_PENDING held), and every feed
        report delivered late, in shuffled order. Each feed is answered with its own size or unknown, never
        another's; the newest feed, whose polls are still held, is exact."""
        import random

        from appliances.control import history

        for trigger, companions in store.PAIRED.items():
            c = companions[0]
            for seed in range(20):
                rnd = random.Random(seed)
                started()
                sizes = {T0 + 100 * i: (2 if (i // 3) % 2 == 0 else 5) for i in range(20)}
                current = None
                for t in range(T0, T0 + 2000, 10):
                    current = sizes.get(t, current)
                    store.ingest("k", {c: current}, t, "x")
                feeds = list(sizes)
                rnd.shuffle(feeds)
                for t in feeds:
                    store.ingest("k", {trigger: float(t)}, t, "x")
                fed = sorted((r[1], r[2]) for r in store._state.obs if r[0][1] == trigger)
                portions = sorted((r[1], r[2]) for r in store._state.obs if r[0][1] == c)
                got = history.feeds(fed, portions, T0, T0 + 3000)
                with self.subTest(seed=seed):
                    self.assertEqual([at for at, _v in got], sorted(sizes))
                    for at, v in got:
                        self.assertIn(v, (sizes[at], None), at)
                    self.assertEqual(got[-1][1], sizes[max(sizes)])
                    self.assertLessEqual(max(len(v) for v in store._state.held.values()), store.PAIR_PENDING)
                    self.assertLessEqual(max(len(v) for v in store._state.paired.values()), store.PAIR_PENDING)

    def test_held_rows_go_furthest_from_an_open_window_first(self):
        for trigger, companions in store.PAIRED.items():
            c = companions[0]
            started()
            store.ingest("k", {trigger: 1.0, c: 2}, T0, "x")  # a window T0..T0+60 is open
            for n in range(store.PAIR_PENDING + 1):  # skipped as unchanged, after the window, oldest first
                store.ingest("k", {c: 2}, T0 + 61 + n, "x")
            held = [r[1] for r in store._state.held[("k", c)]]
            self.assertEqual(len(held), store.PAIR_PENDING)
            self.assertNotIn(T0 + 61 + store.PAIR_PENDING, held)  # the furthest went, not the oldest
            self.assertIn(T0 + 61, held)

    def test_forget_clears_what_waits_for_a_pairing(self):
        """r4 L2: after forget, nothing of the forgotten appliance waits: no window, no held row."""
        for trigger, companions in store.PAIRED.items():
            c = companions[0]
            started()
            store.ingest("k", {trigger: 1.0, c: 2}, T0, "x", appliance_pk=1)
            store.ingest("k", {c: 2}, T0 + 100, "x", appliance_pk=1)  # held: unchanged, outside the window
            store.ingest("other", {trigger: 1.0, c: 2}, T0, "x", appliance_pk=2)
            store.ingest("other", {c: 2}, T0 + 100, "x", appliance_pk=2)
            with mock.patch.object(store, "configured", lambda: False):  # the buffers only, no database
                self.assertTrue(store.forget("k", appliance_pk=1))
            self.assertEqual([k for k in store._state.paired if k[0] == "k"], [])
            self.assertEqual([k for k in store._state.held if k[0] == "k"], [])
            self.assertIn(("other", c), store._state.paired)
            self.assertIn(("other", c), store._state.held)
            store.ingest("k", {trigger: 2.0}, T0 + 90, "x", appliance_pk=3)  # a late change, a new appliance
            self.assertNotIn(T0 + 100, [r[1] for r in store._state.obs if r[0][0] == "k"])

    def test_a_trigger_heartbeat_isnt_a_change(self):
        for trigger, companions in store.PAIRED.items():
            started()
            store.ingest("k", {trigger: 1.0, companions[0]: 2}, T0, "x")
            store.ingest("k", {trigger: 1.0, companions[0]: 2}, T0 + store.HEARTBEAT - 1, "x")
            self.assertEqual(len(self.rows()), 2)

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


class Clock:
    """A fake ``store._now``."""

    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class BufferCapTests(SimpleTestCase):
    """Degraded (history database unreachable): at most MAX_BUFFER rows and MAX_BUFFER_AGE seconds,
    whichever is smaller; the oldest dropped first, counted, logged at most once a minute."""

    def setUp(self):
        started()
        self.clock = Clock()
        patcher = mock.patch.object(store, "_now", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        store.reset()

    def test_the_cap_is_5000_rows_or_15_minutes(self):
        self.assertEqual((store.MAX_BUFFER, store.MAX_BUFFER_AGE), (5000, 900.0))

    def test_the_row_cap_drops_the_oldest_and_counts_them(self):
        with self.assertLogs("appliance_history.store", "WARNING"):
            for i in range(store.MAX_BUFFER + 10):
                store.ingest("heater", {"temp": float(i)}, T0 + i, "esphome")
        values = [r[2] for r in store._state.obs]
        self.assertEqual(len(values), store.MAX_BUFFER)
        self.assertEqual(values[0], 10.0)  # the ten oldest went
        self.assertEqual(values, sorted(values))  # order kept
        self.assertEqual(store.status()["dropped"], 10)

    def test_the_age_cap_drops_rows_buffered_15_minutes_ago_across_both_queues(self):
        store.ingest_event("heater", "alarm", T0, {"n": 0}, "esphome")
        store.ingest("heater", {"temp": 1.0}, T0, "esphome")
        self.clock.t += 600
        store.ingest("heater", {"temp": 2.0}, T0 + 600, "esphome")
        store.ingest_event("heater", "alarm", T0 + 600, {"n": 1}, "esphome")
        self.clock.t += 301  # the first two are 901 s old, the others 301 s
        with self.assertLogs("appliance_history.store", "WARNING"):
            store._state.down_since = time.time()
            store._state.last_attempt = self.clock.t  # degraded: no retry due, the cap still holds
            self.assertEqual(store.flush(), 0)
        self.assertEqual([r[2] for r in store._state.obs], [2.0])
        self.assertEqual([r[3] for r in store._state.events], [{"n": 1}])
        self.assertEqual(store.status()["dropped"], 2)

    def test_whichever_is_smaller(self):
        # Few rows but old: the age cap. Many rows but new: the row cap.
        with mock.patch.object(store, "MAX_BUFFER", 3), self.assertLogs("appliance_history.store", "WARNING"):
            store.ingest("heater", {"temp": 1.0}, T0, "esphome")
            self.clock.t += store.MAX_BUFFER_AGE + 1
            store.ingest("heater", {"temp": 2.0}, T0 + 1, "esphome")
            self.assertEqual([r[2] for r in store._state.obs], [2.0])
            for i in range(3, 7):
                store.ingest("heater", {"temp": float(i)}, T0 + i, "esphome")
            self.assertEqual([r[2] for r in store._state.obs], [4.0, 5.0, 6.0])
        self.assertEqual(store.status()["dropped"], 3)

    def test_drops_are_logged_at_most_once_a_minute(self):
        with mock.patch.object(store, "MAX_BUFFER", 1):
            with self.assertLogs("appliance_history.store", "WARNING") as logs:
                for i in range(3):
                    store.ingest("heater", {"temp": float(i)}, T0 + i, "esphome")
                    self.clock.t += 20
                self.clock.t += store.DROP_LOG_EVERY
                store.ingest("heater", {"temp": 9.0}, T0 + 9, "esphome")
        self.assertEqual(len(logs.records), 2, logs.output)
        self.assertIn("dropped the 1 oldest", logs.output[0])
        self.assertIn("dropped the 2 oldest (3 since start)", logs.output[1])
        self.assertEqual(store.status()["dropped"], 3)

    def test_rows_put_back_after_a_failed_write_still_count_against_the_cap(self):
        class Down(Exception):
            pass

        with mock.patch.object(store, "MAX_BUFFER", 3), mock.patch.object(store, "configured", return_value=True), \
                mock.patch.object(store, "transaction", mock.Mock(**{"atomic.side_effect": Down("down")})), \
                mock.patch.object(store, "_drop_connection"):
            for i in range(3):
                store.ingest("heater", {"temp": float(i)}, T0 + i, "esphome")
            self.assertEqual(store.flush(force=True), 0)  # down: all three are put back
            self.assertEqual([r[2] for r in store._state.obs], [0.0, 1.0, 2.0])
            with self.assertLogs("appliance_history.store", "WARNING"):
                store.ingest("heater", {"temp": 3.0}, T0 + 3, "esphome")
        self.assertEqual([r[2] for r in store._state.obs], [1.0, 2.0, 3.0])
        self.assertEqual(store.status()["dropped"], 1)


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

    def test_a_healthy_store_writes_a_row_within_flush_within_of_buffering_it(self):
        # The flusher wakes every FLUSH_EVERY; a batch is due BATCH_AGE after its first row: written by
        # FLUSH_WITHIN (10 s), the most a restart can lose while history is healthy.
        self.assertLessEqual(store.BATCH_AGE + store.FLUSH_EVERY, store.FLUSH_WITHIN)
        self.assertEqual(store.FLUSH_WITHIN, 10.0)
        clock = Clock()
        with mock.patch.object(store, "_now", clock):
            store.ingest("heater", {"temp": 50.0}, T0, "esphome")
            clock.t += store.BATCH_AGE - 0.1
            self.assertEqual(store.flush(), 0)  # not due yet
            clock.t += 0.1
            self.assertEqual(store.flush(), 1)
        self.assertEqual(Obs.objects.count(), 1)

    def test_rows_in_a_write_still_count_as_buffered_until_it_is_done(self):
        """status() (healthz, and anything that waits for a drain) must not read 0 while a write that
        may still fail and put its rows back is in flight."""
        store.ingest("heater", {"temp": 50.0}, T0, "esphome")
        store.ingest_event("heater", "alarm", T0, {"code": "A1"}, "esphome")
        seen = []
        real = Obs.objects.bulk_create

        def watching(fail):
            def write(*a, **k):
                seen.append(store.status()["buffered"])
                if fail:
                    raise OperationalError("down")
                return real(*a, **k)
            return write

        with mock.patch.object(Obs.objects, "bulk_create", side_effect=watching(True)):
            self.assertEqual(store.flush(force=True), 0)
        self.assertEqual(store.status()["buffered"], 2)
        store._state.last_attempt = 0.0
        with mock.patch.object(Obs.objects, "bulk_create", side_effect=watching(False)):
            self.assertEqual(store.flush(force=True), 2)
        self.assertEqual(seen, [2, 2])
        self.assertEqual(store.status()["buffered"], 0)

    def test_healthz_shows_the_buffer_and_what_was_dropped(self):
        store._state.dropped = 7
        store.ingest("heater", {"temp": 50.0}, T0, "esphome")
        body = Client().get("/healthz").json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["history"], {"buffered": 1, "dropped": 7, "down": False})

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


class WriteBoundTests(SimpleTestCase):
    """The stated loss bounds, with production timing (flusher every FLUSH_EVERY, retry every RETRY_EVERY):
    healthy, a row is due by FLUSH_WITHIN and committed by COMMIT_WITHIN; degraded, the buffer (rows in a
    write included) keeps at most MAX_BUFFER rows and MAX_BUFFER_AGE seconds, oldest dropped and counted."""

    def setUp(self):
        started()
        self.clock = Clock()
        self.down = False
        self.attempts = []
        self.written = []
        self.gate = None  # a threading.Event the write waits on (a blocked lock), when set
        self.entered = threading.Event()

        def fence(keys, *a, **kw):
            self.attempts.append(self.clock.t)
            if self.down:
                raise OperationalError("history down")
            self.entered.set()
            if self.gate is not None:
                self.gate.wait(10)

        patches = {
            "_now": self.clock, "configured": mock.Mock(return_value=True), "_drop_connection": mock.Mock(),
            "_fence": fence, "owners": mock.Mock(return_value={}), "_tickets_hold": mock.Mock(return_value={}),
            "_series_id": mock.Mock(return_value=1), "_within": lambda conn, deadline: contextlib.nullcontext(),
            "transaction": mock.Mock(**{"atomic.side_effect": lambda **kw: contextlib.nullcontext()}),
        }
        for name, value in patches.items():
            p = mock.patch.object(store, name, value)
            p.start()
            self.addCleanup(p.stop)
        for model in (Obs, Event):
            p = mock.patch.object(model.objects, "bulk_create",
                                  side_effect=lambda rows, **kw: self.written.extend(r.value for r in rows
                                                                                    if hasattr(r, "value")))
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        store.reset()

    def run_for(self, seconds, per_second, start=0):
        """Ingest ``per_second`` rows a second for ``seconds``, the flusher ticking every FLUSH_EVERY; after
        each step the cap holds (rows in a write included)."""
        n = start
        for _ in range(int(seconds)):
            for _ in range(per_second):
                store.ingest("heater", {"temp": float(n)}, T0 + n, "esphome")
                n += 1
            self.clock.t += 1
            if int(self.clock.t) % int(store.FLUSH_EVERY) == 0:
                store.flush()
            with store._state.lock:
                queued = list(store._state.obs)
                self.assertLessEqual(len(queued) + store._state.inflight, store.MAX_BUFFER)
                if queued:
                    self.assertLessEqual(self.clock.t - queued[0][-1], store.MAX_BUFFER_AGE + 1)
        return n

    def test_the_production_timing(self):
        self.assertEqual((store.FLUSH_EVERY, store.FLUSH_WITHIN, store.WRITE_TIMEOUT, store.COMMIT_WITHIN,
                          store.RETRY_EVERY), (2.0, 10.0, 5.0, 15.0, 30))

    def test_healthy_a_row_is_written_within_flush_within(self):
        for phase in (0.0, 0.5, 1.0, 1.5):
            store.reset()
            started()
            self.written.clear()
            self.clock.t = 1000.0 + phase
            store.ingest("heater", {"temp": 1.0}, T0, "esphome")
            buffered_at = self.clock.t
            while not self.written:
                self.clock.t += 0.5
                if (self.clock.t * 2) % (store.FLUSH_EVERY * 2) == 0:
                    store.flush()
            self.assertLessEqual(self.clock.t - buffered_at, store.FLUSH_WITHIN)

    def test_degraded_one_row_a_second_keeps_15_minutes_and_retries_every_30_s(self):
        self.down = True
        with self.assertLogs("appliance_history.store", "WARNING"):
            sent = self.run_for(1200, 1)
        gaps = [b - a for a, b in zip(self.attempts, self.attempts[1:])]
        self.assertTrue(gaps and min(gaps) >= store.RETRY_EVERY, gaps)
        kept = len(store._state.obs)
        self.assertLessEqual(kept, store.MAX_BUFFER_AGE + 1)
        self.assertEqual(kept + store.status()["dropped"], sent)
        self.down = False
        store._state.last_attempt -= store.RETRY_EVERY  # the retry is due (the clock stays: no more expire)
        store.flush()
        self.assertEqual(len(self.written), kept)
        self.assertEqual(self.written, sorted(self.written))  # the newest, in order
        self.assertEqual(self.written[-1], float(sent - 1))

    def test_degraded_twenty_rows_a_second_keeps_5000(self):
        self.down = True
        with self.assertLogs("appliance_history.store", "WARNING"):
            sent = self.run_for(400, 20)
        self.assertEqual(len(store._state.obs), store.MAX_BUFFER)
        self.assertEqual(store.status()["dropped"], sent - store.MAX_BUFFER)

    def test_a_blocked_write_counts_toward_the_cap_and_its_rows_expire(self):
        for i in range(3000):
            store.ingest("heater", {"temp": float(i)}, T0 + i, "esphome")
        self.clock.t += store.FLUSH_WITHIN
        self.gate = threading.Event()
        result = []
        writer = threading.Thread(target=lambda: result.append(store.flush()))
        writer.start()
        try:
            self.assertTrue(self.entered.wait(5))
            self.assertEqual(store._state.inflight, 3000)
            self.clock.t += 500
            with self.assertLogs("appliance_history.store", "WARNING"):
                for i in range(3000, 7000):  # new rows arrive while the write is blocked
                    store.ingest("heater", {"temp": float(i)}, T0 + i, "esphome")
            with store._state.lock:
                self.assertEqual(len(store._state.obs) + store._state.inflight, store.MAX_BUFFER)
                self.assertEqual(store._state.obs[0][2], 5000.0)  # the oldest waiting ones went
            self.assertEqual(store.status()["dropped"], 2000)
            self.clock.t += store.MAX_BUFFER_AGE - 500 + 1  # the rows in the write are now too old
        finally:
            self.gate.set()
            writer.join(10)
        self.assertEqual(result, [0])
        self.assertEqual(self.written, [])  # expired in the write: dropped, never written late
        self.assertEqual(store.status()["dropped"], 5000)
        self.assertEqual(store._state.inflight, 0)
        self.gate = None
        self.assertEqual(store.flush(force=True), 2000)
        self.assertEqual(self.written, [float(i) for i in range(5000, 7000)])


class WriteTimeoutTests(TransactionTestCase):
    """Every statement of a flush's write is bounded by what is left of WRITE_TIMEOUT
    (``statement_timeout``); past it the write is abandoned and its rows put back."""

    databases = {"default", "history"}

    def setUp(self):
        started()

    def tearDown(self):
        store.reset()

    def test_a_slow_statement_is_cancelled_and_the_rows_put_back(self):
        from django.db import connections

        def slow(live):
            with connections[store.ALIAS].cursor() as cursor:
                cursor.execute("SELECT pg_sleep(3)")

        store.ingest("heater", {"temp": 1.0}, T0, "esphome")
        with mock.patch.object(store, "WRITE_TIMEOUT", 0.3), mock.patch.object(store, "_follow_owners", slow), \
                self.assertLogs("appliance_history.store", "WARNING") as logs:
            began = time.monotonic()
            self.assertEqual(store.flush(force=True), 0)
            took = time.monotonic() - began
        self.assertLess(took, 2.0)
        self.assertIn("statement timeout", logs.output[0])
        self.assertEqual([r[2] for r in store._state.obs], [1.0])
        self.assertIsNotNone(store._state.down_since)
        self.assertFalse(Obs.objects.exists())

    def test_a_write_past_its_deadline_is_abandoned(self):
        store.ingest("heater", {"temp": 1.0}, T0, "esphome")
        with mock.patch.object(store, "WRITE_TIMEOUT", 0.2), \
                mock.patch.object(store, "_follow_owners", lambda live: time.sleep(0.3)), \
                self.assertLogs("appliance_history.store", "WARNING") as logs:
            self.assertEqual(store.flush(force=True), 0)
        self.assertIn("more than", logs.output[0])
        self.assertEqual([r[2] for r in store._state.obs], [1.0])
        self.assertFalse(Obs.objects.exists())

    def test_the_bound_is_local_to_the_write(self):
        store.ingest("heater", {"temp": 1.0}, T0, "esphome")
        self.assertEqual(store.flush(force=True), 1)
        from django.db import connections

        with connections[store.ALIAS].cursor() as cursor:
            cursor.execute("SHOW statement_timeout")
            self.assertEqual(cursor.fetchone()[0], "0")


class HubReadBoundTests(TransactionTestCase):
    """The flush's hub-database reads (who owns each key, whether each ticket holds) are bounded by the
    same deadline as its write: a hub table held under an exclusive lock by another connection makes
    the flush give up by its deadline, its rows go back to the buffer, and nothing is lost beyond the
    caps; once the lock is gone the next flush writes them."""

    databases = {"default", "history"}

    def setUp(self):
        started()
        from appliances.models import Appliance

        self.install = connector_install()
        self.heater = appliance(self.install)
        self.table = Appliance._meta.db_table

    def tearDown(self):
        store.reset()

    @contextlib.contextmanager
    def locked(self, release_after=None):
        """Another hub connection holds ACCESS EXCLUSIVE on the appliance table (released on exit, or
        after ``release_after`` seconds by a timer)."""
        from django.db import connections

        other = connections.create_connection("default")
        other.connect()
        other.set_autocommit(False)
        with other.cursor() as cursor:
            cursor.execute(f'LOCK TABLE "{self.table}" IN ACCESS EXCLUSIVE MODE')
        timer = None
        if release_after is not None:
            # The raw driver connection (Django's wrapper refuses use from another thread).
            raw = other.connection
            timer = threading.Timer(release_after, raw.rollback)
            timer.start()
        try:
            yield
        finally:
            if timer is not None:
                timer.join()
            else:
                other.rollback()
            other.close()

    def _buffer(self, n=3):
        for i in range(n):
            store.ingest("heater", {"temp": float(i)}, T0 + i, "esphome", appliance_pk=self.heater.pk)

    def test_a_locked_hub_table_gives_up_by_the_deadline_and_keeps_the_rows(self):
        self._buffer()
        with mock.patch.object(store, "WRITE_TIMEOUT", 0.5), self.locked(), \
                self.assertLogs("appliance_history.store", "WARNING"):
            began = time.monotonic()
            self.assertEqual(store.flush(force=True), 0)
            took = time.monotonic() - began
        self.assertLess(took, 1.5)
        self.assertEqual([r[2] for r in store._state.obs], [0.0, 1.0, 2.0])  # back, in order
        self.assertEqual(store._state.inflight, 0)
        self.assertEqual(store.status()["dropped"], 0)
        self.assertFalse(Obs.objects.exists())
        # The lock is gone: the next attempt writes them, once, in order.
        store._state.last_attempt = -1e9
        self.assertEqual(store.flush(force=True), 3)
        self.assertEqual(list(Obs.objects.order_by("observed_at").values_list("num", flat=True)), [0.0, 1.0, 2.0])

    def test_at_production_timing(self):
        """The real WRITE_TIMEOUT (5 s): the flush gives up within it (plus slack), never waits for the lock."""
        self._buffer()
        with self.locked(), self.assertLogs("appliance_history.store", "WARNING"):
            began = time.monotonic()
            self.assertEqual(store.flush(force=True), 0)
            took = time.monotonic() - began
        self.assertLess(took, store.WRITE_TIMEOUT + 1.0)
        self.assertGreaterEqual(took, store.WRITE_TIMEOUT - 0.5)
        self.assertEqual(len(store._state.obs), 3)

    def test_the_hub_bound_doesnt_outlive_the_reads(self):
        self._buffer(1)
        self.assertEqual(store.flush(force=True), 1)
        from django.db import connections

        with connections["default"].cursor() as cursor:
            cursor.execute("SHOW lock_timeout")
            lock = cursor.fetchone()[0]
            cursor.execute("SHOW statement_timeout")
            statement = cursor.fetchone()[0]
        self.assertEqual((lock, statement), ("0", "0"))

    def test_negative_control_unbounded_reads_wait_for_the_lock(self):
        """Without the bound on the hub connection the flush waits as long as the lock is held (here a
        timer releases it after 2 s): that is what the bound prevents."""
        self._buffer()
        with mock.patch.object(store, "WRITE_TIMEOUT", 0.5), \
                mock.patch.object(store, "_limit_hub", lambda conn, deadline: contextlib.nullcontext()), \
                self.locked(release_after=2.0):
            began = time.monotonic()
            store.flush(force=True)
            took = time.monotonic() - began
        self.assertGreaterEqual(took, 1.8)


class CumulativeDeadlineTests(TransactionTestCase):
    """ONE deadline across every statement of a flush, at production timing (WRITE_TIMEOUT 5 s, inside
    the 15 s COMMIT_WITHIN contract): the fence takes all its keys in one statement, the ticket check
    is one query however many tickets, and every statement on either database is re-bounded from the
    time left just before it. Contention spread over several keys and tickets (each wait shorter than
    the budget, their sum longer) still ends the flush by its deadline with its rows put back."""

    databases = {"default", "history"}
    KEYS = [f"k{i}" for i in range(6)]

    def setUp(self):
        started()
        self.install = connector_install()
        self.appliances = [appliance(self.install, key=k, name=f"Heater {k}") for k in self.KEYS]

    def tearDown(self):
        store.reset()

    def _buffer(self):
        from appliances import bindings

        for i, a in enumerate(self.appliances):
            store.ingest(a.key, {"temp": float(i)}, T0 + i, "esphome", appliance_pk=a.pk,
                         ticket=bindings.ticket(a))

    @contextlib.contextmanager
    def held_keys(self, every):
        """Another history connection holds every key's fence (session locks); a thread releases them one
        at a time, in the fence's order, every ``every`` seconds."""
        from django.db import connections

        other = connections.create_connection(store.ALIAS)
        other.connect()
        raw = other.connection
        raw.autocommit = True
        with raw.cursor() as cursor:
            for key in self.KEYS:
                cursor.execute("SELECT pg_advisory_lock(%s, hashtext(%s))", [store.FENCE_CLASS, key])
        stop = threading.Event()

        def release():
            for key in sorted(self.KEYS):
                if stop.wait(every):
                    break
                with raw.cursor() as c:
                    c.execute("SELECT pg_advisory_unlock(%s, hashtext(%s))", [store.FENCE_CLASS, key])

        t = threading.Thread(target=release, daemon=True)
        t.start()
        try:
            yield
        finally:
            stop.set()
            t.join(10)
            other.close()

    def _timed_flush(self):
        began = time.monotonic()
        written = store.flush(force=True)
        return written, time.monotonic() - began

    def test_the_fence_and_the_ticket_check_are_one_statement_each(self):
        from django.db import connections
        from django.test.utils import CaptureQueriesContext

        self._buffer()
        with CaptureQueriesContext(connections[store.ALIAS]) as hist, \
                CaptureQueriesContext(connections["default"]) as hub:
            self.assertEqual(store.flush(force=True), len(self.KEYS))
        fences = [q["sql"] for q in hist.captured_queries if "advisory" in q["sql"]]
        self.assertEqual(len(fences), 1, fences)
        reads = [q["sql"] for q in hub.captured_queries if "set_config" not in q["sql"]
                 and "current_setting" not in q["sql"] and "SAVEPOINT" not in q["sql"]
                 and q["sql"] not in ("BEGIN", "COMMIT")]
        self.assertEqual(len(reads), 2, reads)  # owners() and the tickets: one query each

    def test_contention_across_several_keys_ends_by_the_deadline(self):
        """Six keys, each held 1.5 s longer than the one before: 9 s in all, each wait under the 5 s
        budget. The flush gives up by WRITE_TIMEOUT and keeps its rows."""
        self._buffer()
        with self.held_keys(1.5), self.assertLogs("appliance_history.store", "WARNING"):
            written, took = self._timed_flush()
        self.assertEqual(written, 0)
        self.assertLess(took, store.WRITE_TIMEOUT + 1.0)
        self.assertLessEqual(store.WRITE_TIMEOUT + store.FLUSH_WITHIN, store.COMMIT_WITHIN)
        self.assertEqual(sorted(r[2] for r in store._state.obs), [float(i) for i in range(len(self.KEYS))])
        self.assertFalse(Obs.objects.exists())
        store._state.last_attempt = -1e9
        self.assertEqual(store.flush(force=True), len(self.KEYS))  # released: written once

    def test_negative_control_one_lock_per_statement_runs_past_the_deadline(self):
        """The old fence (one statement per key, the budget set once before it) waits the full 9 s."""
        from django.db import connections

        def per_key(keys, shared=True, wait=None):
            with connections[store.ALIAS].cursor() as cursor:
                raw = cursor.cursor
                for key in sorted(set(keys)):
                    raw.execute("SELECT pg_advisory_xact_lock_shared(%s, hashtext(%s))", [store.FENCE_CLASS, key])

        self._buffer()
        with self.held_keys(1.5), mock.patch.object(store, "_fence", per_key):
            _written, took = self._timed_flush()
        self.assertGreater(took, store.WRITE_TIMEOUT + 1.0)

    def _slow_hub(self, per_statement):
        """Each hub statement of the flush's reads takes ``per_statement`` seconds of server time (run
        after the bound is set, so it counts against it)."""
        real = store._limit_hub

        @contextlib.contextmanager
        def slowed(conn, deadline):
            def slow(execute, sql, params, many, context):
                if "set_config" not in sql and "current_setting" not in sql and "SAVEPOINT" not in sql:
                    context["cursor"].cursor.execute("SELECT pg_sleep(%s)", [per_statement])
                return execute(sql, params, many, context)

            with real(conn, deadline), conn.execute_wrapper(slow):
                yield

        return mock.patch.object(store, "_limit_hub", slowed)

    def test_many_tickets_cost_one_statement_within_the_deadline(self):
        """1.2 s per hub statement: the reads (two statements) fit in the 5 s budget whatever the
        number of tickets."""
        self._buffer()
        with self._slow_hub(1.2):
            written, took = self._timed_flush()
        self.assertEqual(written, len(self.KEYS))
        self.assertLess(took, store.WRITE_TIMEOUT)

    def test_slow_hub_statements_end_by_the_deadline(self):
        """3 s per hub statement: the second is cut at what is left of the budget, the flush gives up by
        WRITE_TIMEOUT and keeps its rows."""
        self._buffer()
        with self._slow_hub(3.0), self.assertLogs("appliance_history.store", "WARNING"):
            written, took = self._timed_flush()
        self.assertEqual(written, 0)
        self.assertLess(took, store.WRITE_TIMEOUT + 1.0)
        self.assertEqual(len(store._state.obs), len(self.KEYS))

    def test_negative_control_a_query_per_ticket_runs_past_the_deadline(self):
        """The old ticket check (one query per ticket, the budget set once): 7 slow statements, ~8.4 s."""
        from appliances import bindings

        real = store._limit_hub

        @contextlib.contextmanager
        def set_once(conn, deadline):
            ms = f"{max(1, int((deadline - time.monotonic()) * 1000))}ms"
            with conn.cursor() as cursor:
                cursor.execute("SELECT set_config('statement_timeout', %s, true)", [ms])

            def slow(execute, sql, params, many, context):
                context["cursor"].cursor.execute("SELECT pg_sleep(1.2)")
                return execute(sql, params, many, context)

            with conn.execute_wrapper(slow):
                yield

        self._buffer()
        with mock.patch.object(store, "_limit_hub", set_once), \
                mock.patch.object(store, "_tickets_hold", lambda ts: {t: bindings.still(t) for t in ts}):
            _written, took = self._timed_flush()
        self.assertIsNotNone(real)
        self.assertGreater(took, store.WRITE_TIMEOUT + 1.0)

class CommitWithinDeadlineTests(TransactionTestCase):
    """The deadline includes the COMMIT. A foreign key checked at COMMIT (Obs.series is DEFERRABLE
    INITIALLY DEFERRED) used to wait there with the old timeouts back in force: unbounded. Now the
    bounded transaction checks constraints as each statement runs (under its bound) and keeps the bound
    through COMMIT, so a Series row held by another transaction makes the flush give up by its deadline,
    with its rows put back."""

    databases = {"default", "history"}

    def setUp(self):
        started()
        self.appliance = appliance(connector_install(), key="wh", name="Heater")

    def tearDown(self):
        store.reset()

    def _ingest(self, value, at):
        from appliances import bindings

        store.ingest(self.appliance.key, {"temp": value}, at, "esphome", appliance_pk=self.appliance.pk,
                     ticket=bindings.ticket(self.appliance))

    @contextlib.contextmanager
    def series_held(self, sid, seconds):
        """Another history transaction holds the Series row FOR UPDATE (which blocks the foreign-key
        check's FOR KEY SHARE) for ``seconds``."""
        from django.db import connections

        other = connections.create_connection(store.ALIAS)
        other.connect()
        raw = other.connection
        raw.autocommit = False
        with raw.cursor() as cursor:
            cursor.execute(f'SELECT id FROM "{Series._meta.db_table}" WHERE id = %s FOR UPDATE', [sid])
        stop = threading.Event()

        def release():
            stop.wait(seconds)
            raw.rollback()

        t = threading.Thread(target=release, daemon=True)
        t.start()
        try:
            yield
        finally:
            stop.set()
            t.join(10)
            other.close()

    def _prime(self):
        """A first flush creates the series and caches its id, so the next one inserts Obs only."""
        self._ingest(1.0, T0)
        self.assertEqual(store.flush(force=True), 1)
        (sid,) = set(store._state.series_ids.values())
        self._ingest(2.0, T0 + 60)
        return sid

    def _timed_flush(self):
        began = time.monotonic()
        written = store.flush(force=True)
        return written, time.monotonic() - began

    def test_a_foreign_key_wait_ends_by_the_deadline(self):
        sid = self._prime()
        with self.series_held(sid, store.WRITE_TIMEOUT + 4), \
                self.assertLogs("appliance_history.store", "WARNING"):
            written, took = self._timed_flush()
        self.assertEqual(written, 0)
        self.assertLess(took, store.WRITE_TIMEOUT + 1.0)
        self.assertEqual([r[2] for r in store._state.obs], [2.0])  # put back
        self.assertEqual(Obs.objects.count(), 1)
        store._state.last_attempt = -1e9
        self.assertEqual(store.flush(force=True), 1)  # released: written once
        self.assertEqual(sorted(Obs.objects.values_list("value", flat=True)), [1.0, 2.0])

    def test_the_bound_covers_the_commit(self):
        """Inside the bounded transaction constraints are IMMEDIATE and the timeouts are still set when
        the block ends (they govern the COMMIT); nothing is left behind after it."""
        from django.db import connections, transaction

        conn = connections[store.ALIAS]
        seen = {}
        with transaction.atomic(using=store.ALIAS):
            with store._within(conn, time.monotonic() + store.WRITE_TIMEOUT):
                Series.objects.exists()
            with conn.cursor() as cursor:
                cursor.execute("SELECT current_setting('statement_timeout'), current_setting('lock_timeout')")
                seen["at_commit"] = cursor.fetchone()
        with conn.cursor() as cursor:
            cursor.execute("SELECT current_setting('statement_timeout'), current_setting('lock_timeout')")
            seen["after"] = cursor.fetchone()
        self.assertNotIn("0", seen["at_commit"], seen)
        self.assertEqual(seen["after"], ("0", "0"), seen)

    def test_negative_control_restored_timeouts_wait_at_commit(self):
        """The old bound (constraints left DEFERRED, timeouts put back before COMMIT) waits at COMMIT
        until the other transaction lets go, past the deadline."""

        @contextlib.contextmanager
        def old_within(conn, deadline):
            state = {}

            def bound(execute, sql, params, many, context):
                ms = f"{max(1, int((deadline - time.monotonic()) * 1000))}ms"
                raw = context["cursor"].cursor
                if "before" not in state:
                    raw.execute("SELECT current_setting('lock_timeout'), current_setting('statement_timeout')")
                    state["before"] = raw.fetchone()
                raw.execute("SELECT set_config('lock_timeout', %s, true), set_config('statement_timeout', %s, true)",
                            [ms, ms])
                return execute(sql, params, many, context)

            try:
                with conn.execute_wrapper(bound):
                    yield
            finally:
                if "before" in state:
                    with conn.cursor() as cursor:
                        cursor.execute("SELECT set_config('lock_timeout', %s, true), "
                                       "set_config('statement_timeout', %s, true)", list(state["before"]))

        sid = self._prime()
        with self.series_held(sid, store.WRITE_TIMEOUT + 4), mock.patch.object(store, "_within", old_within):
            _written, took = self._timed_flush()
        self.assertGreater(took, store.WRITE_TIMEOUT + 1.0)
