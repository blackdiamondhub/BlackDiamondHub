"""The Talks to card, the Apps-list marker, Looks fine / Undo, the reports switch, the MCP report and
the waker jobs."""
import re
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import DatabaseError
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from broker import catalog, jobs as broker_jobs, services, supervisor
from broker.models import AppInstall
from broker.tests.base import reset_broker
from broker.tests.test_supervisor import SUPERVISOR, CatalogTestCase, SupervisorMixin, catalog_data, version
from egress import baseline, ingest, jobs, notices, report
from egress.models import (
    NEW, REVIEWED, EgressCount, EgressDomain, EgressHost, EgressMismatchClear, EgressNotice, EgressPurge,
    EgressState,
    GatewayReport,
)
from hub_mcp.tests.base import McpTestCase

from .base import TIMES, WORDS, envelope, gateway, info, row

FRAGMENTS = (r'<section class="hst-card" id="talks-to".*?</section>',
             r'<div id="tt-check-slot">(?:<div[^>]*>.*?</div>)?</div>',
             r'<span class="ap-check">.*?</span>',
             r'<div class="hst-note warn" role="status" id="ap-dns-note">.*?</div>')


def visible_text(html):
    html = re.sub(r"<(script|style)\b.*?</\1>", " ", html, flags=re.S | re.I)
    html = re.sub(r"<[^>]+>", " ", html)
    return re.sub(r"\s+", " ", html)


def utc():
    return patch("hub.quiet_hours.site_tz", return_value=timezone.get_fixed_timezone(0))


