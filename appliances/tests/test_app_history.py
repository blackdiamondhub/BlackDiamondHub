"""M8a-1 (d): ``appliances.history`` for the Appliances app (plan §2.2).

- the shapes as pure functions: M6's ``changes`` segments (initial state, merge, gaps, end) and the feeder's
  ``feeds`` (portions pairing, one feed per ``last_fed_at`` second);
- the op: an optional ``read`` ticket picks the principal (a guest is capped, a ticket never adds a grant,
  any other ticket kind is ``bad_ticket``); ``shape`` validation; the real store end to end; the row cap
  (newest kept, ``truncated``) and the streamed read.
"""
from datetime import datetime, timezone as dt_tz
from unittest import mock

from django.test import SimpleTestCase
from django.utils import timezone

from appliances.control import history
from broker import visitor

from .test_app_view import ViewBase
from .test_consumer import CONTROL, HISTORY, READ, consumer_install, session_for, set_shares

L = 900.0  # the store's hold


class SegmentTests(SimpleTestCase):
    def seg(self, rows, since=0.0, until=3600.0, before=None, limit=L):
        return history.segments(rows, since, until, limit, before=before)

    def test_no_rows_and_nothing_before_is_unknown_throughout(self):
        self.assertEqual(self.seg([]), [[0.0, 3600.0, None]])

    def test_the_value_before_opens_the_range_only_within_the_limit(self):
        self.assertEqual(self.seg([(100.0, "eco")], before=(-60.0, "eco"))[0], [0.0, 1000.0, "eco"])
        self.assertEqual(self.seg([(100.0, "eco")], before=(-L - 1, "eco"))[0], [0.0, 100.0, None])

    def test_equal_values_merge_and_a_change_ends_a_segment(self):
        rows = [(0.0, "eco"), (300.0, "eco"), (600.0, "high_demand"), (900.0, "high_demand")]
        self.assertEqual(self.seg(rows, until=1200.0), [[0.0, 600.0, "eco"], [600.0, 1200.0, "high_demand"]])

    def test_a_silence_longer_than_the_limit_is_a_gap_never_a_bridge(self):
        rows = [(0.0, True), (2000.0, True)]
        self.assertEqual(self.seg(rows, until=2500.0), [[0.0, L, True], [L, 2000.0, None], [2000.0, 2500.0, True]])

    def test_the_end_holds_for_the_limit_then_is_unknown(self):
        self.assertEqual(self.seg([(0.0, "eco")]), [[0.0, L, "eco"], [L, 3600.0, None]])
        self.assertEqual(self.seg([(3000.0, "eco")]), [[0.0, 3000.0, None], [3000.0, 3600.0, "eco"]])

    def test_an_unknown_reading_is_its_own_segment(self):
        rows = [(0.0, "eco"), (100.0, None), (200.0, "eco")]
        self.assertEqual(self.seg(rows, until=300.0), [[0.0, 100.0, "eco"], [100.0, 200.0, None], [200.0, 300.0, "eco"]])

    def test_segments_cover_the_range_without_overlap(self):
        import random

        rnd = random.Random(7)
        for _ in range(200):
            rows = sorted((rnd.uniform(0, 3600), rnd.choice(["a", "b", None])) for _ in range(rnd.randint(0, 12)))
            before = (rnd.uniform(-2000, 0), "a") if rnd.random() < 0.5 else None
            out = self.seg(rows, before=before)
            self.assertEqual(out[0][0], 0.0)
            self.assertEqual(out[-1][1], 3600.0)
            for (s1, e1, v1), (s2, _e2, v2) in zip(out, out[1:]):
                self.assertEqual(e1, s2)
                self.assertLess(s1, e1)
                self.assertNotEqual(v1, v2)  # equal neighbours merge


