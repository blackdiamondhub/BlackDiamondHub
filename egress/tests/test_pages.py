"""The Talks to card, the Apps-list marker, Looks fine / Undo, the MCP switch and the waker jobs."""
import re
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from broker import catalog, jobs as broker_jobs, services
from broker.models import AppInstall
from broker.tests.base import reset_broker
from broker.tests.test_supervisor import SUPERVISOR, CatalogTestCase, SupervisorMixin, catalog_data, version
from egress import baseline, ingest, jobs, notices, report
from egress.models import (
    NEW, REVIEWED, EgressCount, EgressDomain, EgressHost, EgressMismatchClear, EgressNotice, EgressState,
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

    def test_unsupported_app_manager(self):
        with gateway(answer=None) as fetch:
            fetch.side_effect = lambda: None
            self.assertEqual(self.card()["state"], "unsupported")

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
        self.assertFalse(EgressCount.objects.filter(scope__startswith="app:").exists())

    def test_dns_verdict_moves_the_notice(self):
        with gateway(answer=info(dns_isolation={"state": "ok", "effective": "leak", "layers": {"x": "leak"}})):
            self.assertEqual(jobs.check_dns(), "leak")
        self.assertTrue(EgressNotice.objects.filter(kind="dns_leak", acked_at__isnull=True).exists())
        with gateway(answer=info(dns_isolation={"state": "ok", "effective": "ok"})):
            self.assertEqual(jobs.check_dns(), "ok")
        self.assertFalse(EgressNotice.objects.filter(kind="dns_leak", acked_at__isnull=True).exists())
        with gateway(answer=info(dns_isolation={"effective": "weird"})):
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

    def test_uninstall_with_delete_data_purges(self):
        reset_broker()
        self.addCleanup(reset_broker)
        ingest.ingest(envelope([row()]))
        with patch("egress.jobs.purge_app") as purge, \
                patch("broker.supervisor.delete_app", return_value={"deleted": True, "purged_data": True}):
            services._uninstall("weather", None, True)
            services._uninstall("weather", None, False)
        purge.assert_called_once_with("weather")


class McpSwitchTests(McpTestCase):
    def test_read_and_switch(self):
        payload, is_error = self.tool("connection_reports", token=self.admin_token)
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["reporting"], "on")
        payload, is_error = self.tool("connection_reports", {"set": "off"}, token=self.admin_token)
        self.assertFalse(is_error, payload)
        st = EgressState.get()
        self.assertEqual((st.reporting, st.reporting_by), (False, "(mcp)"))
        payload, _ = self.tool("connection_reports", {"set": "on"}, token=self.admin_token)
        self.assertEqual(payload["reporting"], "on")

    def test_read_token_cannot_switch(self):
        resp = self.call(__import__("hub_mcp.tests.base", fromlist=["rpc"]).rpc(
            "tools/call", {"name": "connection_reports", "arguments": {"set": "off"}}))
        self.assertTrue(EgressState.get().reporting)
        self.assertIn(resp.status, (200, 403))
