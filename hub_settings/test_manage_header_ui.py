"""Manage header (#483): the longer curated names must not crowd the header, and its
buttons are touch targets (at least 48x48) on a phone and on the 1920 wall screen.

At 390 px the name gets its own row next to the icon (Back and an icon-only
Restart above it), at most two lines for the longest name in the catalog,
with the status line under it.
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import tag
from django.urls import reverse
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from broker.models import AppInstall
from tests.selenium_helpers import SeleniumTestCase, login_via_browser

# The longest names in the catalog once the #483 renames land. Add a longer one here when it ships.
LONGEST = {"mountain_conditions": "Mountain Conditions", "rheem_hpwh": "Rheem Water Heater",
           "sunpeaks_events": "Sun Peaks Events"}

MEASURE = """
const h = document.querySelector('.ap-mhead h2'), p = document.querySelector('.ap-mhead .ap-title p');
const r = document.querySelector('.ap-mhead .ap-restart'), b = document.querySelector('.ap-mhead .ap-back');
const lines = e => Math.round(e.getBoundingClientRect().height / parseFloat(getComputedStyle(e).lineHeight));
const hb = h.getBoundingClientRect(), pb = p.getBoundingClientRect(), rb = r.getBoundingClientRect(), bb = b.getBoundingClientRect();
return {title_lines: lines(h), title_px: parseFloat(getComputedStyle(h).fontSize), status_below: pb.top >= hb.bottom - 1,
        restart: [Math.round(rb.width), Math.round(rb.height)], restart_text: r.innerText.trim(),
        restart_beside_back: Math.abs(rb.top - bb.top) < 2 && rb.left > bb.right, title_below_buttons: hb.top >= rb.bottom,
        fits: document.querySelector('.ap-mhead').getBoundingClientRect().right <= innerWidth};
"""

# Every button in the Manage header, as [label, width, height].
TARGETS = """
return [...document.querySelectorAll('.ap-mhead a.hst-btn, .ap-mhead button')].map(e => {
    const r = e.getBoundingClientRect();
    return [e.getAttribute('aria-label') || e.innerText.trim(), Math.round(r.width), Math.round(r.height)];
});
"""
TOUCH_PX = 48


@tag("selenium")
class ManageHeaderPhoneTests(SeleniumTestCase):
    def setUp(self):
        super().setUp()
        get_user_model().objects.create_user("testuser", password="testpassword", is_staff=True)
        for app_id in LONGEST:
            AppInstall.objects.create(app_id=app_id, version="1.2.0b3", runtime="container", memory_mb=96,
                                      enabled=True, manifest={"id": app_id, "tiles": []})
        data = {"schema": 1, "apps": {k: {"name": v, "versions": []} for k, v in LONGEST.items()}}
        for name, kwargs in (("broker.catalog.snapshot", {"return_value": data}),
                             ("hub_settings.apps_views._catalog", {"return_value": None})):
            patcher = patch(name, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_name_has_its_own_row_at_390(self):
        browser = self.browser
        login_via_browser(browser, self.live_server_url)
        browser.set_window_size(390, 844)
        for app_id, name in LONGEST.items():
            with self.subTest(app=app_id):
                browser.get(self.live_server_url + reverse("hub_settings_app_manage", args=[app_id]))
                WebDriverWait(browser, 15).until(EC.text_to_be_present_in_element((By.CSS_SELECTOR, ".ap-mhead h2"), name))
                m = browser.execute_script(MEASURE)
                self.assertLessEqual(m["title_lines"], 2, m)
                self.assertLessEqual(m["title_px"], 28, m)
                self.assertTrue(m["status_below"], m)
                self.assertEqual(m["restart"], [48, 48], m)
                self.assertEqual(m["restart_text"], "", m)  # icon-only on a phone
                self.assertTrue(m["restart_beside_back"], m)
                self.assertTrue(m["title_below_buttons"], m)
                self.assertTrue(m["fits"], m)
                restart = browser.find_element(By.CSS_SELECTOR, ".ap-mhead .ap-restart")
                self.assertEqual(restart.get_attribute("aria-label"), f"Restart {name}")
                self.assert_touch_targets(browser)

    def assert_touch_targets(self, browser):
        targets = browser.execute_script(TARGETS)
        self.assertGreaterEqual(len(targets), 2, targets)  # Back and Restart at least
        for label, width, height in targets:
            self.assertGreaterEqual(min(width, height), TOUCH_PX, (label, width, height))

    def test_desktop_keeps_the_labelled_restart(self):
        browser = self.browser
        login_via_browser(browser, self.live_server_url)
        browser.set_window_size(1920, 1080)
        browser.get(self.live_server_url + reverse("hub_settings_app_manage", args=["rheem_hpwh"]))
        restart = WebDriverWait(browser, 15).until(EC.visibility_of_element_located((By.CSS_SELECTOR, ".ap-restart")))
        self.assertEqual(restart.text.strip(), "Restart")
        self.assertEqual(browser.execute_script(
            "return parseFloat(getComputedStyle(document.querySelector('.ap-mhead h2')).fontSize)"), 34)

    def test_desktop_header_buttons_are_touch_targets(self):
        # UX: at 1920 Back was 41x43 and Restart 44 tall; the wall screen is touch.
        browser = self.browser
        login_via_browser(browser, self.live_server_url)
        browser.set_window_size(1920, 1080)
        for app_id in LONGEST:
            with self.subTest(app=app_id):
                browser.get(self.live_server_url + reverse("hub_settings_app_manage", args=[app_id]))
                WebDriverWait(browser, 15).until(EC.visibility_of_element_located((By.CSS_SELECTOR, ".ap-restart")))
                self.assert_touch_targets(browser)