class CardMixin(SupervisorMixin, CatalogTestCase):
    """Hello installed through the store, with the app manager's gateway answering (also used by the browser tests)."""
    network = "outbound"

    def setUp(self):
        super().setUp()
        reset_broker()
        self.addCleanup(reset_broker)
        cache.clear()
        self.addCleanup(cache.clear)
        for target, value in (("broker.remote.fetch_manifest", None),
                              ("hub_settings.apps_views.ha_config.instances",
                               [{"id": "ha", "name": "Home Assistant", "site": "", "default": True}])):
            p = patch(target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        for p in (patch.object(services, "sleep", lambda s: None), utc()):
            p.start()
            self.addCleanup(p.stop)
        broker_jobs.inline = True
        self.addCleanup(setattr, broker_jobs, "inline", False)
        broker_jobs.clear()
        self.addCleanup(broker_jobs.clear)
        self.admin = get_user_model().objects.create_user("stefan", password="pw", is_staff=True,
                                                          first_name="Stefan")
        self.client.force_login(self.admin)
        self.served = catalog_data(version(permissions=["alerts"], network=self.network))
        catalog.refresh(force=True)
        self.client.post(reverse("hub_settings_store_app", args=["hello"]), {"perm": ["alerts"]})
        self.assertTrue(AppInstall.objects.filter(app_id="hello").exists())
        gw = gateway()
        gw.__enter__()
        self.addCleanup(gw.__exit__, None, None, None)

    def report(self, *rows):
        return ingest.ingest(envelope([row(app="hello", **r) for r in rows]))

    def manage(self, query=""):
        return self.client.get(reverse("hub_settings_app_manage", args=["hello"]) + query)

    def card(self, **kw):
        return report.card("hello", "Hello", self.network, **kw)


@override_settings(**SUPERVISOR)
class CardTestCase(CardMixin, TestCase):
    pass

    def assertPlain(self, response):
        """The connection report's own text (its card, notes and markers) uses the spec's words."""
        html = response.content.decode()
        parts = [m for pattern in FRAGMENTS for m in re.findall(pattern, html, flags=re.S)]
        text = visible_text(" ".join(parts))
        self.assertEqual([m[0] for m in WORDS.findall(text)], [], "UI wording (spec section 1)")
        self.assertEqual(TIMES.findall(text), [], "times follow rule 16")
        return text


class CardTests(CardTestCase):
    def test_empty(self):
        self.report()  # a heartbeat: reports are working
        page = self.manage()
        self.assertContains(page, 'id="talks-to"')
        self.assertContains(page, "Talks to")
        self.assertEqual(page.context["talks"]["state"], "outbound")
        self.assertPlain(page)

    def test_rows_group_by_domain_with_names(self):
        self.report({"host": "api.openweathermap.org", "sni": "api.openweathermap.org"},
                    {"host": "tile.openweathermap.org", "sni": "tile.openweathermap.org", "down": 2_400_000},
                    {"host": "203.0.113.9", "sni": ""})
        c = self.card()
        rows = {r["key"]: r for r in c["rows"]}
        self.assertEqual(set(rows), {"openweathermap.org", "203.0.113.9"})
        ow = rows["openweathermap.org"]
        self.assertEqual(sorted(ow["names"]), ["api.openweathermap.org", "tile.openweathermap.org"])
        self.assertEqual(ow["facts"], ["6 connections", "Sent 4.2 KB", "Received 2.4 MB"])
        self.assertTrue(rows["203.0.113.9"]["ip"])
        page = self.manage()
        self.assertContains(page, "openweathermap.org")
        self.assertContains(page, "Received 2.4 MB")
        self.assertPlain(page)

    def test_new_and_mismatch_badges_lead(self):
        baseline.apply({"hello": frozenset({"openweathermap.org", "example.org"})})
        self.report({"host": "api.openweathermap.org", "sni": "api.openweathermap.org"},
                    {"host": "tracker.example.net", "sni": "tracker.example.net"},
                    {"host": "cdn.example.org", "sni": "other.example.com", "mismatch": True})
        c = self.card()
        self.assertEqual({r["badge"] for r in c["rows"][:2]}, {"new", "mismatch"})
        self.assertEqual(c["rows"][2]["badge"], "")
        self.assertEqual(c["check"], 2)
        page = self.manage()
        self.assertContains(page, "tt-check-slot")
        self.assertPlain(page)
        apps = self.client.get(reverse("hub_settings_apps"))
        self.assertContains(apps, "Check what it talks to")
        self.assertContains(apps, "?show=talks-to#talks-to")

    def test_one_new_domain_note(self):
        baseline.apply({"hello": frozenset({"openweathermap.org"})})
        self.report({"host": "tracker.example.net", "sni": "tracker.example.net"})
        self.assertIn("Hello contacted example.net for the first time", self.card()["check_note"])

    def test_refusals_and_slowed_down(self):
        self.report({"host": "blocked.example.net", "sni": "", "outcome": "unresolved", "addrs": [], "up": 0,
                     "down": 0},
                    {"kind": "proxy", "host": "(other)", "sni": "(other)", "port": 0, "outcome": "throttled",
                     "addrs": [], "up": 0, "down": 0, "conns": 12})
        c = self.card()
        self.assertEqual(c["rows"], [])
        self.assertEqual(len(c["didnt"]), 1)
        self.assertEqual(c["didnt"][0]["times"], "3 times")
        self.assertEqual(c["slowed"], "12 times")
        page = self.manage()
        self.assertContains(page, "slowed down 12 times")
        self.assertNotContains(page, "(other)")
        self.assertPlain(page)

    def test_the_unlisted_line_matches_where_the_connections_went(self):
        """UX 4.6: counted under Other -> the Other line; counted in no row -> "may be a little low".
        Neither names a cause (the hub being offline is one of several)."""
        other_line = "They're counted under Other (not itemised)."
        low_line = "so the totals above may be a little low."
        # Negative control: nothing unlisted, and a throttled (other) count isn't a listing gap.
        self.report({"kind": "proxy", "host": "(other)", "sni": "(other)", "port": 0, "outcome": "throttled",
                     "addrs": [], "up": 0, "down": 0, "conns": 2})
        c = self.card()
        self.assertEqual((c["unlisted_other"], c["unlisted_low"]), (False, False))
        page = self.manage()
        self.assertNotContains(page, other_line)
        self.assertNotContains(page, low_line)
        # Gateway spill: totals only, no row anywhere.
        ingest.ingest(envelope([], overflow=4, spill={"conns": 4, "up": 10, "down": 20}))
        c = self.card()
        self.assertEqual((c["unlisted_other"], c["unlisted_low"]), (False, True))
        page = self.manage()
        self.assertContains(page, low_line)
        self.assertNotContains(page, other_line)
        self.assertNotIn("offline", self.assertPlain(page))
        # An (other) row the card shows: its own line as well.
        self.report({"host": "(other)", "sni": "(other)", "port": 0, "addrs": []})
        c = self.card()
        self.assertEqual((c["unlisted_other"], c["unlisted_low"]), (True, True))
        page = self.manage()
        self.assertContains(page, other_line)
        self.assertNotIn("offline", self.assertPlain(page))

    def test_an_overflow_that_landed_in_other_says_other_only(self):
        self.report({"host": "(other)", "sni": "(other)", "port": 0, "addrs": []})
        ingest.ingest(envelope([], overflow=3))
        c = self.card()
        self.assertEqual((c["unlisted_other"], c["unlisted_low"]), (True, False))
        # Negative control: the same overflow with no (other) row anywhere went nowhere the card shows.
        EgressHost.objects.filter(host="(other)").delete()
        self.assertEqual((self.card()["unlisted_other"], self.card()["unlisted_low"]), (False, True))

    def test_more_than_a_page(self):
        self.report(*({"host": f"h.d{i}.example", "sni": f"h.d{i}.example"} for i in range(25)))
        c = self.card()
        self.assertEqual((len(c["rows"]), c["more"], c["total"]), (report.PAGE, 5, 25))
        self.assertEqual(len(self.card(show_all=True)["rows"]), 25)

    def test_ranges(self):
        self.report({"hour": (int(timezone.now().timestamp()) - 6 * 86400) // 3600,
                     "first": int(timezone.now().timestamp()) - 6 * 86400,
                     "last": int(timezone.now().timestamp()) - 6 * 86400 + 10})
        self.assertEqual(len(self.card(days=7)["rows"]), 1)
        old = EgressHost.objects.get()
        EgressHost.objects.filter(pk=old.pk).update(day=old.day - timedelta(days=20))
        self.assertEqual(len(self.card(days=7)["rows"]), 0)
        self.assertEqual(len(self.card(days=30)["rows"]), 1)
        self.assertEqual(self.card(days=12)["range"], report.DEFAULT_RANGE)

    def test_stale_and_off(self):
        self.report()
        GatewayReport.objects.update(received=timezone.now() - timedelta(minutes=20))
        self.assertTrue(self.card()["stale"])
        EgressState.objects.filter(pk=1).update(reporting=False)
        c = self.card()
        self.assertFalse(c["stale"])
        self.assertFalse(c["reporting"])
        page = self.manage()
        self.assertContains(page, "Connection reports are turned off on this hub")
        self.assertPlain(page)

    def test_unsupported_only_when_the_app_manager_says_so(self):
        from broker import supervisor

        with gateway(error=supervisor.NotFound("no /gateway")):
            self.assertEqual(self.card()["state"], "unsupported")
            self.assertContains(self.manage(), "listed on this hub yet.")
        for error in (supervisor.SupervisorUnavailable("asleep"), supervisor.SupervisorNoReply("slow"),
                      supervisor.Invalid("odd")):
            with self.subTest(error=type(error).__name__), gateway(error=error):
                self.assertEqual(self.card()["state"], "unavailable")
                self.assertContains(self.manage(), "listed right now.")
        with gateway() as fetch:
            fetch.side_effect = lambda: None  # an answer that isn't a gateway description
            self.assertEqual(self.card()["state"], "unavailable")
        with gateway():
            self.assertEqual(self.card()["state"], "outbound")

    def test_the_card_uses_the_network_the_app_runs_with(self):
        record = AppInstall.objects.get(app_id="hello")
        for net, approved, allow_lan, want in (("", "outbound", False, "outbound"),
                                               ("", "lan", False, "outbound"),
                                               ("", "lan", True, "lan"),
                                               ("none", "outbound", False, "none"),
                                               ("lan", "outbound", False, "lan")):
            with self.subTest(net=net, approved=approved, allow_lan=allow_lan):
                record.network, record.approved_network, record.allow_lan = net, approved, allow_lan
                record.manifest = {**(record.manifest or {}), "network": "lan"}
                record.save(update_fields=["network", "approved_network", "allow_lan", "manifest"])
                self.assertEqual(report.effective_network(record), want)
                self.assertEqual(self.manage().context["talks"]["network"], want)

    def _queries(self, **kw):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as q:
            out = self.card(**kw)
        return len(q.captured_queries), out

    def test_reads_are_bounded(self):
        # The same number of queries for 5 domains or 105: rows are grouped
        # in the database, never all loaded into Python.
        self.report(*({"host": f"h{j}.d{i}.example", "sni": f"h{j}.d{i}.example"} for i in range(5)
                      for j in range(2)))
        few, _ = self._queries()
        self.report(*({"host": f"h{j}.e{i}.example", "sni": f"h{j}.e{i}.example"} for i in range(100)
                      for j in range(2)))
        many, c = self._queries()
        self.assertEqual(many, few)
        self.assertEqual((len(c["rows"]), c["total"]), (report.PAGE, 105))
        every, c = self._queries(show_all=True)
        self.assertEqual(every, few)
        self.assertEqual(len(c["rows"]), 105)
        with patch.object(report, "DOMAINS_MAX", 50):
            c = self.card(show_all=True)
        self.assertEqual((len(c["rows"]), c["more"], c["capped"]), (50, 55, True))

    def test_names_are_capped_per_domain(self):
        now = int(timezone.now().timestamp())
        self.report(*({"host": f"n{i:02d}.bigcdn.net", "sni": f"n{i:02d}.bigcdn.net", "first": now - 200,
                       "last": now - 100 + i} for i in range(60)))
        r = self.card()["rows"][0]
        self.assertEqual(len(r["names"]), report.NAMES_SHOWN)
        self.assertEqual((len(r["rest"]), r["more"], r["hidden"]), (47, 47, 10))
        page = self.manage().content.decode()
        self.assertIn('aria-label="Show 47 more names for bigcdn.net"', page)
        self.assertIn('data-open-label="Show fewer names for bigcdn.net"', page)
        self.assertIn(">+ 47 more</button>", page)

    def test_times_use_the_hub_zone(self):
        from zoneinfo import ZoneInfo

        when = timezone.now().replace(month=12, day=6, hour=19, minute=40, second=0, microsecond=0)
        for tz, note, clock in ((ZoneInfo("America/Los_Angeles"), "Times are PST (UTC-8).", "11:40 AM"),
                                (ZoneInfo("Etc/GMT+7"), "Times are UTC-7.", "12:40 PM"),
                                (ZoneInfo("America/Phoenix"), "Times are MST (UTC-7).", "12:40 PM")):
            with self.subTest(tz=str(tz)):
                self.assertEqual(report.tz_note(when, tz), note)
                self.assertEqual(report.when(when, when, tz), "Today, " + clock)
                self.assertEqual(report.when(when - timedelta(days=1), when, tz), "Yesterday, " + clock)
                self.assertEqual(report.since_when(when - timedelta(days=1), when, tz), "Yesterday, " + clock)
                self.assertEqual(report.since_when(when, when, tz), clock)

    def test_word_scan_on_every_state(self):
        baseline.apply({"hello": frozenset({"openweathermap.org"})})
        self.report({"host": "tracker.example.net", "sni": "tracker.example.net"},
                    {"host": "cdn.example.org", "sni": "other.example.com", "mismatch": True, "ech": True},
                    {"host": "x.example.io", "sni": "", "outcome": "private_addr", "addrs": [], "up": 0, "down": 0})
        notices.looks_fine("hello", "example.net", self.admin)
        for query in ("", "?range=7", "?range=90&all=1"):
            self.assertIn("Talks to", self.assertPlain(self.manage(query)))
        apps = self.assertPlain(self.client.get(reverse("hub_settings_apps")))
        self.assertIn("Check what it talks to", apps)
        notices.dns_changed("leak")
        self.assertIn("internet name lookups", self.assertPlain(self.client.get(reverse("hub_settings_apps"))))

    def test_no_emoji_glyphs(self):
        # The wall screens and the test browser have no emoji font, so an emoji
        # draws as an empty box. Icons come from Font Awesome.
        from pathlib import Path
        emoji = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF]")
        for path in (Path(__file__).resolve().parents[1] / "templates").rglob("*.html"):
            self.assertIsNone(emoji.search(path.read_text("utf-8")), path.name)


