from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings, tag
from django.urls import reverse
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from broker.models import AppInstall
from tests.selenium_helpers import SeleniumTestCase, login_via_browser

from .models import AppSetting
from .resources import BUDGET_KEY


@tag("selenium")
@override_settings(BDH_APP_MEMORY_BUDGET_MB=1400)
class AppResourcesBrowserTests(SeleniumTestCase):
    def setUp(self):
        super().setUp()
        get_user_model().objects.create_user("testuser", password="testpassword", is_staff=True)
        AppInstall.objects.create(app_id="test_app", runtime="container", memory_mb=1472)
        for name, value in (
            ("hub_settings.resources.memory", {"total_mb": 4096, "used_mb": 1024, "available_mb": 3072}),
            ("hub_settings.resources.disk", {"total_mb": 61440, "used_mb": 35840, "available_mb": 23552}),
            ("hub_settings.apps_views._catalog", None),
            ("hub_settings.apps_views._live_all", {}),
        ):
            patcher = patch(name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_separate_resource_bars_mobile_layout_and_persistent_budget_save(self):
        browser = self.browser
        login_via_browser(browser, self.live_server_url)
        for width in (1600, 390):
            with self.subTest(width=width):
                browser.set_window_size(width, 950)
                browser.get(self.live_server_url + reverse("hub_settings_apps"))
                WebDriverWait(browser, 15).until(EC.text_to_be_present_in_element(
                    (By.ID, "ap-allocation"), "72 MB over budget"))
                self.assertIn("1.0 GB used of 4.0 GB", browser.find_element(By.ID, "ap-ram").text)
                self.assertIn("23.0 GB available", browser.find_element(By.ID, "ap-disk").text)
                self.assertEqual(len(browser.find_elements(By.CSS_SELECTOR, ".ap-resource progress:not([hidden])")), 3)
                self.assertTrue(browser.execute_script(
                    "return [...document.querySelectorAll('.ap-resource')].every(e => "
                    "e.getBoundingClientRect().right <= innerWidth && e.clientWidth > 0)"))
        browser.find_element(By.CSS_SELECTOR, ".ap-budget-settings summary").click()
        field = browser.find_element(By.ID, "ap-budget")
        self.assertEqual(field.get_attribute("max"), "2730")
        field.clear()
        field.send_keys("2048")
        browser.find_element(By.CSS_SELECTOR, ".ap-budget-controls button").click()
        WebDriverWait(browser, 15).until(EC.text_to_be_present_in_element(
            (By.ID, "ap-allocation"), "576 MB left"))
        self.assertIn("takes effect immediately", browser.find_element(By.TAG_NAME, "body").text)
        self.assertEqual(AppSetting.objects.get(app_id="hub", key=BUDGET_KEY).value, 2048)
