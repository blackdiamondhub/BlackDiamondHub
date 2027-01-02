"""Settings -> Network routes in a real browser at the wall screen's and a phone's width: the TV picker
lists the UniFi clients, nothing overflows, and the controls are touch-sized (UI rules). Set
``NR_SHOTS=<dir>`` to save screenshots."""
import os

from django.contrib.auth import get_user_model
from django.test import tag
from django.urls import reverse
from selenium.webdriver.common.by import By

from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint

from . import fixtures as fx
from .base import Setup

WALL = (1920, 1080, False)
PHONE = (390, 844, True)


@tag("selenium")
class SettingsPageUiTest(Setup, SeleniumTestCase):
    def setUp(self):
        super().setUp()
        self.set_up_route()
        get_user_model().objects.create_superuser("nradmin", "nr@example.com", "pw-12345")
        self.browser.delete_all_cookies()
        login_via_browser(self.browser, self.live_server_url, "nradmin", "pw-12345")
        self.addCleanup(self.size, WALL)

    def size(self, size):
        width, height, mobile = size
        self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": height, "deviceScaleFactor": 1, "mobile": mobile})

    def open(self, size):
        self.size(size)
        self.browser.get(self.live_server_url + reverse("netroutes_settings"))
        wait_for_paint(self.browser)
        shots = os.environ.get("NR_SHOTS")
        if shots:
            os.makedirs(shots, exist_ok=True)
            name = "netroutes_%dx%d" % size[:2]
            self.browser.save_screenshot(os.path.join(shots, name + "_top.png"))
            self.browser.execute_script(
                "document.getElementById('nr-tv-office').closest('section, .hst-card, form')"
                ".scrollIntoView({block: 'start', behavior: 'instant'})")
            self.browser.save_screenshot(os.path.join(shots, name + "_picker.png"))
            self.browser.execute_script("window.scrollTo(0, 0)")

    def test_the_picker_fits_and_is_touch_sized(self):
        for size in (WALL, PHONE):
            with self.subTest(width=size[0]):
                self.open(size)
                b = self.browser
                self.assertLessEqual(b.execute_script("return document.documentElement.scrollWidth"), size[0])
                office = b.find_element(By.ID, "nr-tv-office")
                texts = [o.text for o in office.find_elements(By.TAG_NAME, "option")]
                self.assertIn("None", texts)
                self.assertTrue(any(fx.OFFICE in t and "Wired" in t for t in texts), texts)
                self.assertEqual(office.get_attribute("value"), fx.OFFICE)
                self.assertIn("Via USA (network)",
                              b.find_element(By.CSS_SELECTOR, '[data-tv="living_room"]').text)
                for el in b.find_elements(By.CSS_SELECTOR, ".hst-main select, .hst-main button.hst-btn"):
                    if not el.is_displayed():
                        continue
                    rect = b.execute_script("const r = arguments[0].getBoundingClientRect();"
                                            "return [r.left, r.right, r.height];", el)
                    self.assertGreaterEqual(rect[2], 44, el.get_attribute("outerHTML")[:120])
                    self.assertGreaterEqual(rect[0], 0)
                    self.assertLessEqual(rect[1], size[0])
