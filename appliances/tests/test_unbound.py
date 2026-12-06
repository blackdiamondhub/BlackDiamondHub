"""Appliances with no connector, on every admin page (UX spec A-G), and the refusals that keep a stale
page from changing anything."""
import re
from html import unescape
from unittest import mock

from bdh_sdk import appliances as ap
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.test import TestCase
from django.urls import reverse

from appliances import bindings
from appliances.models import Appliance, Binding, Mapping
from broker import services
from broker.models import AppInstall
from hub_settings.test_apps import uninstall_form

from .base import SPEC, appliance, approved_mapping, connector_install, mapping_stamp

IMAGE = "ghcr.io/blackdiamondhub/econet@sha256:" + "a" * 64

# Words the UI never uses (UX spec, "Words in the UI"; hub/tests/test_role_names.py for the roles).
BANNED = re.compile(r"\b(bind|binds|binding|bindings|bound|unbound|rebind|rebound|owners?|staff)\b", re.I)


def visible_text(html):
    html = re.sub(r"(?is)<(script|style|template)\b.*?</\1>", " ", html)
    html = re.sub(r"(?s)<!--.*?-->", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", html)
    return unescape(re.sub(r"\s+", " ", text))


class _Admin:
    def setup(self):
        from hub_settings import vault

        from .test_views import KEY, REGISTRY

        vault.set_provider(vault.StaticKeyProvider(("k1", KEY)))
        self.addCleanup(vault.set_provider, None)
        for target, value in (("appliances.connector.mapping", ap.MappingSpec.from_dict(SPEC)),
                              ("bdh_sdk.ha.get_registry", REGISTRY),
                              ("hub_settings.ha.instances", [{"id": "ha", "name": "Home Assistant"}]),
                              ("hub_settings.ha.default_id", "ha"),
                              ("appliances.worker.nudge", None)):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.admin = get_user_model().objects.create_user("admin", password="pw", is_staff=True,
                                                          is_superuser=True)
        self.client.force_login(self.admin)
        self.install = connector_install()
        AppInstall.objects.filter(pk=self.install.pk).update(runtime=AppInstall.CONTAINER, manifest_image=IMAGE)
        self.install.refresh_from_db()
        self.heater = appliance(self.install)
        self.mapping = approved_mapping(self.heater)


class NoConnectorPagesTests(_Admin, TestCase):
    def setUp(self):
        self.setup()
        bindings.unbind_all(self.install, Binding.UNINSTALL)

    def test_appliances_page_says_no_connector_once(self):
        page = self.client.get(reverse("appliances"))
        self.assertContains(page, "No connector")
        self.assertContains(page, "Water heater has no connector.")
        self.assertContains(page, "Connect or remove them")

    def test_connectors_page_lists_it(self):
        page = self.client.get(reverse("appliances_connectors"))
        self.assertContains(page, "No connector")
        self.assertContains(page, "Water heater")

    def test_mapping_page_is_read_only(self):
        page = self.client.get(reverse("appliances_mapping", args=["heater"]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Connect it first")

    def test_saving_a_mapping_with_no_connector_changes_nothing(self):
        before = Mapping.objects.get().version
        self.client.post(reverse("appliances_mapping", args=["heater"]),
                         {"stamp": mapping_stamp("heater"), "esphome_host": "10.0.0.9"})
        mapping = Mapping.objects.get()
        self.assertEqual((mapping.version, mapping.esphome_host), (before, "192.168.10.28"))

    def test_details_page_shows_the_connector_history(self):
        page = self.client.get(reverse("appliances_details", args=["heater"]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "No connector")

    def test_connect_with_no_candidate_goes_back_to_connectors(self):
        AppInstall.objects.filter(pk=self.install.pk).delete()
        response = self.client.get(reverse("appliances_connect", args=["heater"]))
        self.assertRedirects(response, reverse("appliances_connectors"), fetch_redirect_response=False)

    def test_no_page_uses_the_words_the_ui_avoids(self):
        """Messages built in views.py are covered too (UX suggestion 10)."""
        AppInstall.objects.filter(pk=self.install.pk).delete()
        AppInstall.objects.filter(pk=connector_install("rheem").pk).update(runtime=AppInstall.CONTAINER, manifest_image=IMAGE)
        urls = [reverse("appliances"), reverse("appliances_connectors"),
                reverse("appliances_mapping", args=["heater"]), reverse("appliances_details", args=["heater"]),
                reverse("appliances_connect", args=["heater"]),
                reverse("hub_settings_app_manage", args=["rheem"])]
        for url in urls:
            with self.subTest(url):
                page = self.client.get(url, follow=True)
                self.assertEqual(page.status_code, 200)
                found = BANNED.findall(visible_text(page.content.decode()))
                self.assertEqual(found, [], url)


# Every appliances page and what a page with no connector does there. A new route fails here until it is
# listed, so the sweep above and the refusals below are extended with it.
ROUTES = {
    "appliances": "list", "appliances_ack": "post, incident", "appliances_howto": "incident",
    "appliances_howto_page": "incident", "appliances_connectors": "list", "appliances_new": "post, install",
    "appliances_mapping": "read-only with no connector", "appliances_details": "history",
    "appliances_delete": "hold to confirm", "appliances_delete_retry": "post",
    "appliances_connect": "review, then post with token",
}


class RouteTableTests(TestCase):
    def test_every_route_is_known(self):
        from appliances import urls

        names = {p.name for p in urls.urlpatterns if getattr(p, "name", None)}
        self.assertEqual(names - set(ROUTES), set(), "add the new route to ROUTES and to the sweep")
        self.assertEqual(set(ROUTES) - names, set(), "stale ROUTES entry")


class StaleRefusalTests(_Admin, TestCase):
    """A page opened before a change can't apply what it showed."""

    def setUp(self):
        self.setup()

    def test_a_stale_mapping_approval_is_refused_and_keeps_the_input(self):
        stamp = mapping_stamp("heater")
        Mapping.objects.update(version=2)  # approved again in another tab
        page = self.client.post(reverse("appliances_mapping", args=["heater"]),
                                {"stamp": stamp, "esphome_host": "10.0.0.9", "ha_device": "dev1"})
        self.assertEqual(page.status_code, 409)
        self.assertContains(page, "Not saved: the connector changed since you opened this page.", status_code=409)
        self.assertContains(page, 'value="10.0.0.9"', status_code=409)
        self.assertEqual(Mapping.objects.get().version, 2)

    def test_a_mapping_page_opened_before_a_reconnect_is_refused(self):
        stamp = mapping_stamp("heater")
        bindings.end(self.heater, Binding.UNINSTALL)
        b = bindings._new_binding(Appliance.objects.get(), self.install, Binding.ADMIN, None,
                                  bindings.timezone.now())
        self.assertIsNotNone(b)
        page = self.client.post(reverse("appliances_mapping", args=["heater"]), {"stamp": stamp})
        self.assertEqual(page.status_code, 409)

    def test_a_mapping_post_without_its_stamp_is_refused(self):
        page = self.client.post(reverse("appliances_mapping", args=["heater"]), {"esphome_host": "10.0.0.9"})
        self.assertEqual(page.status_code, 409)
        self.assertEqual(Mapping.objects.get().esphome_host, "192.168.10.28")

    def test_an_uninstall_without_the_appliances_token_is_refused(self):
        form = uninstall_form("econet")
        form.pop("appliances_token")
        response = self.client.post(reverse("hub_settings_app_uninstall", args=["econet"]), form)
        self.assertIn(response.status_code, (302, 409))
        self.assertTrue(AppInstall.objects.filter(app_id="econet").exists())
        self.assertIsNotNone(bindings.active(self.heater))

    def test_an_uninstall_token_from_a_previous_install_is_refused(self):
        token = uninstall_form("econet")["appliances_token"]
        bindings.unbind_all(self.install, Binding.UNINSTALL)
        bindings.release(self.install)
        AppInstall.objects.filter(pk=self.install.pk).delete()
        AppInstall.objects.filter(pk=connector_install().pk).update(runtime=AppInstall.CONTAINER, manifest_image=IMAGE)  # reinstalled
        form = dict(uninstall_form("econet"), appliances_token=token)
        self.client.post(reverse("hub_settings_app_uninstall", args=["econet"]), form)
        self.assertTrue(AppInstall.objects.filter(app_id="econet").exists())

    def test_a_signed_out_wall_screen_session_changes_nothing(self):
        """The wall screen's admin sign-in ended (the stay ended, or it was revoked) between showing the
        page and the tap: the session is gone, so the POST goes to sign-in and nothing changes."""
        form = uninstall_form("econet", appliances="remove")
        stamp = mapping_stamp("heater")
        Session.objects.all().delete()
        for url, data in ((reverse("hub_settings_app_uninstall", args=["econet"]), form),
                          (reverse("appliances_mapping", args=["heater"]), {"stamp": stamp, "esphome_host": "x"}),
                          (reverse("appliances_delete", args=["heater"]), {}),
                          (reverse("appliances_connect", args=["heater"]), {"to": "econet", "token": "t"})):
            with self.subTest(url):
                response = self.client.post(url, data)
                self.assertEqual(response.status_code, 302)
                self.assertIn("login", response.url)
        self.assertTrue(AppInstall.objects.exists())
        self.assertIsNotNone(bindings.active(self.heater))
        self.assertEqual(Mapping.objects.get().esphome_host, "192.168.10.28")


class ConnectFlowTests(_Admin, TestCase):
    """Settings → Connectors → Connect: the comparison, then one tap."""

    def setUp(self):
        self.setup()
        bindings.unbind_all(self.install, Binding.UNINSTALL)

    def test_review_then_connect(self):
        page = self.client.get(reverse("appliances_connect", args=["heater"]))
        self.assertEqual(page.status_code, 200)
        token = page.context["token"]
        response = self.client.post(reverse("appliances_connect", args=["heater"]),
                                    {"to": "econet", "token": token})
        self.assertEqual(response.status_code, 302)
        b = bindings.active(self.heater)
        self.assertEqual((b.install_id, b.approval, b.approved_by), (self.install.pk, Binding.ADMIN, self.admin))

    def test_a_stale_review_is_refused(self):
        page = self.client.get(reverse("appliances_connect", args=["heater"]))
        token = page.context["token"]
        Mapping.objects.update(version=5)
        response = self.client.post(reverse("appliances_connect", args=["heater"]), {"to": "econet", "token": token})
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "Not connected: something changed since you opened this page.", status_code=409)
        self.assertIsNone(bindings.active(self.heater))