class LanCardTests(CardTestCase):
    network = "lan"

    def test_lan_says_not_visible(self):
        self.report({"host": "api.example.net", "sni": "api.example.net"})
        c = self.card()
        self.assertEqual(c["state"], "lan")
        self.assertEqual(c["rows"], [])
        page = self.manage()
        self.assertContains(page, "the hub can't list them")
        self.assertPlain(page)


class NoneCardTests(CardTestCase):
    network = "none"

    def test_blocked_attempts_count_without_notices(self):
        self.report({"host": "api.example.net", "sni": "", "outcome": "refused_none", "addrs": [], "up": 0,
                     "down": 0})
        c = self.card()
        self.assertEqual(c["state"], "none")
        self.assertEqual(len(c["didnt"]), 1)
        self.assertFalse(EgressNotice.objects.exists())
        self.assertPlain(self.manage())


class ActionTests(CardTestCase):
    def setUp(self):
        super().setUp()
        baseline.apply({"hello": frozenset({"openweathermap.org"})})
        self.report({"host": "tracker.example.net", "sni": "tracker.example.net"})

    def fine(self, domain="example.net", json=True):
        headers = {"HTTP_ACCEPT": "application/json"} if json else {}
        return self.client.post(reverse("hub_settings_app_egress_fine", args=["hello"]), {"domain": domain},
                                **headers)

    def test_looks_fine_json_and_undo(self):
        resp = self.fine()
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertTrue(body["ok"])
        dom = EgressDomain.objects.get()
        self.assertEqual((dom.status, dom.reviewed_by), (REVIEWED, "Stefan"))
        self.assertIn("Marked fine by Stefan", self.card()["rows"][0]["reviewed"])
        self.assertNotContains(self.client.get(reverse("hub_settings_apps")), "Check what it talks to")
        resp = self.client.post(reverse("hub_settings_app_egress_undo", args=["hello"]), {"undo": body["undo"]},
                                HTTP_ACCEPT="application/json")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(EgressDomain.objects.get().status, NEW)

    def test_form_post_redirects_to_the_card(self):
        resp = self.fine(json=False)
        self.assertRedirects(resp, reverse("hub_settings_app_manage", args=["hello"]) + "?show=talks-to#talks-to",
                             fetch_redirect_response=False)

    def test_nothing_to_clear_is_not_saved(self):
        resp = self.fine("nothing.example")
        self.assertEqual(resp.status_code, 409)
        self.assertIn("Not saved", resp.json()["message"])

    def test_bad_undo(self):
        resp = self.client.post(reverse("hub_settings_app_egress_undo", args=["hello"]), {"undo": "nope"},
                                HTTP_ACCEPT="application/json")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["message"], "Too late to undo. Marked fine stays; it shows on the card.")

    def test_admin_only_and_post_only(self):
        self.assertEqual(self.client.get(reverse("hub_settings_app_egress_fine", args=["hello"])).status_code, 405)
        guest = get_user_model().objects.create_user("guest", password="pw")
        self.client.force_login(guest)
        self.assertNotEqual(self.fine().status_code, 200)
        self.assertEqual(EgressDomain.objects.get().status, NEW)

    def test_unknown_app(self):
        resp = self.client.post(reverse("hub_settings_app_egress_fine", args=["nope"]), {"domain": "example.net"},
                                HTTP_ACCEPT="application/json")
        self.assertEqual(resp.status_code, 404)


