"""Settings -> Apps: the installed list, the store, installing and managing."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from broker import catalog, jobs, remote, services
from broker.models import AppInstall
from broker.tests.base import reset_broker
from broker.tests.test_supervisor import SUPERVISOR, CatalogTestCase, SupervisorMixin, catalog_data, version

from . import resources, store
from .apps_views import _fits, describe
from .models import AppSetting


def uninstall_form(app_id, **fields):
    """The Manage page's uninstall form as posted: its appliances token (mandatory) plus ``fields``."""
    from appliances import bindings

    record = AppInstall.objects.filter(app_id=app_id).first()
    return {"appliances_token": bindings.uninstall_token(record) if record else "", **fields}


@override_settings(**SUPERVISOR)
class AppsPageTests(SupervisorMixin, CatalogTestCase, TestCase):
    def setUp(self):
        super().setUp()
        reset_broker()
        self.addCleanup(reset_broker)
        patcher = patch.object(services, "sleep", lambda s: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("broker.remote.fetch_manifest", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)
        jobs.inline = True
        self.addCleanup(setattr, jobs, "inline", False)
        jobs.clear()
        self.addCleanup(jobs.clear)
        User = get_user_model()
        self.staff = User.objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(self.staff)
        self.served = catalog_data(version(permissions=["alerts", "speakers"], network="lan"))
        catalog.refresh(force=True)
        patcher = patch("hub_settings.apps_views.ha_config.instances",
                        return_value=[{"id": "ha", "name": "Home Assistant", "site": "", "default": True}])
        self.ha_instances = patcher.start()
        self.addCleanup(patcher.stop)

    def install(self, **kw):
        return self.client.post(reverse("hub_settings_store_app", args=["hello"]), kw)

    def test_staff_only(self):
        self.client.logout()
        for name, args in (("hub_settings_apps", []), ("hub_settings_store", []),
                           ("hub_settings_store_app", ["hello"]), ("hub_settings_app_manage", ["hello"]),
                           ("hub_settings_apps_live", [])):
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 302)
        self.assertEqual(self.client.post(reverse("hub_settings_app_uninstall", args=["hello"])).status_code, 302)

    def test_store_lists_catalog_apps_not_installed(self):
        page = self.client.get(reverse("hub_settings_store"))
        self.assertContains(page, "Hello")
        self.assertContains(page, "local network")
        sheet = self.client.get(reverse("hub_settings_store_app", args=["hello"]))
        self.assertContains(sheet, "Install Hello")
        self.assertContains(sheet, 'value="speakers" checked')
        self.assertContains(sheet, "trusted")
        self.install(perm=["alerts"])
        self.assertEqual(self.client.get(reverse("hub_settings_store")).context["apps"], [])

    def test_beta_badge_only_on_a_beta_hub(self):
        self.served = catalog_data(version("1.1.0b1", channel="beta"), version("1.0.0"))
        catalog.refresh(force=True)
        with self.settings(HUB_CHANNEL="stable"):
            self.assertNotContains(self.client.get(reverse("hub_settings_store")), "ap-pill beta")
            self.assertEqual(self.client.get(reverse("hub_settings_store_app", args=["hello"])).context["version"],
                             "1.0.0")
        with self.settings(HUB_CHANNEL="beta"):
            self.assertContains(self.client.get(reverse("hub_settings_store")), "v1.1.0b1<span class=\"ap-pill beta\">Beta</span>")
            sheet = self.client.get(reverse("hub_settings_store_app", args=["hello"]))
            self.assertContains(sheet, "v1.1.0b1<span class=\"ap-pill beta\">Beta</span>")
            self.install(perm=["alerts"])
            self.assertContains(self.client.get(reverse("hub_settings_apps")), "ap-pill beta")

    def test_install_grants_only_what_the_admin_chose(self):
        response = self.install(perm=["alerts", "not-asked"])
        self.assertRedirects(response, reverse("hub_settings_app_manage", args=["hello"]), fetch_redirect_response=False)
        record = AppInstall.objects.get()
        self.assertTrue(record.enabled)
        self.assertEqual((record.granted_permissions, record.approved_network), (["alerts"], "lan"))
        self.assertEqual(jobs.get("hello")["state"], jobs.DONE)

    def test_store_install_grants_the_local_network_it_shows(self):
        # The sheet lists local network as required; without allow_lan the
        # supervisor quietly runs the app on outbound and it can't reach the LAN.
        self.install(perm=["alerts"])
        self.assertTrue(AppInstall.objects.get().allow_lan)
        self.assertTrue(self.sup.apps["hello"]["allow_lan"])
        AppInstall.objects.all().delete()
        self.sup.apps.clear()
        self.served = catalog_data(version(permissions=["alerts"], network="outbound"))
        catalog.refresh(force=True)
        self.install(perm=["alerts"])
        self.assertFalse(AppInstall.objects.get().allow_lan)
        self.assertFalse(self.sup.apps["hello"]["allow_lan"])

    def test_approved_update_to_local_network_grants_it(self):
        self.served = catalog_data(version(permissions=["alerts"], network="outbound"))
        catalog.refresh(force=True)
        self.install(perm=["alerts"])
        self.served = catalog_data(version("2.0.0", permissions=["alerts"], network="lan"),
                                   version(permissions=["alerts"], network="outbound"))
        catalog.refresh(force=True)
        url = reverse("hub_settings_app_update", args=["hello"])
        self.client.post(url)
        self.assertFalse(AppInstall.objects.get().allow_lan)
        self.client.post(url, {"approve": "1"})
        record = AppInstall.objects.get()
        self.assertEqual((record.version, record.approved_network, record.allow_lan), ("2.0.0", "lan", True))
        self.assertTrue(self.sup.apps["hello"]["allow_lan"])

    def test_approved_update_without_new_network_keeps_lan_off(self):
        self.install(perm=["alerts", "speakers"])
        AppInstall.objects.update(allow_lan=False)  # e.g. installed with app_install --no-allow-lan
        self.widen()
        self.client.post(reverse("hub_settings_app_update", args=["hello"]), {"approve": "1"})
        self.assertFalse(AppInstall.objects.get().allow_lan)

    def test_installed_and_manage_pages(self):
        self.install(perm=["alerts", "speakers"])
        page = self.client.get(reverse("hub_settings_apps"))
        self.assertContains(page, reverse("hub_settings_app_manage", args=["hello"]))
        manage = self.client.get(reverse("hub_settings_app_manage", args=["hello"]))
        self.assertContains(manage, "line1")
        self.assertContains(manage, '<span class="lbl">Uninstall Hello</span>', html=False)
        self.assertContains(manage, 'aria-label="Press and hold to uninstall Hello"')
        self.assertContains(manage, 'data-hold-pending="Uninstalling…"')
        body = manage.content.decode()
        # The data checkbox sits above the button, so nothing is under it to tap by mistake.
        self.assertLess(body.index('name="purge"'), body.index('id="ap-uninstall-btn"'))
        self.assertContains(manage, 'value="speakers" checked')

    def test_manage_uninstall_hold_is_disabled_while_busy(self):
        self.install(perm=["alerts"])
        jobs._jobs["hello"] = {"label": "Restarting", "state": jobs.RUNNING, "error": "", "ended": 0.0, "info": {}}
        manage = self.client.get(reverse("hub_settings_app_manage", args=["hello"]))
        self.assertContains(manage, 'disabled aria-label="Hello is updating"')
        # Short on the button (one line in the compact hold), the full name for screen readers.
        self.assertContains(manage, '<span class="lbl">Updating</span><span class="sub">Try again in a minute.</span>',
                            html=False)

    def test_uninstall_answers_json_for_the_hold(self):
        self.install(perm=["alerts"])
        url = reverse("hub_settings_app_uninstall", args=["hello"])
        with patch("hub_settings.apps_views.jobs.running", return_value=True):
            busy = self.client.post(url, uninstall_form("hello"), HTTP_ACCEPT="application/json")
        self.assertEqual(busy.status_code, 409)
        self.assertEqual(busy.json(), {"ok": False, "error": "Wait for the current job to finish first."})
        with patch.object(services, "uninstall", side_effect=services.ServiceError("supervisor is down")):
            failed = self.client.post(url, uninstall_form("hello"), HTTP_ACCEPT="application/json")
        self.assertEqual(failed.status_code, 502)
        self.assertEqual(failed.json()["error"], "Couldn't uninstall: supervisor is down")
        self.assertTrue(AppInstall.objects.exists())
        done = self.client.post(url, uninstall_form("hello"), HTTP_ACCEPT="application/json")
        self.assertEqual(done.json(), {"ok": True, "purged_data": False, "report_pending": False,
                                       "next": reverse("hub_settings_apps")})
        self.assertFalse(AppInstall.objects.exists())
        self.assertContains(self.client.get(reverse("hub_settings_apps")), "Uninstalled.")

    def test_uninstall_says_when_the_data_it_was_asked_to_delete_stayed(self):
        # "Also delete its data" ticked, the app gone but its data not: that is a partial
        # result, never a plain "Uninstalled."
        url = reverse("hub_settings_app_uninstall", args=["hello"])
        for purged in (True, False):
            with self.subTest(purged=purged):
                self.install(perm=["alerts"])
                AppInstall.objects.filter(app_id="hello").update(manifest={"id": "hello", "name": "Hello"})
                with patch.object(services, "uninstall", side_effect=lambda app_id, purge, eligible, **kw: (
                        AppInstall.objects.filter(app_id=app_id).delete(), {"deleted": app_id, "purged_data": purged})[1]):
                    done = self.client.post(url, uninstall_form("hello", purge="on"), HTTP_ACCEPT="application/json")
                self.assertEqual(done.json()["purged_data"], purged)
                page = self.client.get(reverse("hub_settings_apps"))
                if purged:
                    self.assertContains(page, "Uninstalled.")
                else:
                    self.assertNotContains(page, "Uninstalled.")
                    self.assertContains(page, "Hello was uninstalled, but its data couldn\u2019t be deleted, "
                                              "so it\u2019s still on the hub.")

    def test_apps_page_says_when_data_deletion_is_unconfirmed(self):
        # Uninstalled, but nobody could say whether the data went (the manage page found the app
        # gone after no reply): the Apps page shows the amber banner, escaped, and nothing without it.
        url = reverse("hub_settings_apps")
        page = self.client.get(url, {"data_unconfirmed": "Hello"})
        self.assertContains(page, '<div class="hst-note warn" role="status" id="ap-data-unconfirmed">'
                                  "Hello was uninstalled, but the hub couldn\u2019t confirm its data was deleted.</div>")
        evil = self.client.get(url, {"data_unconfirmed": "<b>x</b>"})
        self.assertNotContains(evil, "<b>x</b>")
        self.assertContains(evil, "&lt;b&gt;x&lt;/b&gt; was uninstalled")
        self.assertNotContains(self.client.get(url), "ap-data-unconfirmed")

    def test_sharing_card_and_receives_line(self):
        from broker.models import ShareGrant

        self.install(perm=["alerts"])
        AppInstall.objects.filter(app_id="hello").update(manifest={
            "id": "hello", "name": "Hello", "shares": [{"name": "events", "type": "text/calendar", "title": "Lodge events"}]})
        AppInstall.objects.create(app_id="cal", runtime=AppInstall.CONTAINER, upstream="http://127.0.0.1:9202",
                                  manifest={"id": "cal", "name": "Calendar", "reads": ["text/calendar"]})
        AppInstall.objects.create(app_id="cams", runtime=AppInstall.CONTAINER, upstream="http://127.0.0.1:9203",
                                  manifest={"id": "cams", "name": "Cameras"})
        manage = self.client.get(reverse("hub_settings_app_manage", args=["hello"]))
        self.assertContains(manage, 'id="sharing"')
        self.assertContains(manage, "Lodge events")
        self.assertContains(manage, "not published yet")
        self.assertContains(manage, "Show all apps")
        self.assertEqual([a["id"] for a in manage.context["sharing"][0]["readers"]], ["cal"])
        self.assertEqual([a["id"] for a in manage.context["sharing"][0]["others"]], ["cams"])
        ShareGrant.objects.create(consumer="cal", provider="hello", name="events")
        self.assertContains(self.client.get(reverse("hub_settings_app_manage", args=["cal"])),
                            "Lodge events (from Hello)")
    def test_installed_page_doesnt_wait_on_the_supervisor(self):
        self.install(perm=["alerts"])
        self.sup.requests.clear()
        page = self.client.get(reverse("hub_settings_apps"))
        self.assertEqual(self.sup.requests, [])
        self.assertContains(page, reverse("hub_settings_apps_live"))
        live = self.client.get(reverse("hub_settings_apps_live")).json()
        self.assertEqual((live["apps"]["hello"]["status"], live["apps"]["hello"]["dot"]), ("Sleeping", "y"))
        self.assertEqual((live["used_mb"], live["budget_mb"] > 0), (0, True))
        self.assertTrue(self.sup.requests)

    def test_permissions_auto_update_and_restart(self):
        self.install(perm=["alerts", "speakers"])
        self.client.post(reverse("hub_settings_app_permissions", args=["hello"]), {"perm": ["speakers"]})
        self.client.post(reverse("hub_settings_app_auto_update", args=["hello"]), {})
        record = AppInstall.objects.get()
        self.assertEqual((record.granted_permissions, record.auto_update), (["speakers"], False))
        self.client.post(reverse("hub_settings_app_restart", args=["hello"]))
        self.assertTrue(any(r.url.path == "/apps/hello/restart" for r in self.sup.requests))

    def widen(self, **kw):
        """Install 1.0.0, then serve a 2.0.0 that also asks for ``media``."""
        self.install(perm=["alerts", "speakers"])
        self.served = catalog_data(version("2.0.0", permissions=["alerts", "speakers", "media"], network="lan",
                                           changelog="Screen alerts", **kw),
                                   version(permissions=["alerts", "speakers"], network="lan"))
        catalog.refresh(force=True)

    def test_update_that_widens_is_reviewed_first(self):
        self.widen()
        page = self.client.get(reverse("hub_settings_apps"))
        self.assertContains(page, "Needs your approval")
        self.assertContains(page, "Asks for: Upload media")
        self.assertNotContains(page, "Update to v2.0.0")
        self.assertNotContains(page, "Update all")
        manage = self.client.get(reverse("hub_settings_app_manage", args=["hello"]))
        self.assertContains(manage, 'id="review"')
        self.assertContains(manage, "Review update to v2.0.0")
        self.assertContains(manage, "Screen alerts")
        self.assertContains(manage, 'Upload media<span class="new">NEW</span>')
        self.assertContains(manage, "stays on v1.0.0")
        url = reverse("hub_settings_app_update", args=["hello"])
        response = self.client.post(url)
        self.assertRedirects(response, reverse("hub_settings_app_manage", args=["hello"]),
                             fetch_redirect_response=False)
        self.assertEqual(AppInstall.objects.get().version, "1.0.0")
        self.client.post(url, {"approve": "1"})
        record = AppInstall.objects.get()
        self.assertEqual(record.version, "2.0.0")
        self.assertIn("media", record.granted_permissions)
        manage = self.client.get(reverse("hub_settings_app_manage", args=["hello"]))
        self.assertNotContains(manage, 'id="review"')
        self.assertContains(manage, "Updated to v2.0.0. Upload media is on.")

    def test_approved_update_nudges_to_settings(self):
        self.widen()
        spec = SimpleNamespace(id="hello", tiles=[], icon="", settings=[])
        with patch("hub_settings.apps_views._spec", return_value=spec), \
                patch("hub_settings.apps_views._label", return_value="Hello"), \
                patch("hub_settings.apps_views._icon", return_value=""), \
                patch("hub_settings.apps_views._settings_url", return_value="/settings/hello/"):
            self.client.post(reverse("hub_settings_app_update", args=["hello"]), {"approve": "1"})
            manage = self.client.get(reverse("hub_settings_app_manage", args=["hello"]))
        self.assertContains(manage, "Check this app's settings")

    def test_review_shows_less_network_access(self):
        self.install(perm=["alerts", "speakers"])
        self.served = catalog_data(version("2.0.0", permissions=["alerts", "speakers", "media"], network="outbound"),
                                   version(permissions=["alerts", "speakers"], network="lan"))
        catalog.refresh(force=True)
        manage = self.client.get(reverse("hub_settings_app_manage", args=["hello"]))
        self.assertContains(manage, 'Internet access only<span class="less">LESS</span>')
        self.assertContains(manage, "no longer needs local network")

    READ = "reads:calendar.upcoming/1"
    WHY = [{"contract": "calendar.upcoming/1", "why": "Shows your trips next to your plans"}]

    def test_store_sheet_leaves_personal_reads_off(self):
        self.served = catalog_data(version(permissions=["alerts", self.READ, "reads:weather.forecast/1"],
                                           reads=self.WHY))
        catalog.refresh(force=True)
        sheet = self.client.get(reverse("hub_settings_store_app", args=["hello"]))
        self.assertContains(sheet, 'value="alerts" checked')
        self.assertContains(sheet, f'value="{self.READ}" aria-label="Read upcoming calendar events"')
        self.assertContains(sheet, "Shows your trips next to your plans")
        self.assertContains(sheet, "No app provides this yet.")
        self.assertContains(sheet, 'value="reads:weather.forecast/1" disabled')
        self.install(perm=["alerts", self.READ, "reads:weather.forecast/1"])
        self.assertEqual(AppInstall.objects.get().granted_permissions, ["alerts", self.READ])

    def test_reads_and_read_by_on_manage_pages(self):
        self.served = catalog_data(version(permissions=["alerts", self.READ], reads=self.WHY))
        catalog.refresh(force=True)
        self.install(perm=["alerts", self.READ])
        AppInstall.objects.create(app_id="hub_calendar", runtime=AppInstall.CONTAINER,
                                  upstream="http://127.0.0.1:9202", manifest={
                                      "id": "hub_calendar", "name": "Calendar", "shares": [{
                                          "name": "calendar-upcoming", "type": "application/json",
                                          "title": "Upcoming", "contract": "calendar.upcoming/1"}]})
        manage = self.client.get(reverse("hub_settings_app_manage", args=["hello"]))
        self.assertContains(manage, "Reads: Upcoming calendar events")
        self.assertContains(manage, "Currently provided by: ")
        provider = self.client.get(reverse("hub_settings_app_manage", args=["hub_calendar"]))
        self.assertContains(provider, "Read by: Hello")
        self.assertContains(provider, "Hello reads upcoming calendar events from this app.")
        self.assertEqual(provider.context["sharing"], [])
        # Revoke posts every other granted permission.
        self.client.post(reverse("hub_settings_app_permissions", args=["hello"]), {"perm": ["alerts"]})
        self.assertEqual(AppInstall.objects.get(app_id="hello").granted_permissions, ["alerts"])
        self.assertNotContains(self.client.get(reverse("hub_settings_app_manage", args=["hub_calendar"])),
                               "Read by:")

    def test_provider_sheet_lists_apps_that_read_from_it(self):
        AppInstall.objects.create(app_id="flights", runtime=AppInstall.CONTAINER, upstream="http://127.0.0.1:9202",
                                  manifest={"id": "flights", "name": "Flights"}, requested_permissions=[self.READ],
                                  granted_permissions=[])
        self.served = catalog_data(version(), app_id="hub_calendar")
        catalog.refresh(force=True)
        sheet = self.client.get(reverse("hub_settings_store_app", args=["hub_calendar"]))
        self.assertContains(sheet, "asked to read this")
        AppInstall.objects.filter(app_id="flights").update(granted_permissions=[self.READ])
        sheet = self.client.get(reverse("hub_settings_store_app", args=["hub_calendar"]))
        self.assertContains(sheet, "will be able to read: upcoming calendar events")

    def test_update_review_leaves_new_personal_read_off_and_declined_stays_declined(self):
        self.install(perm=["alerts", "speakers"])
        self.served = catalog_data(version("2.0.0", permissions=["alerts", "speakers", self.READ], network="lan",
                                           reads=self.WHY),
                                   version(permissions=["alerts", "speakers"], network="lan"))
        catalog.refresh(force=True)
        manage = self.client.get(reverse("hub_settings_app_manage", args=["hello"]))
        self.assertContains(manage, f'value="{self.READ}" aria-label="Read upcoming calendar events"')
        self.client.post(reverse("hub_settings_app_update", args=["hello"]), {"approve": "1"})
        record = AppInstall.objects.get()
        self.assertEqual(record.version, "2.0.0")
        self.assertNotIn(self.READ, record.granted_permissions)
        self.assertEqual(set(record.granted_permissions), {"alerts", "speakers"})
        # The next update doesn't ask again: it stays declined.
        self.served = catalog_data(version("3.0.0", permissions=["alerts", "speakers", self.READ], network="lan"),
                                   version("2.0.0", permissions=["alerts", "speakers", self.READ], network="lan"))
        catalog.refresh(force=True)
        self.assertFalse(services.widened(AppInstall.objects.get(), catalog.app("hello")["versions"][0]))
        self.client.post(reverse("hub_settings_app_update", args=["hello"]))
        record = AppInstall.objects.get()
        self.assertEqual(record.version, "3.0.0")
        self.assertNotIn(self.READ, record.granted_permissions)

    def test_update_review_grants_a_ticked_read(self):
        self.install(perm=["alerts", "speakers"])
        self.served = catalog_data(version("2.0.0", permissions=["alerts", "speakers", self.READ], network="lan"),
                                   version(permissions=["alerts", "speakers"], network="lan"))
        catalog.refresh(force=True)
        self.client.post(reverse("hub_settings_app_update", args=["hello"]), {"approve": "1", "perm": [self.READ]})
        self.assertEqual(set(AppInstall.objects.get().granted_permissions), {"alerts", "speakers", self.READ})

    def test_update_from_the_list(self):
        self.install(perm=["alerts", "speakers"])
        self.served = catalog_data(version("1.1.0", permissions=["alerts", "speakers"], network="lan"))
        catalog.refresh(force=True)
        page = self.client.get(reverse("hub_settings_apps"))
        self.assertContains(page, "Update to v1.1.0")
        self.assertContains(page, "Update all (1)")
        self.assertNotContains(page, "Needs your approval")
        response = self.client.post(reverse("hub_settings_app_update", args=["hello"]), {"next": "apps"})
        self.assertRedirects(response, reverse("hub_settings_apps"), fetch_redirect_response=False)
        self.assertEqual(AppInstall.objects.get().version, "1.1.0")

    def test_update_all_names_apps_waiting_for_approval(self):
        self.widen()
        response = self.client.post(reverse("hub_settings_apps_update_all"), follow=True)
        self.assertContains(response, "Nothing to update without your approval. Hello needs your approval first.")
        self.assertEqual(AppInstall.objects.get().version, "1.0.0")

    def test_update_all(self):
        self.install(perm=["alerts", "speakers"])
        self.served = catalog_data(version("1.1.0", permissions=["alerts", "speakers"], network="lan"))
        catalog.refresh(force=True)
        self.client.post(reverse("hub_settings_apps_update_all"))
        self.assertEqual(AppInstall.objects.get().version, "1.1.0")

    def test_settings_updates_keep_lan_access_and_grants(self):
        self.install(perm=["alerts"])
        for v, url in (("1.1.0", reverse("hub_settings_app_update", args=["hello"])),
                       ("1.2.0", reverse("hub_settings_apps_update_all"))):
            self.served = catalog_data(version(v, permissions=["alerts", "speakers"], network="lan"))
            catalog.refresh(force=True)
            self.client.post(url)
            record = AppInstall.objects.get()
            self.assertEqual((record.version, record.allow_lan, record.granted_permissions, record.approved_network),
                             (v, True, ["alerts"], "lan"))
            self.assertTrue(self.sup.apps["hello"]["allow_lan"])

    def test_updated_badge_and_whats_new(self):
        self.install(perm=["alerts", "speakers"])
        self.assertIsNone(AppInstall.objects.get().version_changed)
        self.assertNotContains(self.client.get(reverse("hub_settings_apps")), ">Updated<")
        self.served = catalog_data(version("1.1.0", permissions=["alerts", "speakers"], network="lan",
                                           changelog="Faster tiles\n\n- fixed the popup"))
        catalog.refresh(force=True)
        self.client.post(reverse("hub_settings_app_update", args=["hello"]))
        page = self.client.get(reverse("hub_settings_apps"))
        self.assertContains(page, ">Updated<")
        self.assertContains(page, "#whats-new")
        manage = self.client.get(reverse("hub_settings_app_manage", args=["hello"]))
        self.assertContains(manage, "What's new in v1.1.0")
        self.assertContains(manage, "Faster tiles<br><br>- fixed the popup")
        AppInstall.objects.update(version_changed=timezone.now() - timedelta(days=8))
        self.assertNotContains(self.client.get(reverse("hub_settings_apps")), ">Updated<")

    def test_uninstall(self):
        self.install(perm=["alerts"])
        response = self.client.post(reverse("hub_settings_app_uninstall", args=["hello"]),
                                    uninstall_form("hello", purge="on"))
        self.assertRedirects(response, reverse("hub_settings_apps"), fetch_redirect_response=False)
        self.assertFalse(AppInstall.objects.exists())
        delete = next(r for r in self.sup.requests if r.method == "DELETE")
        self.assertEqual(delete.url.params["purge_data"], "true")

    def test_manage_page_offers_keep_or_remove_for_its_appliances(self):
        from appliances import bindings

        self.install(perm=["alerts"])
        page = self.client.get(reverse("hub_settings_app_manage", args=["hello"]))
        self.assertContains(page, 'id="ap-uninstall-appl" hidden')
        record = AppInstall.objects.get(app_id="hello")
        with patch("appliances.bindings.serves", return_value=True):  # hello stands in for a connector
            bindings.create_appliance("heater", record, "water_heater/1", "Water heater")
        page = self.client.get(reverse("hub_settings_app_manage", args=["hello"]))
        self.assertNotContains(page, 'id="ap-uninstall-appl" hidden')
        self.assertContains(page, "Its appliances: <span data-appl-names>Water heater</span>")
        self.assertContains(page, "Keep them, with no connector")
        self.assertContains(page, "Remove them and their history")
        self.assertContains(page, f'name="appliances_token" value="{bindings.uninstall_token(record)}"')

    def test_install_blocked_when_memory_budget_is_full(self):
        sheet = self.client.get(reverse("hub_settings_store_app", args=["hello"]))
        self.assertNotContains(sheet, "App memory budget exceeded")
        with override_settings(BDH_APP_MEMORY_BUDGET_MB=50):
            sheet = self.client.get(reverse("hub_settings_store_app", args=["hello"]))
            self.assertContains(sheet, "App memory budget exceeded")
            self.assertContains(sheet, "This app needs 128 MB")
            self.assertContains(sheet, "not the free disk space")
            self.assertContains(sheet, 'type="submit" disabled')
            self.install(perm=["alerts"])
        self.assertFalse(AppInstall.objects.exists())

    @override_settings(BDH_APP_MEMORY_BUDGET_MB=1400)
    def test_resource_summary_separates_actual_ram_allocation_and_disk(self):
        AppInstall.objects.create(app_id="big", runtime="container", memory_mb=1472)
        AppInstall.objects.create(app_id="external", runtime="external", memory_mb=900)
        live = {"big": {"running": True, "memory_bytes": 458 * resources.MB}}
        with patch("hub_settings.apps_views._live_all", return_value=live):
            data = self.client.get(reverse("hub_settings_apps_live")).json()
        allocation = data["resources"]["allocation"]
        self.assertEqual(data["used_mb"], 458)
        self.assertEqual(allocation["allocated_mb"], 1472)
        self.assertEqual((allocation["budget_mb"], allocation["remaining_mb"], allocation["over_mb"]),
                         (1400, 0, 72))
        page = self.client.get(reverse("hub_settings_apps"))
        self.assertContains(page, 'aria-label="Physical RAM usage"')
        self.assertContains(page, 'aria-label="Disk storage usage"')
        self.assertContains(page, 'aria-label="App memory allocated"')
        self.assertNotContains(page, "of 1400 MB app budget")

    @override_settings(BDH_APP_MEMORY_BUDGET_MB=1400)
    def test_budget_is_persistent_and_admission_reads_other_workers_edits(self):
        AppInstall.objects.create(app_id="big", runtime="container", memory_mb=1472)
        ram = {"total_mb": 4096, "available_mb": 3000, "used_mb": 1096}
        self.assertFalse(_fits({"memory_mb": 192}))
        with patch.object(resources, "memory", return_value=ram):
            response = self.client.post(reverse("hub_settings_apps_budget"), {"memory_budget_mb": "2048"})
        self.assertRedirects(response, reverse("hub_settings_apps"), fetch_redirect_response=False)
        saved = AppSetting.objects.get(app_id="hub", key=resources.BUDGET_KEY)
        self.assertEqual((saved.value, saved.updated_by), (2048, self.staff))
        self.assertTrue(_fits({"memory_mb": 192}))
        self.assertEqual(self.client.get(reverse("hub_settings_apps_live")).json()["budget_mb"], 2048)
        # A separate worker can have a warm SDK cache while another saves.
        store.lookup("hub", resources.BUDGET_KEY)
        AppSetting.objects.filter(pk=saved.pk).update(value=1500)
        self.assertEqual(resources.budget_mb(), 1500)
        self.assertFalse(_fits({"memory_mb": 192}))

    def test_invalid_budget_edits_preserve_settings_and_reserve_hub_headroom(self):
        AppInstall.objects.create(app_id="big", runtime="container", memory_mb=1472)
        ram = {"total_mb": 4096, "available_mb": 3000, "used_mb": 1096}
        with patch.object(resources, "memory", return_value=ram):
            for value, error in (("bad", "whole number"), ("2048.5", "whole number"),
                                  ("0", "already allocated"), ("-1", "already allocated"),
                                  ("1471", "already allocated"), ("2731", "maximum app budget")):
                with self.subTest(value=value):
                    page = self.client.post(reverse("hub_settings_apps_budget"),
                                            {"memory_budget_mb": value}, follow=True)
                    self.assertContains(page, error)
                    self.assertFalse(AppSetting.objects.filter(key=resources.BUDGET_KEY).exists())
            allocation = resources.snapshot([])["allocation"]
        self.assertEqual((allocation["reserved_mb"], allocation["maximum_mb"]), (1366, 2730))

    def test_budget_edits_require_admin_post_and_csrf(self):
        from django.test import Client

        url = reverse("hub_settings_apps_budget")
        self.assertEqual(self.client.get(url).status_code, 405)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.staff)
        self.assertEqual(csrf.post(url, {"memory_budget_mb": "2048"}).status_code, 403)
        guest = get_user_model().objects.create_user("guest", password="pw")
        self.client.force_login(guest)
        self.assertEqual(self.client.post(url, {"memory_budget_mb": "2048"}).status_code, 302)
        self.assertFalse(AppSetting.objects.filter(key=resources.BUDGET_KEY).exists())

    def test_unknown_ram_disables_budget_edits_without_hiding_disk_readings(self):
        with patch.object(resources, "memory", return_value=None):
            page = self.client.post(reverse("hub_settings_apps_budget"),
                                    {"memory_budget_mb": "2048"}, follow=True)
            self.assertContains(page, "RAM capacity is unavailable")
            allocation = page.context["resources"]["allocation"]
            self.assertIsNone(allocation["maximum_mb"])
            self.assertIsNotNone(page.context["resources"]["disk"])
        self.assertFalse(AppSetting.objects.filter(key=resources.BUDGET_KEY).exists())

    def test_app_needing_home_assistant_is_blocked_until_it_is_set_up(self):
        self.ha_instances.return_value = []
        self.assertContains(self.client.get(reverse("hub_settings_store")), "needs Home Assistant")
        sheet = self.client.get(reverse("hub_settings_store_app", args=["hello"]))
        self.assertContains(sheet, "Needs Home Assistant")
        self.assertContains(sheet, reverse("hub_settings_ha"))
        self.assertContains(sheet, 'type="submit" disabled')
        self.install(perm=["alerts"])
        self.assertFalse(AppInstall.objects.exists())
        # An app that never touches Home Assistant installs as usual.
        self.served = catalog_data(version(permissions=["alerts"], network="outbound"))
        catalog.refresh(force=True)
        self.assertNotContains(self.client.get(reverse("hub_settings_store")), "needs Home Assistant")
        self.assertNotContains(self.client.get(reverse("hub_settings_store_app", args=["hello"])), "Needs Home Assistant")
        self.install(perm=["alerts"])
        self.assertTrue(AppInstall.objects.exists())

    def test_store_does_not_flag_home_assistant_once_it_is_set_up(self):
        self.assertNotContains(self.client.get(reverse("hub_settings_store")), "needs Home Assistant")
        self.assertNotContains(self.client.get(reverse("hub_settings_store_app", args=["hello"])), "Needs Home Assistant")

    def test_unknown_app_is_404(self):
        self.assertEqual(self.client.get(reverse("hub_settings_store_app", args=["nope"])).status_code, 404)
        self.assertEqual(self.client.get(reverse("hub_settings_app_manage", args=["nope"])).status_code, 404)

    def test_r3_ux4_connector_install_card_says_guests_never_see_it_and_links_nowhere(self):
        import re

        def card():
            html = self.client.get(reverse("hub_settings_store_app", args=["hello"])).content.decode()
            return re.search(r'<section class="hst-card" id="ap-guests">.*?</section>', html, re.S).group(0)

        with patch("hub_settings.apps_views._is_connector", return_value=True):
            got = card()
        self.assertIn("<b>Not shown to guests</b>", got)
        self.assertIn("Connectors have no screens of their own, so guests never see them.", got)
        self.assertNotIn("<a ", got)
        self.assertNotIn("checkbox", got)
        with patch("hub_settings.apps_views._is_connector", return_value=False):
            got = card()
        self.assertIn("Show to guests", got)
        self.assertIn('name="guests"', got)

    def test_describe(self):
        self.assertEqual(describe("ha.read:sensor.*")["detail"], "sensor.*")
        self.assertEqual(describe("events.subscribe:#")["detail"], "everything")
        self.assertEqual(describe("weird")["title"], "weird")


