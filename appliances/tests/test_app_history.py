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
    def test_portions_from_the_same_report_then_within_60_s_else_unknown(self):
        fed = [(1000.0, 990.0), (2000.0, 1990.0), (3000.0, 2990.0), (9000.0, 8990.0)]
        portions = [(1000.0, 2), (2030.0, 3), (2900.0, 1)]
        self.assertEqual(history.feeds(fed, portions, 0.0, 10000.0),
                         [[990, 2], [1990, 3], [2990, None], [8990, None]])

    def test_an_unknown_feed_never_borrows_an_earlier_feeds_portions(self):
        """r2 M2: the feed at 3000 has no portions of its own; the 2 held from the feed before is not its."""
        fed = [(1000.0, 1000.0), (3000.0, 3000.0)]
        self.assertEqual(history.feeds(fed, [(1000.0, 2)], 0.0, 4000.0), [[1000, 2], [3000, None]])

    def test_a_feed_reported_without_portions_never_takes_the_next_feeds(self):
        """r3 M2, as a table: feed A at 100 has no portions, feed B at 130 reports its own (or one in its
        window). A stays null, B is exact, and no portions row is counted twice."""
        cases = {
            "B's own, with B": ([(130.0, 3)], [[100, None], [130, 3]]),
            "B's, 10 s after B": ([(140.0, 3)], [[100, None], [130, 3]]),
            "A's, before B; then B's own": ([(110.0, 2), (130.0, 3)], [[100, 2], [130, 3]]),
            "A's own and B's own": ([(100.0, 2), (130.0, 3)], [[100, 2], [130, 3]]),
            "only A's own": ([(100.0, 2)], [[100, 2], [130, None]]),
            "one row after both": ([(150.0, 4)], [[100, None], [130, 4]]),
        }
        fed = [(100.0, 100.0), (130.0, 130.0)]
        for name, (portions, want) in cases.items():
            with self.subTest(name):
                got = history.feeds(fed, portions, 0.0, 1000.0)
                self.assertEqual(got, want)
                self.assertLessEqual(sum(v for _t, v in got if v is not None), sum(v for _t, v in portions))

    def test_a_feed_past_either_edge_keeps_its_portions_from_the_feeds_in_range(self):
        """r4 M1: every feed read is a pairing candidate; only then is the answer cut to since..until."""
        cases = {
            # A at 100 in range, no portions; B at 130 just past until=120 reports its own at 140.
            "newer feed past until": ([(100.0, 100.0), (130.0, 130.0)], [(140.0, 3)], 0.0, 120.0,
                                      [[100, None]]),
            "newer feed past until, its own row": ([(100.0, 100.0), (130.0, 130.0)], [(130.0, 3)], 0.0, 120.0,
                                                   [[100, None]]),
            # A at 105 in range, no portions; P (fed at 95, before since=100) reported late at 110, its row at 115.
            "older feed before since, reported late": ([(105.0, 105.0), (110.0, 95.0)], [(115.0, 3)], 100.0,
                                                       1000.0, [[105, None]]),
            # P reported before since (not read); its row at 101 goes nowhere, A at 105 stays unknown.
            "older feed before since, not read": ([(105.0, 105.0)], [(101.0, 3)], 100.0, 1000.0, [[105, None]]),
            "in range, own row": ([(105.0, 105.0), (130.0, 130.0)], [(105.0, 2), (140.0, 3)], 100.0, 120.0,
                                  [[105, 2]]),
        }
        for name, (fed, portions, since, until, want) in cases.items():
            with self.subTest(name):
                self.assertEqual(history.feeds(fed, portions, since, until), want)

    def test_the_merge_is_linear_and_matches_the_rule_on_random_streams(self):
        """The rule, row by row and by brute force: each portions row belongs to the latest feed first reported
        at or before it, within PORTIONS_WITHIN; a feed keeps its own row (same t) else its first one. Every
        value is a distinct row's (unique values), so none is counted twice."""
        import random

        rnd = random.Random(11)

        def rule(ts, portions):
            got = {}
            for pt, v in portions:  # oldest first
                owners = [t for t in ts if t <= pt]
                if not owners or pt - owners[-1] > history.PORTIONS_WITHIN:
                    continue
                t = owners[-1]
                if pt == t:
                    got[t] = ("own", v)
                elif t not in got:
                    got[t] = ("took", v)
            return [[int(t), got[t][1] if t in got else None] for t in ts]

        for _ in range(300):
            ts = sorted({round(rnd.uniform(0, 5000)) for _ in range(rnd.randint(0, 15))})
            fed = [(float(t), float(t)) for t in ts]
            portions = sorted(((float(rnd.choice(ts) + rnd.choice([0, 5, 30, 59, 60, 61, -3])) if ts else 1.0,
                                1000 + n) for n in range(rnd.randint(0, 15))), key=lambda p: p[0])
            got = history.feeds(fed, portions, 0.0, 6000.0)
            self.assertEqual(got, rule(ts, portions))
            used = [v for _t, v in got if v is not None]
            self.assertEqual(len(used), len(set(used)))  # no row counted twice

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
        from appliances import rules

        L = history.hold(rules.freshness(self.heater))
        self.assertLess(L, 700.0)  # the live state's (600 s here), never the store's own 900 s hold (r2 M3)
        u = self.until
        self.put("mode_setting", [(u - 3700, "eco"), (u - 3000, "eco"), (u - 2000, "high_demand")])
        out = self.ok("history", self.ask(shape="changes"))
        since = u - 3600
        # The value from before the range holds for L, the silence after it is a gap (L < 700 s here).
        self.assertEqual(out["segments"], [[since, u - 3700 + L, "eco"], [u - 3700 + L, u - 3000, None],
                                           [u - 3000, u - 3000 + L, "eco"], [u - 3000 + L, u - 2000, None],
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


class GridTests(HistoryOpBase):
    """r2 M1: a cut keeps the requested bucket grid; the answer says which range it covers (``from``)."""

    def test_points_bucket_on_the_origin_not_the_first_row(self):
        rows = [(130.0, 1), (250.0, 2), (370.0, 3)]
        self.assertEqual(history.points(rows, 0.0, 600.0, 300, 10)[0], [[300.0, 2], [600.0, 3]])

    def test_a_truncated_answer_has_the_untruncated_grid_and_a_straddled_bucket_keeps_its_newest_value(self):
        u = self.until
        # 12 rows, 100 s apart; with a 300 s step the cut (after the newest 5) runs through a bucket.
        self.put("setpoint", [(u - 3500 + 100 * i + 7, float(i)) for i in range(12)])
        full = self.ok("history", self.ask("setpoint", step=300))
        self.assertFalse(full["truncated"])
        self.assertEqual(full["from"], u - 3600)
        with mock.patch.object(history, "ROW_CAP", 5):
            cut = self.ok("history", self.ask("setpoint", step=300))
        self.assertTrue(cut["truncated"])
        oldest_kept = u - 3500 + 100 * 7 + 7
        self.assertEqual(cut["from"], oldest_kept)
        self.assertEqual(cut["points"], full["points"][-len(cut["points"]):])
        self.assertTrue(any(end - 300 < oldest_kept < end for end, _v in cut["points"]),
                        "the test must cut through a bucket")

    def test_from_is_the_coverage_boundary_after_the_max_points_cut_too(self):
        """Every shape: with MAX_POINTS cutting, ``from`` is where the kept answer starts, and nothing kept is
        older than it."""
        from bdh_sdk import appliance_contracts as contracts

        from appliances.control import consumer

        u = self.until
        self.put("setpoint", [(u - 3000 + 400 * i + 7, float(i)) for i in range(6)])
        self.put("mode_setting", [(u - 3000 + 400 * i, ["eco", "high_demand"][i % 2]) for i in range(6)])
        with mock.patch.object(consumer, "MAX_POINTS", 2):
            raw = self.ok("history", self.ask("setpoint"))
            self.assertEqual((raw["truncated"], raw["from"]), (True, raw["points"][0][0]))
            stepped = self.ok("history", self.ask("setpoint", step=300))
            first_end = stepped["points"][0][0]
            self.assertEqual((stepped["truncated"], stepped["from"]), (True, first_end - 300))
            self.assertEqual((stepped["from"] - (u - 3600)) % 300, 0)  # on the requested grid
            seg = self.ok("history", self.ask(shape="changes"))
            self.assertEqual((seg["truncated"], seg["from"]), (True, seg["segments"][0][0]))
            self.put("last_fed_at", [(u - 3000 + 400 * i, u - 3000 + 400 * i) for i in range(4)])
            with mock.patch.object(consumer, "contract_of", lambda a: contracts.BASE["pet_feeder/1"]):
                fed = self.ok("history", self.ask("last_fed_at", shape="changes"))
            self.assertEqual((fed["truncated"], fed["from"]), (True, fed["feeds"][0][0]))
        full = self.ok("history", self.ask("setpoint"))
        self.assertEqual(full["from"], u - 3600)
        kept = [p for p in full["points"] if p[0] >= raw["from"]]
        self.assertEqual(kept, raw["points"])

    def test_changes_after_a_cut_start_at_the_oldest_kept_row(self):
        u = self.until
        self.put("mode_setting", [(u - 300, "eco"), (u - 200, "high_demand"), (u - 100, "eco")])
        with mock.patch.object(history, "ROW_CAP", 2):
            out = self.ok("history", self.ask(shape="changes"))
        self.assertTrue(out["truncated"])
        self.assertEqual((out["from"], out["segments"][0][0]), (u - 200, u - 200))


class FreshnessTests(HistoryOpBase):
    """r2 M3: charts hold a value as long as the live state calls it current."""

    def set_freshness(self, secs):
        from appliances.models import Mapping

        m = Mapping.objects.get(appliance=self.heater)
        spec = dict(m.spec)
        roles = spec.get("roles") or {}
        spec["freshness"] = {r: secs for r, d in roles.items() if d.get("required", True) and r in (m.roles or {})}
        self.assertTrue(spec["freshness"], "the test needs a required, bound role")
        Mapping.objects.filter(pk=m.pk).update(spec=spec)

    def test_the_rule_matches_the_live_states(self):
        from appliances import rules
        from appliances.models import Mapping

        self.set_freshness(400)
        self.assertEqual(rules.freshness(self.heater), 400.0)
        Mapping.objects.filter(appliance=self.heater).update(approved_at=None)
        self.assertEqual(rules.freshness(self.heater), float(rules.PUSH_FRESHNESS))

    def test_a_source_fresher_than_the_stores_hold_ends_the_value_at_its_own_freshness(self):
        self.set_freshness(400)
        u = self.until
        self.put("mode_setting", [(u - 3000, "eco")])
        out = self.ok("history", self.ask(shape="changes"))
        self.assertEqual(out["segments"], [[u - 3600, u - 3000, None], [u - 3000, u - 2600, "eco"], [u - 2600, u, None]])

    def test_the_value_before_the_range_counts_only_within_that_freshness(self):
        self.set_freshness(400)
        u = self.until
        self.put("mode_setting", [(u - 3600 - 500, "eco")])  # within the store's 900, not the source's 400
        self.assertEqual(self.ok("history", self.ask(shape="changes"))["segments"], [[u - 3600, u, None]])

    def test_a_freshness_under_the_heartbeat_spacing_never_breaks_a_healthy_flat_stream(self):
        """The live state keeps an unchanged value current while the stream is alive; history shows that as a
        heartbeat row at most every HEARTBEAT_SPACING, so the hold is never shorter."""
        self.set_freshness(60)
        self.assertEqual(history.hold(60), history.HEARTBEAT_SPACING)
        u = self.until
        self.put("mode_setting", [(u - 2000, "eco"), (u - 2000 + 330, "eco"), (u - 2000 + 660, "eco")])
        segs = self.ok("history", self.ask(shape="changes"))["segments"]
        self.assertIn([u - 2000, u - 2000 + 660 + history.HEARTBEAT_SPACING, "eco"], segs)


class FeederRangeTests(HistoryOpBase):
    """r2 M2 and M4: the feeder's portions over the whole range plus the pairing window, one row budget."""

    def feeds(self, since=3600):
        from bdh_sdk import appliance_contracts as contracts

        from appliances.control import consumer

        with mock.patch.object(consumer, "contract_of", lambda a: contracts.BASE["pet_feeder/1"]):
            return self.ok("history", self.ask("last_fed_at", since=since, shape="changes"))

    def test_the_newest_feed_of_a_31_day_range_keeps_its_portions(self):
        u = self.until
        self.put("last_fed_at", [(u - 31 * 86400 + 10, u - 31 * 86400 + 5), (u - 30, u - 35)])
        self.put("last_fed_portions", [(u - 31 * 86400 + 10, 1), (u - 30 + 40, 3)])  # 40 s after: past until
        out = self.feeds(since=31 * 86400)
        self.assertEqual(out["feeds"], [[int(u - 31 * 86400 + 5), 1], [int(u - 35), 3]])
        self.assertFalse(out["truncated"])

    def test_two_feeds_of_the_same_size_in_a_row_both_keep_their_portions(self):
        """The store records a feed's portions even when they equal the last feed's (store.PAIRED)."""
        u = self.until
        self.store.ingest("heater", {"last_fed_at": u - 1000, "last_fed_portions": 2}, u - 1000, "esphome")
        self.store.ingest("heater", {"last_fed_at": u - 900, "last_fed_portions": 2}, u - 900, "esphome")
        self.store.ingest("heater", {"last_fed_at": u - 800}, u - 800, "esphome")
        self.store.ingest("heater", {"last_fed_portions": 2}, u - 780, "esphome")
        self.store.flush(force=True)
        out = self.feeds()["feeds"]
        self.assertEqual(out, [[int(u - 1000), 2], [int(u - 900), 2], [int(u - 800), 2]])
        self.assertNotIn(None, [p for _at, p in out])

    def test_an_unknown_feed_through_the_op_is_unknown(self):
        u = self.until
        self.put("last_fed_at", [(u - 1000, u - 1000), (u - 500, u - 500)])
        self.put("last_fed_portions", [(u - 1000, 2)])
        self.assertEqual(self.feeds()["feeds"], [[int(u - 1000), 2], [int(u - 500), None]])

    def test_a_feed_just_past_until_keeps_its_portions_from_an_earlier_unknown_feed(self):
        """r4 M1 through the op: the feeds are read to the end of the pairing window too."""
        u = self.until
        self.put("last_fed_at", [(u - 20, u - 20), (u + 10, u + 10)])
        self.put("last_fed_portions", [(u + 15, 3)])
        self.assertEqual(self.feeds()["feeds"], [[int(u - 20), None]])

    def test_one_budget_for_both_streams_pushed_into_sql(self):
        from appliance_history import store

        u = self.until
        self.put("last_fed_at", [(u - 3000, u - 3000), (u - 2000, u - 2000), (u - 1000, u - 1000)])
        self.put("last_fed_portions", [(u - 3000, 1), (u - 2000 + 5, 2), (u - 1000 + 5, 3)])
        asked, real = [], store.iter_series

        def spy(*a, **kw):
            asked.append((a[1], kw.get("limit")))
            return real(*a, **kw)

        with mock.patch.object(history, "ROW_CAP", 5), mock.patch.object(store, "iter_series", spy):
            out = self.feeds()
        self.assertEqual(asked, [("last_fed_at", 6), ("last_fed_portions", 3)])
        self.assertTrue(out["truncated"])
        # 2 portions rows fit (the newest two): the feed whose window the cut reaches is dropped, not unknown.
        self.assertEqual(out["from"], u - 2000 + 5)
        self.assertEqual(out["feeds"], [[int(u - 1000), 3]])

    def test_the_limit_is_in_the_sql(self):
        from django.db import connections
        from django.test.utils import CaptureQueriesContext

        from appliance_history import store

        u = self.until
        self.put("setpoint", [(u - 10 * i, float(i)) for i in range(5)])
        start, end = (datetime.fromtimestamp(x, tz=dt_tz.utc) for x in (u - 100, u))
        with CaptureQueriesContext(connections["history"]) as q:
            got = list(store.iter_series("heater", "setpoint", start, end, newest_first=True, limit=2))
        self.assertEqual([v for _t, v in got], [0.0, 1.0])
        sql = " ".join(x["sql"] for x in q.captured_queries).upper()
        if sql:  # a server-side cursor's statement is logged on Postgres
            self.assertIn("LIMIT", sql)


class IdentityTests(HistoryOpBase):
    """r2 M5: the rows were read by key; the answer is for the appliance that was authorised, or nothing."""

    SENSITIVE = "pet_feeder/1"

    def setUp(self):
        super().setUp()
        import dataclasses

        from appliances.control import access

        real = access._contract

        def contract(a):
            c = real(a)
            if c is not None and c.id == self.SENSITIVE:
                return dataclasses.replace(c, sensitivity="sensitive")
            return c

        patcher = mock.patch.object(access, "_contract", contract)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.put("online", [(self.until - 100, True)])

    def during_read(self, change):
        from appliance_history import store

        real, done = store.iter_series, []

        def spy(*a, **kw):
            if not done:
                done.append(1)
                change()
            return real(*a, **kw)

        return mock.patch.object(store, "iter_series", spy)

    def replace(self):
        from appliances.models import Appliance

        # The old row leaves the key (as a finished removal does) and a new appliance takes it.
        Appliance.objects.filter(pk=self.heater.pk).update(key="heater-gone", remove_requested_at=timezone.now())
        Appliance.objects.create(key="heater", type=self.SENSITIVE, name="Feeder")

    def grant(self, *perms):
        from broker.models import AppInstall

        AppInstall.objects.filter(pk=self.app.pk).update(granted_permissions=list(perms),
                                                          requested_permissions=list(perms))

    def test_a_denied_replacement_under_a_reused_key_answers_not_found(self):
        self.grant("appliances.read:*", "appliances.history:*")  # the wildcard never covers the replacement
        with self.during_read(self.replace):
            self.assertEqual(self.error("history", self.ask("online"))[1]["code"], "not_found")
        self.assertEqual(self.error("history", self.ask("online"))[1]["code"], "not_found")

    def test_a_named_grant_still_never_answers_for_the_other_appliance(self):
        """Even when the replacement is readable on its own, rows read for the old one are not its answer."""
        self.grant(HISTORY, f"appliances.history:{self.SENSITIVE}")
        with self.during_read(self.replace):
            self.assertEqual(self.error("history", self.ask("online"))[1]["code"], "not_found")
        self.assertEqual(self.ok("history", self.ask("online"))["key"], "heater")  # asked again: its own

    def test_a_retype_to_a_contract_the_wildcard_doesnt_cover_answers_not_found(self):
        from appliances.models import Appliance

        self.grant("appliances.history:*")
        with self.during_read(lambda: Appliance.objects.filter(pk=self.heater.pk).update(type=self.SENSITIVE)):
            self.assertEqual(self.error("history", self.ask("online"))[1]["code"], "not_found")

    def test_a_revocation_during_the_read_answers_not_found(self):
        with self.during_read(lambda: self.grant(READ)):
            self.assertEqual(self.error("history", self.ask("online"))[1]["code"], "not_found")
        self.grant(READ, HISTORY, CONTROL)
        self.assertEqual(self.ok("history", self.ask("online"))["points"], [[self.until - 100, True]])