class JobTests(TestCase):
    def setUp(self):
        p = utc()
        p.start()
        self.addCleanup(p.stop)

    def test_prune_keeps_90_days(self):
        ingest.ingest(envelope([row(), row(host="old.example.org", sni="old.example.org")]))
        old = EgressHost.objects.get(host="old.example.org")
        EgressHost.objects.filter(pk=old.pk).update(day=old.day - timedelta(days=91))
        GatewayReport.objects.update(received=timezone.now() - timedelta(days=8))
        EgressDomain.objects.filter(domain="example.org").update(last_seen=timezone.now() - timedelta(days=91))
        done = jobs.prune()
        self.assertEqual(done["hosts"], 1)
        self.assertEqual(done["reports"], 1)
        self.assertEqual(list(EgressHost.objects.values_list("host", flat=True)), ["api.example.net"])
        self.assertEqual(list(EgressDomain.objects.values_list("domain", flat=True)), ["example.net"])
        self.assertEqual(EgressCount.objects.get(scope="domains:weather").keys, 1)

    def test_purge_app_keeps_decisions(self):
        ingest.ingest(envelope([row(), row(host="a.example.org", sni="b.example.com", mismatch=True)]))
        notices.looks_fine("weather", "example.net", None)
        notices.looks_fine("weather", "example.org", None)
        jobs.purge_app("weather")
        self.assertFalse(EgressHost.objects.exists())
        self.assertFalse(EgressNotice.objects.exists())
        self.assertEqual(set(EgressDomain.objects.values_list("status", flat=True)), {REVIEWED})
        self.assertTrue(EgressMismatchClear.objects.exists())
        # The day's key counters are left alone: a purge never makes room for more rows that day.
        self.assertEqual(EgressCount.objects.get(scope="app:weather").keys, 2)

    def test_dns_verdict_reads_state_only(self):
        # The S2 shape: ``state`` is the verdict; ``effective`` lists the
        # layers apps run with, and ``layers`` are diagnostics.
        def iso(state, layers):
            return info(dns_isolation={"state": state, "detail": "", "effective": ["hardened"],
                                       "layers": layers, "subjects": ["none"], "checked": 1, "seconds": 2})

        with gateway(answer=iso("leak", {"hardened": "leak", "docker": "ok"})):
            self.assertEqual(jobs.check_dns(), "leak")
        self.assertTrue(EgressNotice.objects.filter(kind="dns_leak", acked_at__isnull=True).exists())
        # A diagnostic layer leaking doesn't decide it: apps don't run with it.
        with gateway(answer=iso("ok", {"hardened": "ok", "docker": "leak"})):
            self.assertEqual(jobs.check_dns(), "ok")
        self.assertFalse(EgressNotice.objects.filter(kind="dns_leak", acked_at__isnull=True).exists())
        for odd in ({"effective": "leak"}, {"state": "weird"}, {"state": ["leak"]}, "leak", None):
            with self.subTest(odd=odd), gateway(answer=info(dns_isolation=odd)):
                self.assertEqual(jobs.check_dns(), "unknown")
        self.assertEqual(jobs.dns_verdict(None), "unknown")

    def test_no_answer_keeps_the_last_state(self):
        EgressState.objects.update_or_create(pk=1, defaults={"dns_state": "leak"})
        with gateway() as fetch:
            fetch.side_effect = lambda: None
            self.assertIsNone(jobs.check_dns())
        self.assertEqual(EgressState.get().dns_state, "leak")

    def test_tick_runs_every_step_even_when_one_fails(self):
        with patch.object(jobs, "check_dns", side_effect=RuntimeError("x")), \
                patch.object(baseline, "refresh", return_value="fresh"), \
                patch("egress.push.tick", return_value="idle"):
            out = jobs.tick()
        self.assertEqual(out["dns"], "error")
        self.assertEqual((out["baseline"], out["push"]), ("fresh", "idle"))
        self.assertIn("hosts", out["prune"])

    def gone(self):
        """The app manager says it has no such app (the uninstall's evidence)."""
        from broker import supervisor

        def app_not_found(app_id, *args, **kwargs):
            raise supervisor.NotFound("no such app", 404, {"error": "app_not_found", "app": app_id})

        return patch("broker.supervisor.get_app", side_effect=app_not_found)

    def test_uninstall_with_delete_data_purges(self):
        reset_broker()
        self.addCleanup(reset_broker)
        ingest.ingest(envelope([row()]))
        with patch("broker.supervisor.delete_app", return_value={"deleted": True, "purged_data": True}), \
                self.gone():
            services.uninstall("weather", False)
            self.assertTrue(EgressHost.objects.exists())
            result = services.uninstall("weather", True)
        self.assertFalse(EgressHost.objects.exists())
        self.assertTrue(EgressPurge.objects.get(app_id="weather").done)
        self.assertFalse(result["report_pending"])

    def test_uninstall_not_confirmed_gone_purges_nothing_yet(self):
        # The uninstall returned, but the app manager still lists the app (or
        # can't be asked): no confirmation, nothing deleted, the page says pending.
        reset_broker()
        self.addCleanup(reset_broker)
        ingest.ingest(envelope([row()]))
        for answer in ({"return_value": {"id": "weather", "running": False}}, {"side_effect": RuntimeError("down")}):
            with self.subTest(answer=answer), \
                    patch("broker.supervisor.delete_app", return_value={"deleted": True, "purged_data": True}), \
                    patch("broker.supervisor.get_app", **answer):
                result = services.uninstall("weather", True)
                self.assertTrue(result["report_pending"])
                self.assertTrue(EgressHost.objects.exists())
                row_ = EgressPurge.objects.get(app_id="weather")
                self.assertIsNone(row_.purged_at)
                self.assertIsNotNone(row_.requested)
                self.assertEqual(jobs.retry_purges(), 0)  # the waker can't confirm it either
                self.assertTrue(EgressHost.objects.exists())
        with self.gone():
            self.assertEqual(jobs.retry_purges(), 1)  # once it can: confirmed and cleared
        self.assertFalse(EgressHost.objects.exists())

    def test_a_failed_purge_is_retried_and_late_rows_stay_out(self):
        reset_broker()
        self.addCleanup(reset_broker)
        ingest.ingest(envelope([row()]))
        with patch("broker.supervisor.delete_app", return_value={"deleted": True, "purged_data": True}), \
                patch.object(jobs, "_purge_rows", side_effect=DatabaseError("down")), self.gone():
            self.assertTrue(services.uninstall("weather", True)["report_pending"])
        purge = EgressPurge.objects.get(app_id="weather")
        self.assertEqual((purge.done, purge.attempts), (False, 1))
        self.assertTrue(EgressHost.objects.exists())  # not gone yet...
        # ...and a resend from before the delete is dropped all the same.
        ingest.ingest(envelope([row(host="late.example.org", sni="late.example.org")]))
        self.assertFalse(EgressHost.objects.filter(host="late.example.org").exists())
        self.assertEqual(jobs.tick()["purge"], 1)
        self.assertFalse(EgressHost.objects.exists())
        self.assertTrue(EgressPurge.objects.get(app_id="weather").done)
        self.assertFalse(jobs.pending("weather"))
        # Rows after the delete are the app's new life.
        later = int((timezone.now() + timedelta(seconds=2)).timestamp())
        ingest.ingest(envelope([row(host="new.example.org", sni="new.example.org", first=later, last=later)]))
        self.assertTrue(EgressHost.objects.filter(host="new.example.org").exists())
        # The tombstone is kept 90 days, then pruned.
        EgressPurge.objects.update(purged_at=timezone.now() - timedelta(days=89))
        jobs.prune()
        self.assertTrue(EgressPurge.objects.exists())
        EgressPurge.objects.update(purged_at=timezone.now() - timedelta(days=91))
        jobs.prune()
        self.assertFalse(EgressPurge.objects.exists())

    def test_an_uninstall_that_fails_owes_no_delete(self):
        # A definite refusal; an ambiguous failure keeps the request (test_review_r9).
        reset_broker()
        self.addCleanup(reset_broker)
        ingest.ingest(envelope([row()]))
        with patch("broker.supervisor.delete_app", side_effect=supervisor.Conflict("busy", 409)):
            with self.assertRaises(supervisor.Conflict):
                services.uninstall("weather", True)
        self.assertFalse(EgressPurge.objects.exists())
        self.assertTrue(EgressHost.objects.exists())

    def test_a_failed_uninstall_overlapping_the_waker_deletes_nothing(self):
        # The waker ticks while the uninstall runs (lease held), then the uninstall fails.
        from broker.models import AppInstall

        reset_broker()
        self.addCleanup(reset_broker)
        AppInstall.objects.create(app_id="weather", runtime="container", port=9301)
        ingest.ingest(envelope([row()]))
        ticks = []

        def delete_app(app_id, purge_data):
            with patch("broker.leases.busy", return_value=True):
                ticks.append(jobs.retry_purges())
            raise supervisor.Conflict("busy", 409)

        with patch("broker.supervisor.delete_app", side_effect=delete_app), \
                self.gone():
            with self.assertRaises(supervisor.Conflict):
                services.uninstall("weather", True)
            self.assertEqual(ticks, [0])
            self.assertFalse(EgressPurge.objects.exists())  # withdrawn
            self.assertEqual(jobs.retry_purges(), 0)
        self.assertTrue(EgressHost.objects.exists())

    def test_a_request_with_the_app_still_there_waits_until_it_is_gone(self):
        # The uninstall couldn't settle its request: while the app manager still
        # has the app (a delete may be running) nothing is deleted and nothing withdrawn.
        from broker.models import AppInstall

        AppInstall.objects.create(app_id="weather", runtime="container", port=9301)
        ingest.ingest(envelope([row()]))
        jobs.mark_purge("weather")
        with patch("broker.supervisor.get_app", return_value={"id": "weather"}):
            self.assertEqual(jobs.retry_purges(), 0)
        self.assertTrue(jobs.pending("weather"))
        self.assertTrue(EgressHost.objects.exists())
        with self.gone():
            self.assertEqual(jobs.retry_purges(), 1)
        self.assertFalse(EgressHost.objects.exists())

    def test_a_reinstall_before_the_retry_keeps_the_new_rows(self):
        from broker.models import AppInstall

        AppInstall.objects.create(app_id="weather", runtime="container", port=9301)
        old = int((timezone.now() - timedelta(minutes=10)).timestamp())
        ingest.ingest(envelope([row(first=old, last=old + 5)]))
        jobs.mark_purge("weather")  # the uninstall asked, then crashed before confirming
        AppInstall.objects.all().delete()
        AppInstall.objects.create(app_id="weather", runtime="container", port=9301)  # installed again
        later = int((timezone.now() + timedelta(seconds=2)).timestamp())
        ingest.ingest(envelope([row(host="new.example.org", sni="new.example.org", first=later, last=later)]))
        self.assertEqual(jobs.retry_purges(), 1)
        self.assertEqual(list(EgressHost.objects.values_list("host", flat=True)), ["new.example.org"])
        self.assertEqual(EgressDomain.objects.get().domain, "example.org")

    def test_decisions_outlive_the_purge_by_90_days(self):
        ingest.ingest(envelope([row()]))
        notices.looks_fine("weather", "example.net", None)
        EgressDomain.objects.update(last_seen=timezone.now() - timedelta(days=400))  # an old decision
        with self.gone():
            jobs.purge_app("weather")
        purged_at = EgressPurge.objects.get().purged_at
        for age, kept in ((timedelta(days=90) - timedelta(seconds=1), True),
                          (timedelta(days=90) + timedelta(seconds=1), False)):
            with self.subTest(age=age):
                jobs.prune(now=purged_at + age)
                self.assertEqual(EgressDomain.objects.filter(status=REVIEWED).exists(), kept)

    def test_no_tombstone_means_nothing_is_uninstalled(self):
        reset_broker()
        self.addCleanup(reset_broker)
        with patch("egress.jobs.mark_purge", side_effect=DatabaseError("db")), \
                patch("broker.supervisor.delete_app") as delete:
            with self.assertRaises(services.ServiceError):
                services.uninstall("weather", True)
        delete.assert_not_called()