class FeedTests(SimpleTestCase):
    def test_portions_from_the_same_report_then_within_60_s_then_held_else_unknown(self):
        fed = [(1000.0, 990.0), (2000.0, 1990.0), (3000.0, 2990.0), (9000.0, 8990.0)]
        portions = [(1000.0, 2), (2030.0, 3), (2900.0, 1)]
        self.assertEqual(history.feeds(fed, portions, 0.0, 10000.0, limit=L),
                         [[990, 2], [1990, 3], [2990, 1], [8990, None]])

    def test_one_feed_per_second_and_the_known_one_isnt_new(self):
        fed = [(100.0, 50.2), (400.0, 50.7), (700.0, 50.2), (1000.0, 900.0)]  # heartbeats re-record the same feed
        self.assertEqual([f[0] for f in history.feeds(fed, [], 0.0, 2000.0)], [50, 900])
        self.assertEqual([f[0] for f in history.feeds(fed, [], 0.0, 2000.0, before=50.0)], [900])

    def test_feeds_outside_the_range_or_not_numbers_are_left_out(self):
        fed = [(100.0, -5.0), (200.0, True), (300.0, "x"), (400.0, 150.0)]
        self.assertEqual(history.feeds(fed, [], 0.0, 1000.0), [[150, None]])


class HistoryOpBase(ViewBase):
    databases = {"default", "history"}

    def setUp(self):
        super().setUp()
        from appliance_history import store

        store.reset()
        store._state.started = True
        self.addCleanup(store.reset)
        self.store = store
        self.until = float(int(timezone.now().timestamp()) - 60)

    def put(self, sensor, rows):
        for at, v in rows:
            self.store.ingest("heater", {sensor: v}, at, "esphome")
            self.store._state.last.clear()
        self.store.flush(force=True)

    def ask(self, sensor="mode_setting", since=3600, **extra):
        return {"key": "heater", "sensor": sensor, "since": self.until - since, "until": self.until, **extra}


class HistoryTicketTests(HistoryOpBase):
    def test_no_ticket_is_prs_behaviour(self):
        self.put("setpoint", [(self.until - 100, 50.0)])
        out = self.ok("history", self.ask("setpoint"))
        self.assertEqual((out["points"], out["shape"], out["truncated"]), ([[self.until - 100, 50.0]], "last", False))

    def test_an_admin_read_ticket_is_accepted(self):
        self.assertEqual(self.ok("history", {**self.ask("setpoint"), **self.as_admin()})["points"], [])

    def test_only_a_standing_read_ticket(self):
        other = session_for(self.admin)
        cases = {
            "a status ticket": {"ticket": self.status_ticket("admin")},
            "a page ticket": {"ticket": self.mint(install=self.app), "vid": visitor.vid(self.sk)},
            "another session's vid": {"ticket": self.read_ticket(), "vid": visitor.vid(other)},
            "garbage": {"ticket": "x"},
        }
        for name, extra in cases.items():
            with self.subTest(name):
                status, err = self.error("history", {**self.ask("setpoint"), **extra})
                self.assertEqual((status, err["code"]), (403, "bad_ticket"))

    def test_a_ticket_never_adds_the_history_grant(self):
        reader = consumer_install("reader", perms=(READ,))
        payload = {**self.ask("setpoint"), "ticket": self.read_ticket(install=reader), "vid": visitor.vid(self.sk)}
        self.assertEqual(self.error("history", payload, reader)[1]["code"], "not_found")

    def test_a_guest_reads_only_a_shared_connectors_history(self):
        gsk = session_for(None)
        guest = {"ticket": self.read_ticket(sk=gsk, user=None), "vid": visitor.vid(gsk)}
        self.assertEqual(self.error("history", {**self.ask("setpoint"), **guest})[1]["code"], "not_found")
        set_shares(["home_appliances", "rheem_hpwh"])  # the connector's pages only: none of its data
        self.assertEqual(self.error("history", {**self.ask("setpoint"), **guest})[1]["code"], "not_found")
        set_shares(["home_appliances"], [self.install])  # its appliance data
        self.assertEqual(self.ok("history", {**self.ask("setpoint"), **guest})["points"], [])

    def test_a_capped_app_with_no_ticket_reads_only_shared_data(self):
        """M8 r1 H2 for history: the app itself, while guest-usable, is cut to the guest-shared connectors."""
        set_shares(["home_appliances"])
        self.assertEqual(self.error("history", self.ask("setpoint"))[1]["code"], "not_found")
        set_shares(["home_appliances"], [self.install])
        self.assertEqual(self.ok("history", self.ask("setpoint"))["points"], [])

    def test_the_install_is_read_again_after_the_broker_read_it(self):
        """M8 r1 M3 for history: a grant revoked, or the install disabled, after auth is what the op sees."""
        from broker.models import AppInstall

        from appliances.control import view

        for name, change, code in (
                ("revoked", lambda: AppInstall.objects.filter(pk=self.app.pk).update(granted_permissions=[]),
                 "not_found"),
                ("disabled", lambda: AppInstall.objects.filter(pk=self.app.pk).update(enabled=False), "not_found")):
            with self.subTest(name):
                real = view._fresh

                def fresh(install, change=change):
                    change()
                    return real(install)

                with mock.patch.object(view, "_fresh", fresh):
                    self.assertEqual(self.error("history", self.ask("setpoint"))[1]["code"], code)
                AppInstall.objects.filter(pk=self.app.pk).update(enabled=True,
                                                                  granted_permissions=[READ, HISTORY, CONTROL])


