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
NARROW = ((601, 900, False), (700, 900, False))  # UX delta 8310232172: just above the phone width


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

    def open(self, size, tag=""):
        self.size(size)
        self.browser.get(self.live_server_url + reverse("netroutes_settings"))
        wait_for_paint(self.browser)
        shots = os.environ.get("NR_SHOTS")
        if shots:
            os.makedirs(shots, exist_ok=True)
            name = "netroutes%s_%dx%d" % ((tag,) + size[:2])
            self.browser.save_screenshot(os.path.join(shots, name + "_top.png"))
            self.browser.execute_script(
                "document.getElementById('nr-tv-office').closest('section, .hst-card, form')"
                ".scrollIntoView({block: 'start', behavior: 'instant'})")
            self.browser.save_screenshot(os.path.join(shots, name + "_picker.png"))
            self.browser.execute_script("window.scrollTo(0, 0)")

    def assert_tv_rows_readable(self, size):
        """Every TV row's label keeps a readable width (280 px, or the controls wrap below it) and no MAC
        breaks across lines (UI rules 27 and 45)."""
        b = self.browser
        for row in b.find_elements(By.CSS_SELECTOR, '#nr-tvs [data-tv]'):
            key = row.get_attribute("data-tv")
            lbl = row.find_element(By.CSS_SELECTOR, ".lbl")
            self.assertGreaterEqual(lbl.size["width"], 240 if size is WALL else 280, (key, size[0]))
            for mac in row.find_elements(By.CSS_SELECTOR, ".nr-mono"):
                lines = b.execute_script("return arguments[0].getClientRects().length", mac)
                self.assertEqual(lines, 1, (key, size[0], mac.text))

    def test_the_picker_fits_and_is_touch_sized(self):
        for size in (WALL, PHONE) + NARROW:
            with self.subTest(width=size[0]):
                self.open(size)
                b = self.browser
                self.assertLessEqual(b.execute_script("return document.documentElement.scrollWidth"), size[0])
                office = b.find_element(By.ID, "nr-tv-office")
                texts = [o.text for o in office.find_elements(By.TAG_NAME, "option")]
                self.assertIn("None", texts)
                # UX 7: the picker shows name + MAC; the full MAC (and IP, wired/Wi-Fi) sits below the label.
                self.assertIn("Office TV · " + fx.OFFICE, texts)
                self.assertEqual(office.get_attribute("value"), fx.OFFICE)
                label = b.find_element(By.CSS_SELECTOR, '[data-tv="office"] .lbl small').text
                self.assertIn(fx.OFFICE, label)
                self.assertIn("Wired", label)
                living = b.find_element(By.CSS_SELECTOR, '[data-tv="living_room"]').text
                self.assertIn("Via USA (network)", living)
                self.assertNotIn("Always", living)
                self.assertEqual(b.find_element(By.CSS_SELECTOR, ".hst-head h2").text, "Network routes")
                for el in b.find_elements(By.CSS_SELECTOR, ".hst-main select, .hst-main button.hst-btn"):
                    if not el.is_displayed():
                        continue
                    rect = b.execute_script("const r = arguments[0].getBoundingClientRect();"
                                            "return [r.left, r.right, r.height];", el)
                    self.assertGreaterEqual(rect[2], 44, el.get_attribute("outerHTML")[:120])
                    self.assertGreaterEqual(rect[0], 0)
                    self.assertLessEqual(rect[1], size[0])
                self.assert_tv_rows_readable(size)

    def test_sun_peaks_every_tv_has_two_pickers_that_fit(self):
        """Round 3 ruling: every SP TV (Living Room and Games Room too) is picked like any TV, with a second
        picker for its Wi-Fi client; both fit and stay touch-sized at both widths."""
        from django.test import override_settings

        over = override_settings(HUB_NETWORK_ROUTES=fx.SP_TABLES)
        over.enable()
        self.addCleanup(over.disable)
        self.fake.clients_ = [dict(c) for c in fx.CLIENTS_DEFAULT]
        from netroutes.models import RouteConfig, RouteTv
        RouteTv.objects.update_or_create(route=RouteConfig.objects.get(name=fx.ROUTE), key="games_room",
                                         defaults={"macs": sorted([fx.GAMES, fx.GAMES_WIFI])})
        for size in (WALL, PHONE) + NARROW:
            with self.subTest(width=size[0]):
                self.open(size, "_sp")
                b = self.browser
                self.assertLessEqual(b.execute_script("return document.documentElement.scrollWidth"), size[0])
                games = b.find_element(By.CSS_SELECTOR, '[data-tv="games_room"]')
                self.assertNotIn("Via USA (network)", games.text)
                self.assertIn(fx.GAMES_WIFI, games.find_element(By.CSS_SELECTOR, ".lbl small").text)
                second = b.find_element(By.ID, "nr-tv-games_room-2")
                texts = [o.text for o in second.find_elements(By.TAG_NAME, "option")]
                self.assertEqual(texts[0], "No second client")
                self.assertTrue(any(fx.GAMES_WIFI in t for t in texts), texts)
                self.assertEqual({b.find_element(By.ID, "nr-tv-games_room").get_attribute("value"),
                                  second.get_attribute("value")}, {fx.GAMES, fx.GAMES_WIFI})
                for el in (b.find_element(By.ID, "nr-tv-games_room"), second):
                    rect = b.execute_script("const r = arguments[0].getBoundingClientRect();"
                                            "return [r.left, r.right, r.height];", el)
                    self.assertGreaterEqual(rect[2], 44)
                    self.assertGreaterEqual(rect[0], 0)
                    self.assertLessEqual(rect[1], size[0])
                # Two pickers must not squeeze the label into a sliver (seen at 1920 before they stacked).
                for key in ("games_room", "basement_master"):
                    lbl = b.find_element(By.CSS_SELECTOR, '[data-tv="%s"] .lbl' % key)
                    self.assertGreaterEqual(lbl.size["width"], 240 if size is WALL else 280, key)
                self.assert_tv_rows_readable(size)
                shots = os.environ.get("NR_SHOTS")
                if shots:
                    b.execute_script("arguments[0].scrollIntoView({block: 'center', behavior: 'instant'})", games)
                    b.save_screenshot(os.path.join(shots, "netroutes_sp_games_%dx%d.png" % size[:2]))

    def test_the_stopped_state_fits(self):
        from netroutes.models import RouteConfig

        RouteConfig.objects.filter(name=fx.ROUTE).update(writes_enabled=False, stop_state="disabled")
        for size in (WALL, PHONE):
            with self.subTest(width=size[0]):
                self.open(size, "_stopped")
                b = self.browser
                self.assertLessEqual(b.execute_script("return document.documentElement.scrollWidth"), size[0])
                text = b.find_element(By.TAG_NAME, "body").text
                self.assertIn("Allow changes again", text)
                self.assertNotIn("Turn all TVs off and stop", text)