class McpReportTests(McpTestCase):
    def test_read_only_report_under_the_read_scope(self):
        ingest.ingest(envelope([row(app="hello", host="api.openweathermap.org", sni="api.openweathermap.org")]))
        payload, is_error = self.tool("connection_report", {"days": 7})
        self.assertFalse(is_error, payload)
        self.assertEqual((payload["reporting"], payload["days"]), ("on", 7))

    def test_no_switch_over_mcp(self):
        from hub_mcp import registry, tokens

        self.assertIsNone(registry.get("connection_reports"))
        tool = registry.get("connection_report")
        self.assertTrue(tool.read_only)
        self.assertEqual(tool.scope, tokens.SUPPORT_READ)
        self.tool("connection_report", {"set": "off"}, token=self.admin_token)
        self.assertTrue(EgressState.get().reporting)


@override_settings(**SUPERVISOR)
class SwitchTests(CardMixin, TestCase):
    def switch(self, on, json=False):
        headers = {"HTTP_ACCEPT": "application/json"} if json else {}
        return self.client.post(reverse("hub_settings_egress_reporting"), {"on": "1" if on else "0"}, **headers)

    def test_admin_turns_reports_off_and_on_in_settings(self):
        page = self.client.get(reverse("hub_settings_apps"))
        self.assertContains(page, 'id="connection-reports"')
        self.assertContains(page, "List what apps talk to")
        self.assertContains(page, "Each app's page shows the internet names it talks to, under Talks to.</small>")
        resp = self.switch(False)
        self.assertRedirects(resp, reverse("hub_settings_apps") + "#connection-reports",
                             fetch_redirect_response=False)
        st = EgressState.get()
        self.assertEqual((st.reporting, st.reporting_by), (False, "stefan"))
        page = self.client.get(reverse("hub_settings_apps"))
        self.assertContains(page, "Connection reports are off.")
        self.assertContains(page, "Off. Nothing new is listed and there's no phone notice. "
                                  "What's already listed stays for 90 days.</small>")
        self.assertNotContains(page, 'id="ap-reports" checked')
        self.assertEqual(ingest.ingest(envelope([row(app="hello")]))["pause"], ingest.PAUSE)
        self.assertFalse(EgressHost.objects.exists())
        self.assertTrue(self.switch(True, json=True).json()["on"])
        self.assertTrue(EgressState.get().reporting)

    def test_guests_cannot_switch(self):
        guest = get_user_model().objects.create_user("guest", password="pw")
        self.client.force_login(guest)
        self.assertNotEqual(self.switch(False).status_code, 200)
        self.assertTrue(EgressState.get().reporting)
        self.client.force_login(self.admin)
        self.assertNotEqual(self.client.get(reverse("hub_settings_egress_reporting")).status_code, 200)

    def test_the_marks_clear_at_once(self):
        baseline.apply({"hello": frozenset({"openweathermap.org"})})
        self.report({"host": "tracker.example.net", "sni": "tracker.example.net"})
        self.assertContains(self.client.get(reverse("hub_settings_apps")), "Check what it talks to")
        self.switch(False)
        self.assertNotContains(self.client.get(reverse("hub_settings_apps")), "Check what it talks to")