class HistoryShapeTests(HistoryOpBase):
    def test_bad_shapes_are_invalid(self):
        for extra in ({"shape": "bars"}, {"shape": "changes", "step": 60}, {"shape": "changes", "sensor": "setpoint"}):
            with self.subTest(extra):
                self.assertEqual(self.error("history", {**self.ask(), **extra})[1]["code"], "invalid")

    def test_changes_from_the_real_store(self):
        u = self.until
        self.put("mode_setting", [(u - 3700, "eco"), (u - 3000, "eco"), (u - 2000, "high_demand")])
        out = self.ok("history", self.ask(shape="changes"))
        since = u - 3600
        self.assertEqual(out["segments"], [[since, u - 3000 + L, "eco"], [u - 3000 + L, u - 2000, None],
                                           [u - 2000, u - 2000 + L, "high_demand"], [u - 2000 + L, u, None]])
        self.assertFalse(out["truncated"])
        self.assertNotIn("points", out)

    def test_the_row_cap_keeps_the_newest_and_says_truncated(self):
        u = self.until
        self.put("setpoint", [(u - 50 * i, float(i)) for i in range(5)])
        with mock.patch.object(history, "ROW_CAP", 3):
            out = self.ok("history", self.ask("setpoint"))
            self.assertTrue(out["truncated"])
            self.assertEqual([p[1] for p in out["points"]], [2.0, 1.0, 0.0])
            seg = self.ok("history", self.ask(shape="changes"))
            self.assertFalse(seg["truncated"])  # mode_setting has no rows

    def test_the_raw_series_is_streamed_never_listed(self):
        self.put("setpoint", [(self.until - 10, 1.0)])
        with mock.patch.object(self.store, "series_values", side_effect=AssertionError("listed")):
            self.assertEqual(len(self.ok("history", self.ask("setpoint"))["points"]), 1)

    def test_iter_series_streams_newest_first_with_both_ends_inclusive(self):
        u = self.until
        self.put("setpoint", [(u - 100, 1.0), (u - 50, 2.0), (u, 3.0)])
        start, end = (datetime.fromtimestamp(x, tz=dt_tz.utc) for x in (u - 100, u))
        it = self.store.iter_series("heater", "setpoint", start, end, newest_first=True, chunk_size=1)
        self.assertFalse(isinstance(it, list))
        self.assertEqual([v for _t, v in it], [3.0, 2.0, 1.0])


class FeederHistoryTests(HistoryOpBase):
    """``changes`` of a feeder's ``last_fed_at`` answers ``feeds`` (the heater stands in for a feeder)."""

    def test_feeds_through_the_op(self):
        from bdh_sdk import appliance_contracts as contracts

        from appliances.control import consumer

        feeder = contracts.BASE["pet_feeder/1"]
        u = self.until
        self.put("last_fed_at", [(u - 1000, u - 1005), (u - 500, u - 505)])
        self.put("last_fed_portions", [(u - 1000, 2), (u - 470, 4)])
        with mock.patch.object(consumer, "contract_of", lambda a: feeder):
            out = self.ok("history", self.ask("last_fed_at", shape="changes"))
            self.assertEqual(out["feeds"], [[int(u - 1005), 2], [int(u - 505), 4]])
            self.assertEqual(self.error("history", self.ask("last_fed_portions", shape="changes"))[1]["code"],
                             "invalid")
