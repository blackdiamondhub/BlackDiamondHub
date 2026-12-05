"""Phones (390x844): nothing pinned covers a control, the bar's controls fit,
and every control takes a tap. Checked on home (guest and admin) and on every
Settings page, so a new page or a new overlay is covered without a new test.

Found as #480 (the Settings menu above the page), #481 (the bar cutting off
the voice switch) and #484 (the scroll chevron over a list row).
"""
import time

from django.contrib.auth import get_user_model
from django.test import tag
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from broker.tests.base import make_install, manifest, reset_broker
from tests.phone_layout import check_layout, problems
from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint

PHONE = (390, 844)
WALL = (1920, 1080)

VOICE = manifest(
    id="voice", name="Voice", tiles=[], settings_pages=[], hooks=[],
    settings=[{"key": "wake_word", "label": "Wake word", "type": "choice", "default": "hey_juniper",
               "help": "", "minimum": None, "maximum": None, "unit": "", "dynamic_choices": False,
               "choices": [["hey_juniper", "Hey Juniper"], ["alexa", "Alexa"]]}])


@tag("selenium")
class PhoneLayoutTest(SeleniumTestCase):
    def setUp(self):
        super().setUp()
        reset_broker()
        self.addCleanup(reset_broker)
        make_install(app_id="voice", manifest=VOICE)
        make_install(app_id="cams")
        reset_broker()
        get_user_model().objects.create_user("testuser", password="testpassword", is_staff=True, is_superuser=True)
        self.addCleanup(self.browser.set_window_size, *WALL)

    def size(self, w, h):
        self.browser.set_window_size(w, h)
        got = self.browser.execute_script("return [document.documentElement.clientWidth, innerHeight]")
        if got != [w, h]:  # a headful window has chrome around the page
            self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride",
                                         {"width": w, "height": h, "deviceScaleFactor": 1, "mobile": False})
            self.addCleanup(self.browser.execute_cdp_cmd, "Emulation.clearDeviceMetricsOverride", {})

    def open(self, path):
        self.browser.get(self.live_server_url + path)
        wait_for_paint(self.browser)
        # The scroll chevron is placed on the next frame and fades in; transitions settle.
        time.sleep(1.2)

    def settings_urls(self):
        self.open("/settings/location/")
        urls = self.browser.execute_script(
            "return [...document.querySelectorAll('.hst-nav-list a[href]')].map(a => a.getAttribute('href'))")
        self.assertGreater(len(urls), 10, "the Settings menu lists its pages")
        return urls

    def test_home_on_a_phone(self):
        self.size(*PHONE)
        for who in ("guest", "admin"):
            with self.subTest(who):
                if who == "admin":
                    login_via_browser(self.browser, self.live_server_url)
                self.open("/")
                report = check_layout(self.browser)
                self.assertGreaterEqual(report["controls"], 4)
                self.assertEqual(problems(report), {})
                sw = self.browser.find_element(By.ID, "va-tog")
                r = sw.rect
                self.assertGreaterEqual(r["x"], 0)
                self.assertLessEqual(r["x"] + r["width"], PHONE[0])
                self.assertGreaterEqual(min(r["width"], r["height"]), 48)
                # The "Listening for" line is hidden here, so the label names the word.
                self.assertEqual(sw.get_attribute("aria-label"),
                                 "Voice assistant on, listening for “Hey Juniper”. Tap to turn it off")

    def test_every_settings_page_on_a_phone(self):
        login_via_browser(self.browser, self.live_server_url)
        self.size(*PHONE)
        for url in self.settings_urls():
            with self.subTest(url):
                self.open(url)
                self.assertEqual(problems(check_layout(self.browser)), {})
                # The page starts on the first screen, not under the menu.
                top = self.browser.execute_script("return document.querySelector('.hst-main').getBoundingClientRect().top")
                self.assertLess(top, PHONE[1] / 3)

    def test_every_settings_page_on_the_wall_screen(self):
        # The chevron's other case (#484 was at 1920): over no control or row there either.
        login_via_browser(self.browser, self.live_server_url)
        self.size(*WALL)
        for url in self.settings_urls():
            with self.subTest(url):
                self.open(url)
                self.assertEqual(problems(check_layout(self.browser), ("covered",)), {})

    def test_settings_menu_folds_on_a_phone(self):
        login_via_browser(self.browser, self.live_server_url)
        b = self.browser
        self.size(*PHONE)
        self.open("/settings/guests/")
        tog = b.find_element(By.CSS_SELECTOR, ".hst-nav-tog")
        menu = b.find_element(By.ID, "hst-nav-list")
        self.assertIn("What guests see", tog.text)
        self.assertEqual(tog.get_attribute("aria-expanded"), "false")
        self.assertFalse(menu.is_displayed())
        self.assertGreaterEqual(tog.rect["height"], 48)
        tog.click()
        WebDriverWait(b, 5).until(lambda d: menu.is_displayed())
        self.assertEqual(tog.get_attribute("aria-expanded"), "true")
        self.assertEqual(b.find_element(By.CSS_SELECTOR, ".hst-nav-list a.on").get_attribute("aria-current"), "page")
        # The wall screen keeps the side menu and has no button.
        self.size(*WALL)
        self.open("/settings/guests/")
        self.assertFalse(b.find_element(By.CSS_SELECTOR, ".hst-nav-tog").is_displayed())
        self.assertTrue(b.find_element(By.ID, "hst-nav-list").is_displayed())