class CheckNoteTests(CardTestCase):
    def setUp(self):
        super().setUp()
        baseline.apply({"hello": frozenset({"openweathermap.org"})})
        self.report({"host": "tracker.example.net", "sni": "tracker.example.net"},
                    {"host": "ads.example.org", "sni": "ads.example.org"})

    def fine(self, domain):
        return self.client.post(reverse("hub_settings_app_egress_fine", args=["hello"]), {"domain": domain},
                                HTTP_ACCEPT="application/json").json()

    def test_the_count_comes_back_with_each_action(self):
        page = self.manage().content.decode()
        self.assertIn("Hello has 2 things to check in Talks to.", page)
        self.assertIn("Check them \u203a</a>", page)
        first = self.fine("example.net")
        self.assertEqual(first["check"], 1)
        self.assertIn("Hello contacted example.org for the first time", first["check_note"])
        self.assertIn("Check it \u203a</a>", self.manage().content.decode())
        last = self.fine("example.org")
        self.assertEqual((last["check"], last["check_note"]), (0, ""))
        self.assertNotIn('id="tt-check"', self.manage().content.decode())
        undone = self.client.post(reverse("hub_settings_app_egress_undo", args=["hello"]), {"undo": last["undo"]},
                                  HTTP_ACCEPT="application/json").json()
        self.assertEqual(undone["check"], 1)
