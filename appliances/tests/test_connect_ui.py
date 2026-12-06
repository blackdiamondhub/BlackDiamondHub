"""Selenium: the uninstall choice and the Connect flow in a real browser (plan §12.5)."""
from datetime import timezone as dt_timezone
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import tag
from django.urls import reverse
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from appliances import bindings
from appliances.models import Binding
from broker.models import AppInstall
from tests.selenium_helpers import SeleniumTestCase, login_via_browser

from .base import TYPE, approved_mapping, supervisor_runs_admitted

IMAGE = "ghcr.io/blackdiamondhub/x@sha256:" + "a" * 64

NO_SCROLL = "return [document.documentElement.scrollWidth, innerWidth]"


def connector(app_id, name):
    m = {"id": app_id, "name": name, "kind": "connector", "appliance_types": [TYPE], "tiles": [], "hooks": [],
         "settings": [], "settings_pages": [], "permissions": ["appliances.report"]}
    return AppInstall.objects.create(app_id=app_id, version="1.0.0", runtime="container", memory_mb=48,
                                     enabled=True, manifest=m, manifest_image=IMAGE, admitted_image=IMAGE,
                                     requested_permissions=["appliances.report"],
                                     granted_permissions=["appliances.report"])


@tag("selenium")
class ConnectorsUITests(SeleniumTestCase):
    databases = {"default", "history"}  # Connect takes the history fence

    def setUp(self):
        super().setUp()
        supervisor_runs_admitted(self)  # the connectors run what the hub admitted; mapping answers SPEC
        get_user_model().objects.create_user("testuser", password="testpassword", is_staff=True)
        self.econet = connector("econet", "EcoNet")
        self.heater = bindings.create_appliance("heater", self.econet, TYPE, "Water heater")
        approved_mapping(self.heater)
        data = {"schema": 1, "apps": {"econet": {"name": "EcoNet", "versions": []},
                                      "rheem": {"name": "Rheem Water Heater", "versions": []}}}
        for name, kwargs in (("broker.catalog.snapshot", {"return_value": data}),
                             ("hub_settings.apps_views._catalog", {"return_value": None}),
                             ("appliances.worker.nudge", {"return_value": None}),
                             ("appliances.outbox.site_tz", {"return_value": dt_timezone.utc})):
            patcher = patch(name, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def open(self, url, ready, width=1920, height=1080):
        self.browser.set_window_size(width, height)
        self.browser.get(self.live_server_url + url)
        return WebDriverWait(self.browser, 15).until(EC.visibility_of_element_located((By.CSS_SELECTOR, ready)))

    def test_the_uninstall_choice_says_what_remove_does(self):
        login_via_browser(self.browser, self.live_server_url)
        btn = self.open(reverse("hub_settings_app_manage", args=["econet"]), "#ap-uninstall-btn")
        keep = self.browser.find_element(By.CSS_SELECTOR, 'input[name="appliances"][value="keep"]')
        self.assertTrue(keep.is_selected(), "Keep is the default")
        self.assertNotIn("remove", btn.text.lower())
        self.browser.find_element(By.CSS_SELECTOR, 'input[name="appliances"][value="remove"]').click()
        WebDriverWait(self.browser, 5).until(
            lambda d: "and remove Water heater" in d.find_element(By.ID, "ap-uninstall-btn").text)
        keep.click()
        WebDriverWait(self.browser, 5).until(
            lambda d: "and remove" not in d.find_element(By.ID, "ap-uninstall-btn").text)
        token = self.browser.find_element(By.NAME, "appliances_token").get_attribute("value")
        self.assertEqual(token, bindings.uninstall_token(self.econet))

    def test_connect_from_connectors_then_review_then_connected(self):
        bindings.unbind_all(self.econet, Binding.UNINSTALL)
        AppInstall.objects.filter(app_id="econet").update(enabled=False)  # one candidate: Rheem
        connector("rheem", "Rheem Water Heater")
        login_via_browser(self.browser, self.live_server_url)
        self.open(reverse("appliances_connectors"), "#no-connector")
        self.browser.find_element(By.CSS_SELECTOR, '#no-connector a[href$="/heater/connect/"]').click()
        go = WebDriverWait(self.browser, 15).until(EC.element_to_be_clickable((By.ID, "ap-cn-go")))
        self.assertIn("Now", self.browser.find_element(By.CSS_SELECTOR, "table.cmp").text)
        go.click()
        WebDriverWait(self.browser, 15).until(lambda d: "done=connected" in d.current_url or "connected=1" in d.current_url)
        b = bindings.active(self.heater)
        self.assertEqual(b.app_id, "rheem")

    def test_the_review_table_fits_a_phone(self):
        bindings.unbind_all(self.econet, Binding.UNINSTALL)
        AppInstall.objects.filter(app_id="econet").update(enabled=False)  # one candidate: Rheem
        connector("rheem", "Rheem Water Heater")
        login_via_browser(self.browser, self.live_server_url)
        self.open(reverse("appliances_connect", args=["heater"]), "table.cmp", width=390, height=844)
        scroll, width = self.browser.execute_script(NO_SCROLL)
        self.assertLessEqual(scroll, width)