@override_settings(**SUPERVISOR)
class AppNamesOnPagesTests(SupervisorMixin, CatalogTestCase, TestCase):
    """#482/#483: every Settings surface names an app from the catalog (never
    its id) and draws a validated icon with <img>."""

    ICON = ("https://raw.githubusercontent.com/blackdiamondhub/bdh-app-sunpeaks-events/v1.2.0b3/"
            "sunpeaks_events/static/sunpeaks_events/hub/icon.svg")

    def setUp(self):
        super().setUp()
        reset_broker()
        self.addCleanup(reset_broker)
        patcher = patch("broker.remote.fetch_manifest", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)
        User = get_user_model()
        self.client.force_login(User.objects.create_user("staff", password="pw", is_staff=True))
        data = catalog_data(version(), app_id="sunpeaks_events")
        data["apps"]["sunpeaks_events"].update(name="Sun Peaks Events", icon=self.ICON,
                                               repo="blackdiamondhub/bdh-app-sunpeaks-events")
        data["apps"]["rheem_hpwh"] = {"name": "Rheem Water Heater", "description": "",
                                      "repo": "blackdiamondhub/bdh-connector-rheem-hpwh",
                                      "icon": "http://evil.example/icon.svg", "versions": [version()]}
        data["apps"]["unnamed_app"] = {"name": "", "description": "", "repo": "blackdiamondhub/bdh-app-unnamed-app",
                                       "versions": [version()]}
        self.served = data
        catalog.refresh(force=True)

    def test_the_store_before_install(self):
        page = self.client.get(reverse("hub_settings_store"))
        names = [a["name"] for a in page.context["apps"]]
        self.assertEqual(names, ["Rheem Water Heater", "Sun Peaks Events", "Unnamed App"])  # sorted by name
        html = page.content.decode()
        self.assertIn(f'<img src="{self.ICON}" alt="">', html)
        self.assertNotIn("evil.example", html)  # a rejected icon is not drawn
        for app_id in ("sunpeaks_events", "rheem_hpwh"):
            self.assertNotIn(f"<b>{app_id}</b>", html)
        sheet = self.client.get(reverse("hub_settings_store_app", args=["sunpeaks_events"]))
        self.assertContains(sheet, "Sun Peaks Events")
        self.assertNotContains(sheet, "Sunpeaks Events")

    def test_names_are_escaped(self):
        self.served["apps"]["sunpeaks_events"]["name"] = 'Events & <b>"x"</b>'
        catalog.refresh(force=True)
        html = self.client.get(reverse("hub_settings_store")).content.decode()
        self.assertIn("Events &amp; &lt;b&gt;&quot;x&quot;&lt;/b&gt;", html)
        self.assertNotIn('<b>"x"</b>', html)

    def installed(self, app_id, manifest):
        return AppInstall.objects.create(app_id=app_id, version="1.0.0", runtime=AppInstall.CONTAINER, enabled=True,
                                         upstream="http://127.0.0.1:9", manifest=manifest)

    def test_installed_manage_and_guests_use_the_catalog_name(self):
        self.installed("sunpeaks_events", {"id": "sunpeaks_events", "tiles": [
            {"title": "Events", "url": "/sunpeaks_events/", "url_name": "x", "icon": "sunpeaks_events/hub/icon.svg",
             "section": "lodge"}]})
        self.installed("rheem_hpwh", {"id": "rheem_hpwh", "kind": "connector", "tiles": []})
        remote.installs_changed()
        rows = {r["id"]: r for r in self.client.get(reverse("hub_settings_apps")).context["rows"]}
        self.assertEqual(rows["sunpeaks_events"]["label"], "Sun Peaks Events")
        self.assertEqual(rows["rheem_hpwh"]["label"], "Rheem Water Heater")
        self.assertEqual(rows["rheem_hpwh"]["img"], "")  # its catalog icon was rejected; no icon, not the URL
        manage = self.client.get(reverse("hub_settings_app_manage", args=["rheem_hpwh"]))
        self.assertContains(manage, "Rheem Water Heater")
        guests = self.client.get(reverse("hub_settings_guests")).content.decode()
        self.assertIn("Sun Peaks Events", guests)
        self.assertNotIn("Sunpeaks Events", guests)

    def test_guests_skip_hidden_tiles_and_draw_catalog_icons(self):
        # A tile the hub won't show (bad route, unknown section) is passed over for the name and icon;
        # a tile-less install draws its catalog icon; anything else gets the same fallback tile as Installed.
        self.installed("skipper", {"id": "skipper", "tiles": [
            {"title": "Hidden", "url": "//evil.example/", "url_name": "a", "icon": "skipper/bad.svg", "section": "lodge"},
            {"title": "Odd", "url": "/skipper/odd/", "url_name": "b", "icon": "skipper/odd.svg", "section": "nowhere"},
            {"title": "Skipper", "url": "/skipper/", "url_name": "c", "icon": "skipper/good.svg", "section": "lodge"}]})
        self.installed("sunpeaks_events", {"id": "sunpeaks_events", "tiles": []})
        self.installed("unnamed_app", {"id": "unnamed_app", "tiles": []})
        remote.installs_changed()
        html = self.client.get(reverse("hub_settings_guests")).content.decode()
        good = remote.static_url("skipper", "skipper/good.svg")
        self.assertIn(f'<span class="ap-ic"><img src="{good}" alt=""></span><span class="lbl"><b>Skipper</b>',
                      " ".join(html.split()).replace("> <", "><"))
        self.assertNotIn("skipper/bad.svg", html)
        self.assertNotIn("skipper/odd.svg", html)
        self.assertNotIn(">Hidden<", html)
        self.assertIn(f'<span class="ap-ic"><img src="{self.ICON}" alt=""></span>', html)
        self.assertIn('<span class="ap-ic"><i class="fas fa-puzzle-piece" aria-hidden="true"></i></span>', html)
        self.assertNotIn('class="ph"', html)  # no bare glyph: one fallback tile everywhere

    def test_a_tile_with_no_icon_draws_the_catalog_icon_on_installed_and_manage(self):
        # Reviewer: remote._tiles() turns an empty tile icon into the app's static root. That is not an
        # icon, on the spec path (Installed, Manage) as much as the manifest path: the catalog icon (or
        # the neutral fallback tile) is drawn instead of a broken image.
        self.installed("sunpeaks_events", {"id": "sunpeaks_events", "tiles": [
            {"title": "Events", "url": "/sunpeaks_events/", "url_name": "a", "section": "lodge"}]})
        self.installed("unnamed_app", {"id": "unnamed_app", "tiles": [
            {"title": "Unnamed", "url": "/unnamed_app/", "url_name": "a", "icon": "", "section": "lodge"}]})
        remote.installs_changed()
        placeholders = [remote.static_url(a, "") for a in ("sunpeaks_events", "unnamed_app")]
        fallback = '<span class="ap-ic"><i class="fas fa-puzzle-piece" aria-hidden="true"></i></span>'
        page = self.client.get(reverse("hub_settings_apps"))
        rows = {r["id"]: r for r in page.context["rows"]}
        self.assertEqual(rows["sunpeaks_events"]["img"], self.ICON)
        self.assertEqual(rows["unnamed_app"]["img"], "")
        html = page.content.decode()
        self.assertIn(f'<img src="{self.ICON}" alt="">', html)
        self.assertIn(fallback, " ".join(html.split()).replace("> <", "><"))
        for app_id, url in zip(("sunpeaks_events", "unnamed_app"), placeholders):
            self.assertNotIn(f'src="{url}"', html)
            manage = self.client.get(reverse("hub_settings_app_manage", args=[app_id])).content.decode()
            self.assertNotIn(f'src="{url}"', manage)
            if app_id == "sunpeaks_events":
                self.assertIn(f'<img src="{self.ICON}" alt="">', manage)
            else:  # Manage draws the large tile
                self.assertIn(fallback.replace('"ap-ic"', '"ap-ic lg"'), " ".join(manage.split()).replace("> <", "><"))

    def test_a_tiled_container_apps_icon_is_drawn_once_normalised(self):
        # Regression: the spec's resolved icon is used as is, never normalised twice.
        from broker.tests.base import manifest as make_manifest

        self.installed("cams", make_manifest(id="cams"))
        remote.installs_changed()
        expected = remote.static_url("cams", "cams/icon.png")
        rows = {r["id"]: r for r in self.client.get(reverse("hub_settings_apps")).context["rows"]}
        self.assertEqual(rows["cams"]["img"], expected)
        self.assertEqual(rows["cams"]["label"], "Cameras")  # not in the catalog: its tile title
        html = self.client.get(reverse("hub_settings_apps")).content.decode()
        self.assertIn(f'<img src="{expected}" alt="">', html)
        self.assertEqual(html.count("_raw/static"), html.count(expected))
