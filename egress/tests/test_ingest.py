"""Storing reports: dedupe, attribution, the caps, gaps, baseline status and notices."""
from datetime import timedelta
from unittest import mock

from django.db.models import Sum
from django.test import TestCase
from django.utils import timezone

from egress import baseline, ingest, notices, schema
from egress import names as N
from egress.models import (
    CATALOG, GAP_DROPPED, GAP_FOLDED, GAP_LOST, GAP_OVERFLOW, GAP_REJECTED, GAP_RESTART, GAP_SPILL, MISMATCH, NEW,
    NEW_DOMAIN, REVIEWED, UNSEEDED, EgressCount,
    EgressDomain, EgressHost, EgressMismatchClear, EgressNotice, EgressPushBatch, EgressState, GatewayGap,
    GatewayReport,
)

from .base import DIGEST, envelope, row

UTC = timezone.get_fixed_timezone(0)


def utc():
    return mock.patch("hub.quiet_hours.site_tz", return_value=UTC)


class SchemaTests(TestCase):
    def ok(self, env):
        schema.envelope(env, env["sealed_at"])

    def bad(self, env, what):
        with self.assertRaises(schema.Invalid) as cm:
            schema.envelope(env, env["sealed_at"])
        self.assertIn(what, str(cm.exception))

    def test_a_normal_chunk(self):
        self.ok(envelope([row(), row(host="203.0.113.9", sni="")]))

    def test_heartbeat(self):
        self.ok(envelope([]))

    def test_unknown_keys_and_types(self):
        self.bad(envelope([row(extra=1)]), "row keys")
        self.bad(envelope([], extra=1), "envelope keys")
        self.bad(envelope([row(conns="3")]), "row conns")
        self.bad(envelope([row(conns=True)]), "row conns")
        self.bad(envelope([row(port=70000)]), "row port")
        self.bad(envelope([row(kind="udp")]), "row kind")
        self.bad(envelope([row(outcome="maybe")]), "row outcome")
        self.bad(envelope([], boot="xyz"), "boot")

    def test_names_must_be_canonical(self):
        self.bad(envelope([row(host="API.example.net")]), "row host")
        self.bad(envelope([row(host="bad host")]), "row host")
        self.bad(envelope([row(app="Weather")]), "row app")
        self.ok(envelope([row(host=N.OTHER, sni=N.OTHER, port=0)]))
        self.ok(envelope([row(host=N.INVALID, sni=N.NONE, outcome="bad_request", port=80, addrs=[],
                              up=0, down=0)]))
        self.ok(envelope([row(app="(unmapped)", install="", version="", digest="")]))

    def test_port_zero_only_where_intended(self):
        self.bad(envelope([row(port=0)]), "row port")  # a real name with port 0
        self.ok(envelope([row(host=N.OTHER, sni=N.OTHER, port=0)]))

    def test_throttled_rows_are_counts_only(self):
        self.ok(envelope([row(kind="proxy", host=N.OTHER, sni=N.OTHER, port=0, outcome="throttled", addrs=[],
                              up=0, down=0)]))
        self.bad(envelope([row(kind="proxy", host="api.example.net", outcome="throttled", addrs=[], up=0,
                               down=0)]), "row throttled")

    def test_digest_and_install_shapes(self):
        self.bad(envelope([row(digest="sha256:short")]), "row digest")
        self.ok(envelope([row(digest="")]))
        self.bad(envelope([row(install="XYZ")]), "row install")

    def test_times(self):
        env = envelope([row()])
        env["rows"][0]["last"] = env["rows"][0]["first"] - 1
        self.bad(env, "row first/last")
        # An hour out of the 8-day window is well formed: ingest drops that row alone.
        old = envelope()["sealed_at"] - schema.ROW_PAST - 7200
        self.ok(envelope([row(hour=old // 3600, first=old, last=old + 5)]))

    def test_every_s2_row_shape(self):
        # The shapes the gateway really sends (bdh-supervisor gateway.py).
        self.ok(envelope([row(host=N.INVALID, sni="", port=0, kind="http", outcome="bad_request", addrs=[],
                              up=0, down=0)]))
        self.ok(envelope([row(host=N.INVALID, sni="", port=0, kind="connect", outcome="refused_none", addrs=[],
                              up=0, down=0)]))
        self.ok(envelope([row(kind="proxy", host=N.OTHER, sni=N.OTHER, port=0, outcome="throttled", addrs=[],
                              up=0, down=0)]))
        self.ok(envelope([row()], spill={}))  # a later chunk of the same seal
        self.bad(envelope([row()], spill={"conns": 1}), "spill")

    def test_wrong_types_are_invalid_not_errors(self):
        for field in ("app", "install", "version", "digest", "kind", "outcome", "host", "sni"):
            for value in (7, None, ["weather"], {"a": 1}):
                with self.subTest(field=field, value=value):
                    self.bad(envelope([row(**{field: value})]), "row")
        self.bad(envelope([], boot=7), "boot")
        self.bad(envelope([], rev=["x"]), "rev")

    def test_throttled_rows_carry_nothing_else(self):
        base = dict(kind="proxy", host=N.OTHER, sni=N.OTHER, port=0, outcome="throttled", addrs=[], up=0, down=0)
        for over in ({"addrs": ["93.184.215.14"]}, {"up": 1}, {"down": 1}, {"port": 443}, {"kind": "connect"},
                     {"sni": "api.example.net"}, {"mismatch": True}, {"ech": True}):
            with self.subTest(over=over):
                self.bad(envelope([row(**{**base, **over})]), "row")

    def test_too_many_rows(self):
        self.bad(envelope([row()] * (schema.MAX_ROWS + 1)), "rows")


class IngestTests(TestCase):
    def setUp(self):
        p = utc()
        p.start()
        self.addCleanup(p.stop)

    def test_rows_land_with_their_domain(self):
        result = ingest.ingest(envelope([row(host="api.openweathermap.org", sni="api.openweathermap.org")], seq=7))
        self.assertEqual(result, {"ack": 7})
        h = EgressHost.objects.get()
        self.assertEqual((h.domain, h.conns, h.up, h.down, h.digest), ("openweathermap.org", 3, 2100, 48000, DIGEST))
        self.assertEqual(EgressDomain.objects.get().status, UNSEEDED)

    def test_same_key_merges(self):
        ingest.ingest(envelope([row(addrs=["93.184.215.14"])]))
        ingest.ingest(envelope([row(addrs=["93.184.215.15"])]))
        h = EgressHost.objects.get()
        self.assertEqual(h.conns, 6)
        self.assertEqual(h.addrs, ["93.184.215.14", "93.184.215.15"])

    def test_duplicate(self):
        env = envelope([row()])
        ingest.ingest(env)
        with self.assertRaises(ingest.Duplicate):
            ingest.ingest(env)
        self.assertEqual(EgressHost.objects.get().conns, 3)
        self.assertEqual(GatewayReport.objects.count(), 1)

    def test_versions_and_digests_stay_apart(self):
        ingest.ingest(envelope([row(), row(version="1.1.0", digest="sha256:" + "e" * 64)]))
        self.assertEqual(EgressHost.objects.count(), 2)
        self.assertEqual(EgressDomain.objects.count(), 1)

    def test_app_cap_folds_into_other(self):
        with mock.patch.object(ingest, "APP_KEYS", 4), mock.patch.object(ingest, "APP_FOLD_ROOM", 1):
            ingest.ingest(envelope([row(host=f"h{i}.example{i}.net", sni=f"h{i}.example{i}.net") for i in range(5)]))
        hosts = list(EgressHost.objects.values_list("host", flat=True))
        self.assertEqual(len(hosts), 4)  # three named, then one (other)
        other = EgressHost.objects.get(host=N.OTHER)
        self.assertEqual((other.conns, other.port, other.domain), (6, 0, N.OTHER))
        # Folded hosts never get a domain status or a notice.
        self.assertEqual(EgressDomain.objects.count(), 3)

    def test_fallback_rows_count_against_the_same_caps(self):
        # The hard cap counts every row: (other) rows use the room the named rows leave.
        outcomes = ("ok", "connect_failed", "unresolved", "blocked_port")
        with mock.patch.object(ingest, "APP_KEYS", 2), mock.patch.object(ingest, "APP_FOLD_ROOM", 2):
            ingest.ingest(envelope([row(host=f"h{i}.example.net", sni=f"h{i}.example.net", outcome=o, conns=1)
                                    for i, o in enumerate(outcomes)]))
        self.assertEqual(EgressHost.objects.count(), 2)  # never more rows than APP_KEYS
        self.assertEqual(set(EgressHost.objects.values_list("host", flat=True)), {N.OTHER})
        self.assertEqual(EgressCount.objects.get(scope="app:weather").keys, 2)
        self.assertEqual(GatewayGap.objects.get(kind=GAP_FOLDED, app_id="weather").conns, 2)
        self.assertEqual(GatewayGap.objects.get(kind=GAP_DROPPED, app_id="weather").conns, 2)
        with mock.patch.object(ingest, "HUB_KEYS", 2), mock.patch.object(ingest, "HUB_FOLD_ROOM", 2):
            ingest.ingest(envelope([row(host=N.OTHER, sni=N.OTHER, port=0, app="frame", outcome="unresolved")]))
        self.assertFalse(EgressHost.objects.filter(app_id="frame").exists())
        self.assertEqual(GatewayGap.objects.get(kind=GAP_DROPPED, app_id="frame").conns, 3)
        self.assertEqual(EgressCount.objects.get(scope="app:frame").keys, 0)  # given back
        self.assertFalse(EgressDomain.objects.exists())
        self.assertFalse(EgressNotice.objects.exists())

    def test_app_cap_is_hard_across_named_and_other(self):
        with mock.patch.object(ingest, "APP_KEYS", 5), mock.patch.object(ingest, "APP_FOLD_ROOM", 2):
            ingest.ingest(envelope([row(host=f"h{i}.example{i}.net", sni=f"h{i}.example{i}.net",
                                        version=f"1.0.{i % 4}", conns=1) for i in range(40)]))
        n = EgressHost.objects.filter(app_id="weather").count()
        self.assertEqual(n, 5)
        self.assertEqual(EgressHost.objects.exclude(host=N.OTHER).count(), 3)  # named stop at 5 - 2
        self.assertEqual(EgressCount.objects.get(scope="app:weather").keys, n)
        total = (EgressHost.objects.aggregate(n=Sum("conns"))["n"]
                 + GatewayGap.objects.filter(kind=GAP_DROPPED).aggregate(n=Sum("conns"))["n"])
        self.assertEqual(total, 40)  # nothing vanished: stored, folded or counted as dropped

    def test_negative_control_below_the_cap_nothing_folds(self):
        ingest.ingest(envelope([row(host=f"h{i}.example{i}.net", sni=f"h{i}.example{i}.net") for i in range(5)]))
        self.assertFalse(EgressHost.objects.filter(host=N.OTHER).exists())
        self.assertFalse(GatewayGap.objects.exists())

    def test_sentinel_rows_are_capped_and_raise_nothing(self):
        with mock.patch.object(ingest, "APP_KEYS", 3), mock.patch.object(ingest, "APP_FOLD_ROOM", 2):
            ingest.ingest(envelope([row(host=N.INVALID, sni="", port=0, kind="http", outcome="bad_request",
                                        addrs=[], up=0, down=0, version=f"1.0.{i}") for i in range(3)]))
        self.assertEqual(EgressHost.objects.filter(host=N.INVALID).count(), 1)
        # Each build has its own (other) row.
        self.assertEqual(EgressHost.objects.filter(host=N.OTHER).count(), 2)
        self.assertFalse(EgressNotice.objects.exists())

    def test_a_stale_row_costs_only_itself(self):
        now = envelope()["sealed_at"]
        old_hour = (now - schema.ROW_PAST - 7200) // 3600
        ingest.ingest(envelope([row(hour=old_hour, first=now - 9 * 86400, last=now - 9 * 86400 + 5, conns=4),
                                row(host="fresh.example.org", sni="fresh.example.org")]))
        self.assertEqual(list(EgressHost.objects.values_list("host", flat=True)), ["fresh.example.org"])
        gap = GatewayGap.objects.get(kind=GAP_LOST)
        self.assertEqual(gap.conns, 4)
        self.assertGreaterEqual(gap.start, timezone.now() - timedelta(seconds=schema.ROW_PAST + 60))

    def test_lost_times_are_clamped(self):
        now = envelope()["sealed_at"]
        ingest.ingest(envelope([], lost=[{"from": 0, "to": now + 10 ** 6, "rows": 1, "conns": 2}]))
        gap = GatewayGap.objects.get(kind=GAP_LOST)
        self.assertGreaterEqual(gap.start, timezone.now() - timedelta(seconds=schema.ROW_PAST + 60))
        self.assertLessEqual(gap.end, timezone.now() + timedelta(seconds=60))

    def test_spill_only_on_the_first_chunk(self):
        ingest.ingest(envelope([], seq=101, spill={"conns": 5, "up": 1, "down": 2}))
        ingest.ingest(envelope([row()], seq=102, spill={}))
        self.assertEqual(GatewayGap.objects.get(kind=GAP_SPILL).conns, 5)
        self.assertFalse(GatewayGap.objects.filter(kind=GAP_OVERFLOW).exists())
        self.assertEqual(EgressHost.objects.count(), 1)

    def test_rows_from_before_a_purge_are_dropped(self):
        from egress.models import EgressPurge

        now = envelope()["sealed_at"]
        EgressPurge.objects.create(app_id="weather", purged_at=ingest._at(now - 10), done=True)
        # Negative control: a purge only asked for (uninstall not confirmed) drops nothing.
        EgressPurge.objects.create(app_id="frame", purged_at=None, requested=ingest._at(now - 10), done=False)
        ingest.ingest(envelope([row(app="frame", first=now - 60, last=now - 30)]))
        self.assertEqual(EgressHost.objects.filter(app_id="frame").count(), 1)
        EgressHost.objects.all().delete()
        ingest.ingest(envelope([row(first=now - 60, last=now - 30),
                                row(host="after.example.org", sni="after.example.org", first=now - 5, last=now)]))
        self.assertEqual(list(EgressHost.objects.values_list("host", flat=True)), ["after.example.org"])

    def test_a_name_that_led_to_a_local_address_is_flagged(self):
        from egress.models import LOCAL_NAME

        ingest.ingest(envelope([row(host="nas.example.net", sni="", outcome="private_addr", addrs=[], up=0,
                                    down=0),
                                row(host="10.0.0.5", sni="", outcome="private_addr", addrs=[], up=0, down=0)]))
        n = EgressNotice.objects.get()
        self.assertEqual((n.kind, n.host, n.pushable), (LOCAL_NAME, "nas.example.net", False))  # no baseline yet
        ingest.ingest(envelope([row(host="nas.example.net", sni="", outcome="private_addr", addrs=[], up=0,
                                    down=0)]))
        self.assertEqual(EgressNotice.objects.count(), 1)  # once per app and name

    def test_hub_cap(self):
        with mock.patch.object(ingest, "HUB_KEYS", 2), mock.patch.object(ingest, "HUB_FOLD_ROOM", 1):
            ingest.ingest(envelope([row(host="a.example.net", sni="a.example.net"),
                                    row(host="b.example.org", sni="b.example.org", app="frame")]))
        self.assertEqual(EgressHost.objects.exclude(host=N.OTHER).count(), 1)
        self.assertEqual(EgressHost.objects.filter(host=N.OTHER).count(), 1)
        # The named key the hub couldn't take was given back; frame holds only its (other) row.
        self.assertEqual(EgressCount.objects.get(scope="app:frame").keys, 1)
        self.assertEqual(EgressCount.objects.get(scope="hub").keys, 2)

    def test_domain_cap(self):
        with mock.patch.object(ingest, "APP_DOMAINS", 1):
            ingest.ingest(envelope([row(host="a.example.net", sni="a.example.net"),
                                    row(host="b.example.org", sni="b.example.org")]))
        self.assertEqual(EgressHost.objects.count(), 2)
        self.assertEqual(EgressDomain.objects.count(), 1)

    def test_reports_off_stores_nothing_and_pauses(self):
        EgressState.objects.update_or_create(pk=1, defaults={"reporting": False})
        env = envelope([row()])
        self.assertEqual(ingest.ingest(env), {"ack": env["seq"], "pause": ingest.PAUSE})
        self.assertFalse(EgressHost.objects.exists())
        self.assertEqual(GatewayReport.objects.get().rows, 0)  # the heartbeat still counts

    def test_gaps(self):
        now = envelope()["sealed_at"]
        ingest.ingest(envelope([], boot="1" * 32))
        ingest.ingest(envelope([], boot="2" * 32, lost=[{"from": now - 600, "to": now - 300, "rows": 4, "conns": 9}],
                               overflow=2, spill={"conns": 5, "up": 10, "down": 20}))
        kinds = sorted(GatewayGap.objects.values_list("kind", flat=True))
        self.assertEqual(kinds, sorted([GAP_LOST, GAP_OVERFLOW, GAP_RESTART, GAP_SPILL]))
        # Spill and overflow are different things: never added together.
        self.assertEqual(GatewayGap.objects.get(kind=GAP_OVERFLOW).conns, 2)
        self.assertEqual(GatewayGap.objects.get(kind=GAP_SPILL).conns, 5)
        self.assertEqual(GatewayGap.objects.get(kind=GAP_LOST).conns, 9)

    def test_sentinel_apps_record_no_domains(self):
        ingest.ingest(envelope([row(app="(unmapped)", install="", version="", digest="")]))
        self.assertEqual(EgressHost.objects.count(), 1)
        self.assertFalse(EgressDomain.objects.exists())

    def test_refusals_count_but_raise_nothing(self):
        ingest.ingest(envelope([row(outcome="refused_none", addrs=[], up=0, down=0)]))
        self.assertEqual(EgressHost.objects.get().outcome, "refused_none")
        self.assertFalse(EgressDomain.objects.exists())
        self.assertFalse(EgressNotice.objects.exists())

    def test_nothing_logged_names(self):
        with self.assertLogs("egress", level="DEBUG") as cm:
            import logging
            logging.getLogger("egress").debug("probe")
            ingest.ingest(envelope([row(host="secret-name.example.net", sni="other.example.org", mismatch=True)]))
        self.assertFalse(any("example" in line for line in cm.output))


class BaselineTests(TestCase):
    def setUp(self):
        p = utc()
        p.start()
        self.addCleanup(p.stop)

    def test_parse_groups_like_the_hub(self):
        parsed = baseline.parse({"v": 1, "apps": {"weather": {"domains": ["API.OpenWeatherMap.org",
                                                                            "tenant.github.io"]}}})
        self.assertEqual(parsed, {"weather": frozenset({"openweathermap.org", "tenant.github.io"})})
        for bad in ({"v": 2, "apps": {}}, {"v": 1, "apps": {"Weather": {"domains": []}}},
                    {"v": 1, "apps": {"weather": {"domains": ["bad host"]}}}, {"v": 1, "apps": []}):
            with self.assertRaises(ValueError):
                baseline.parse(bad)

    def test_seeded_app_new_domain_raises_a_pushable_notice(self):
        baseline.apply({"weather": frozenset({"openweathermap.org"})})
        ingest.ingest(envelope([row(host="api.openweathermap.org", sni="api.openweathermap.org"),
                                row(host="tracker.example.net", sni="tracker.example.net")]))
        st = dict(EgressDomain.objects.values_list("domain", "status"))
        self.assertEqual(st, {"openweathermap.org": CATALOG, "example.net": NEW})
        n = EgressNotice.objects.get()
        self.assertEqual((n.kind, n.domain, n.pushable), (NEW_DOMAIN, "example.net", True))
        self.assertTrue(EgressPushBatch.objects.filter(state="gathering").exists())

    def test_unseeded_app_never_notifies_new_domains(self):
        ingest.ingest(envelope([row(host="tracker.example.net", sni="tracker.example.net")]))
        self.assertEqual(EgressDomain.objects.get().status, UNSEEDED)
        self.assertFalse(EgressNotice.objects.exists())

    def test_seeding_later_settles_without_pushing(self):
        ingest.ingest(envelope([row(host="api.openweathermap.org", sni="api.openweathermap.org"),
                                row(host="tracker.example.net", sni="tracker.example.net")]))
        baseline.apply({"weather": frozenset({"openweathermap.org"})})
        st = dict(EgressDomain.objects.values_list("domain", "status"))
        self.assertEqual(st, {"openweathermap.org": CATALOG, "example.net": NEW})
        n = EgressNotice.objects.get()
        self.assertFalse(n.pushable)
        self.assertTrue(EgressDomain.objects.get(domain="example.net").from_seed)
        self.assertFalse(EgressPushBatch.objects.exists())

    def test_a_listed_new_domain_becomes_catalog_and_settles(self):
        baseline.apply({"weather": frozenset({"openweathermap.org"})})
        ingest.ingest(envelope([row(host="tracker.example.net", sni="tracker.example.net")]))
        baseline.apply({"weather": frozenset({"openweathermap.org", "example.net"})})
        self.assertEqual(EgressDomain.objects.get().status, CATALOG)
        self.assertIsNotNone(EgressNotice.objects.get().acked_at)

    def test_refresh_keeps_the_last_copy_on_a_bad_file(self):
        import httpx

        good = b'{"v": 1, "apps": {"weather": {"domains": ["openweathermap.org"]}}}'
        answers = [httpx.Response(200, content=good, headers={"etag": "e1"}), httpx.Response(304),
                   httpx.Response(200, content=b"{nope"), httpx.Response(404)]
        seen = []

        def handler(request):
            seen.append(request.headers.get("if-none-match"))
            return answers.pop(0)

        with mock.patch.object(baseline, "transport", httpx.MockTransport(handler)), \
                mock.patch.object(baseline, "url", return_value="https://catalog.test/egress-baseline.json"):
            now = timezone.now()
            self.assertEqual(baseline.refresh(now=now), "updated")
            self.assertEqual(baseline.refresh(now=now), "fresh")  # within the hour: no fetch
            self.assertEqual(baseline.refresh(force=True, now=now), "unchanged")
            self.assertEqual(baseline.refresh(force=True, now=now), "failed")
            self.assertEqual(baseline.refresh(now=now + timedelta(hours=2)), "failed")
        self.assertEqual(seen, [None, "e1", "e1", "e1"])
        self.assertEqual(baseline.current(), {"weather": frozenset({"openweathermap.org"})})


class MismatchTests(TestCase):
    def setUp(self):
        p = utc()
        p.start()
        self.addCleanup(p.stop)

    def mismatch(self, **over):
        return row(**{"host": "api.example.net", "sni": "cdn.other.org", "mismatch": True, **over})

    def test_raised_once_even_without_a_baseline_but_not_pushed(self):
        ingest.ingest(envelope([self.mismatch()]))
        ingest.ingest(envelope([self.mismatch()]))
        n = EgressNotice.objects.get(kind=MISMATCH)
        self.assertEqual((n.host, n.sni, n.domain, n.pushable), ("api.example.net", "cdn.other.org", "example.net",
                                                                 False))

    def test_seeded_mismatch_is_pushable(self):
        baseline.apply({"weather": frozenset({"example.net"})})
        ingest.ingest(envelope([self.mismatch()]))
        self.assertTrue(EgressNotice.objects.get(kind=MISMATCH).pushable)

    def test_looks_fine_clears_the_pair_for_good_and_undo_restores(self):
        baseline.apply({"weather": frozenset({"example.net"})})
        ingest.ingest(envelope([self.mismatch()]))
        token = notices.looks_fine("weather", "example.net", mock.Mock(first_name="Stefan"))
        self.assertTrue(token)
        self.assertTrue(EgressMismatchClear.objects.exists())
        self.assertEqual(EgressDomain.objects.get().status, REVIEWED)
        ingest.ingest(envelope([self.mismatch()]))
        self.assertEqual(EgressNotice.objects.filter(acked_at__isnull=True).count(), 0)
        self.assertTrue(notices.undo("weather", token))
        self.assertFalse(EgressMismatchClear.objects.exists())
        self.assertEqual(EgressDomain.objects.get().status, CATALOG)
        self.assertEqual(EgressNotice.objects.filter(acked_at__isnull=True).count(), 1)

    def test_undo_refuses_another_app_and_expired_tokens(self):
        ingest.ingest(envelope([self.mismatch()]))
        token = notices.looks_fine("weather", "example.net", None)
        self.assertFalse(notices.undo("frame", token))
        with mock.patch("django.core.signing.time.time", return_value=__import__("time").time() + 601):
            self.assertFalse(notices.undo("weather", token))
        self.assertFalse(notices.undo("weather", "garbage"))

    def test_looks_fine_with_nothing_to_clear(self):
        self.assertIsNone(notices.looks_fine("weather", "example.net", None))

    def test_notices_per_day_cap(self):
        with mock.patch.object(notices, "NOTICES_DAY", 3), mock.patch.object(notices, "MAX_OPEN", 100):
            for i in range(6):
                notices.raise_new_domain("weather", f"d{i}.example", pushable=False)
        self.assertEqual(EgressNotice.objects.count(), 3)
        self.assertEqual(sum(EgressNotice.objects.values_list("count", flat=True)), 6)

    def test_undo_is_one_use_and_fenced_to_its_own_review(self):
        baseline.apply({"weather": frozenset({"example.net"})})
        ingest.ingest(envelope([self.mismatch()]))
        token = notices.looks_fine("weather", "example.net", mock.Mock(first_name="Stefan"))
        # Someone acts again on the same domain after the first press.
        ingest.ingest(envelope([self.mismatch(host="www.example.net", sni="cdn.third.org")]))
        later = notices.looks_fine("weather", "example.net", mock.Mock(first_name="Ana"))
        self.assertTrue(later)
        self.assertFalse(notices.undo("weather", token))  # overtaken: the later review stands, whole
        self.assertEqual(EgressMismatchClear.objects.count(), 2)
        self.assertTrue(notices.undo("weather", later))  # only its own pair reopens
        self.assertEqual(list(EgressMismatchClear.objects.values_list("host", flat=True)), ["api.example.net"])
        self.assertFalse(notices.undo("weather", later))  # one use
        self.assertTrue(notices.undo("weather", token))  # no longer overtaken
        self.assertEqual(EgressMismatchClear.objects.count(), 0)

    def test_open_notices_cap(self):
        with mock.patch.object(notices, "MAX_OPEN", 2):
            for i in range(4):
                notices.raise_new_domain("weather", f"d{i}.example", pushable=False)
        self.assertEqual(EgressNotice.objects.count(), 2)
        self.assertEqual(EgressNotice.objects.order_by("-pk").first().count, 3)


class PrivatePeerTests(TestCase):
    """A row says where the gateway connected. It never connects to a private
    or non-public address, so a row that says it did is refused (R5)."""

    def setUp(self):
        p = utc()
        p.start()
        self.addCleanup(p.stop)

    def test_successful_row_with_a_private_peer_is_refused(self):
        for addr in ("10.0.0.5", "192.168.1.20", "127.0.0.1", "169.254.1.1", "::ffff:10.0.0.1", "fd00::1",
                     "100.64.0.1", "224.0.0.1", "203.0.113.7", "not-an-address"):
            with self.subTest(addr=addr):
                GatewayGap.objects.all().delete()
                with self.assertLogs("egress.ingest", "WARNING") as cm:
                    ingest.ingest(envelope([row(host="nas.example.net", sni="nas.example.net", addrs=[addr])]))
                self.assertFalse(EgressHost.objects.exists())
                self.assertFalse(EgressNotice.objects.exists())
                self.assertEqual(GatewayGap.objects.get(kind=GAP_REJECTED).conns, 3)
                self.assertNotIn("nas", " ".join(cm.output))
                self.assertNotIn(addr, " ".join(cm.output))

    def test_negative_control_public_peer_is_stored(self):
        ingest.ingest(envelope([row(host="api.example.net", sni="api.example.net", addrs=["93.184.215.14"])]))
        self.assertEqual(EgressHost.objects.get().addrs, ["93.184.215.14"])
        self.assertFalse(GatewayGap.objects.filter(kind=GAP_REJECTED).exists())

    def test_a_local_name_refusal_keeps_no_address(self):
        ingest.ingest(envelope([row(host="nas.example.net", sni="", outcome="private_addr", addrs=["10.0.0.5"],
                                    up=0, down=0)]))
        h = EgressHost.objects.get()
        self.assertEqual((h.outcome, h.addrs), ("private_addr", []))
        self.assertEqual(EgressNotice.objects.get().host, "nas.example.net")

    def test_an_app_supplied_literal_is_listed_not_flagged(self):
        ingest.ingest(envelope([row(host="10.0.0.5", sni="", outcome="private_addr", addrs=[], up=0, down=0)]))
        self.assertEqual(EgressHost.objects.get().host, "10.0.0.5")
        self.assertFalse(EgressNotice.objects.exists())

    def test_one_bad_row_costs_only_itself(self):
        ingest.ingest(envelope([row(host="nas.example.net", sni="nas.example.net", addrs=["10.0.0.5"]),
                                row(host="api.example.net", sni="api.example.net")]))
        self.assertEqual(list(EgressHost.objects.values_list("host", flat=True)), ["api.example.net"])


class LocalNamePushTests(TestCase):
    def setUp(self):
        p = utc()
        p.start()
        self.addCleanup(p.stop)

    def test_pushable_once_the_app_has_a_baseline(self):
        from egress.models import LOCAL_NAME

        with mock.patch.object(baseline, "current", return_value={"weather": {"example.net"}}):
            ingest.ingest(envelope([row(host="nas.example.net", sni="", outcome="private_addr", addrs=[], up=0,
                                        down=0)]))
        n = EgressNotice.objects.get(kind=LOCAL_NAME)
        self.assertTrue(n.pushable)
        self.assertTrue(EgressPushBatch.objects.exists())
