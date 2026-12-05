"""Settings -> Apps -> Leftover data in a browser (#477).

Delete is the shared compact danger hold: a tap posts nothing, a full hold posts the row's
form once and the button reads pending until the page comes back with the outcome. The card
shows only when there are rows or the listing failed. On a phone (390x844) the card, with a
long app name, passes the shared layout check at rest and scrolled.

Presses go through the home screen tests' guarded helpers (test_selenium_hold_lint).
"""
import time
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import tag
from django.urls import reverse
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from broker import services
from hub.tests import test_home_edit_ui as home_ui
from tests.phone_layout import check_scrolled
from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint

GEN = "a" * 32
LONG = "Black Diamond Lodge Shuttle Bus Arrivals and Departures"
WALL = (1920, 1080)
PHONE = (390, 844)

# Logs a hold button's state, busy flag and label on every change, into sessionStorage.
HOLD_LOG = """
const b = arguments[0];
sessionStorage.setItem('holdlog', '[]');
const log = () => {
    const l = JSON.parse(sessionStorage.getItem('holdlog'));
    l.push([b.getAttribute('data-hold'), b.getAttribute('aria-busy') === 'true', b.textContent.trim()]);
    sessionStorage.setItem('holdlog', JSON.stringify(l));
};
new MutationObserver(log).observe(b, {attributes: true, attributeFilter: ['data-hold', 'aria-busy']});
"""


def row(app_id, state="not_installed", snapshot=False):
    vols = [{"name": f"bdh-app-{app_id}-data", "role": "data"}]
    if snapshot:
        vols.append({"name": f"bdh-app-{app_id}-data-prev", "role": "snapshot"})
    return {"app_id": app_id, "generation": GEN, "state": state, "volumes": vols}


@tag("selenium")
class LeftoverDataUiTest(SeleniumTestCase):
    arm_if_hold = home_ui.HomeEditUiTest.arm_if_hold
    wait_armed = home_ui.HomeEditUiTest.wait_armed
    press_down = home_ui.HomeEditUiTest.press_down
    held = home_ui.HomeEditUiTest.held
    js = home_ui.HomeEditUiTest.js
    wait_state = home_ui.HomeEditUiTest.wait_state

    def setUp(self):
        super().setUp()
        get_user_model().objects.create_user("testuser", password="testpassword", is_staff=True)
        self.patch("hub_settings.apps_views._catalog", return_value=None)
        self.patch("hub_settings.apps_views._live_all", return_value={})
        self.names = {"hello": "Hello", "shuttle": LONG}
        from broker import names
        real = names.app_name
        self.patch("broker.names.app_name",
                   side_effect=lambda app_id, *a, **kw: self.names.get(app_id) or real(app_id, *a, **kw))
        self.rows = [row("hello")]
        self.status = "ok"
        self.patch("hub_settings.apps_views.services.leftover_data",
                   side_effect=lambda *a, **kw: services.Leftovers(self.status, list(self.rows)))
        self.calls = []
        self.delay = 0

        def delete(app_id, generation, by=""):
            self.calls.append((app_id, generation))
            time.sleep(self.delay)
            self.rows = [r for r in self.rows if r["app_id"] != app_id]
            return services.DataDeleted("deleted", [f"bdh-app-{app_id}-data"])
        self.patch("hub_settings.apps_views.services.delete_data", side_effect=delete)
        self.addCleanup(self.browser.set_window_size, *WALL)
        self.browser.set_window_size(*WALL)
        login_via_browser(self.browser, self.live_server_url)

    def patch(self, target, **kw):
        patcher = mock.patch(target, **kw)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def open(self):
        """The Apps page, once it has fetched the Leftover data card (or found there is none)."""
        self.browser.get(self.live_server_url + reverse("hub_settings_apps"))
        wait_for_paint(self.browser)
        WebDriverWait(self.browser, 10).until(
            lambda d: d.execute_script("return document.getElementById('ap-leftover').dataset.loaded === '1'"))

    def button(self, app_id="hello"):
        sel = f'.ap-left-del[action$="/leftover/{app_id}/delete/"] [data-bdh-hold]'
        btn = WebDriverWait(self.browser, 10).until(lambda d: d.find_element(By.CSS_SELECTOR, sel))
        self.wait_state(btn, "idle")
        return btn

    def test_a_tap_deletes_nothing(self):
        self.open()
        btn = self.button()
        with self.held(btn):
            pass
        self.wait_state(btn, "idle")
        time.sleep(1.5 + 0.6)  # well past the hold time: a hold that wasn't cancelled has fired
        self.assertEqual(self.calls, [])
        self.assertTrue(self.browser.find_elements(By.CSS_SELECTOR, "#leftover-data .ap-left-row"))

    def test_a_full_hold_deletes_once_and_reads_pending_until_the_page_comes_back(self):
        self.open()
        btn = self.button()
        # The browser can't be asked anything while the form's post is in flight, so the button
        # logs its own states (into sessionStorage, which outlives the page) for reading after.
        self.browser.execute_script(HOLD_LOG, btn)
        self.delay = 1.0  # the server takes a moment: pending is on screen meanwhile
        with self.held(btn):
            time.sleep(1.5 + 1.0)  # past the hold time and into the post
        WebDriverWait(self.browser, 10).until(
            lambda d: "Hello data deleted." in d.find_element(By.TAG_NAME, "body").text)
        self.assertEqual(self.calls, [("hello", GEN)])
        log = self.browser.execute_script("return JSON.parse(sessionStorage.getItem('holdlog') || '[]')")
        states = [s for s, _busy, _label in log]
        self.assertIn("pending", states, log)
        pending = [entry for entry in log if entry[0] == "pending"]
        self.assertTrue(all(busy for _s, busy, _l in pending), log)  # busy: the hold takes no second press
        self.assertTrue(all("Delete Hello data" in label for _s, _d, label in pending), log)
        self.assertEqual(states[states.index("pending"):], ["pending"] * len(pending), log)  # until unload
        WebDriverWait(self.browser, 10).until(
            lambda d: d.execute_script("return document.getElementById('ap-leftover').dataset.loaded === '1'"))
        self.assertEqual(self.browser.find_elements(By.ID, "leftover-data"), [])
        self.assertTrue(self.browser.current_url.endswith("#leftover-data"))

    def test_the_card_shows_only_with_rows_or_a_failed_check(self):
        self.rows = []
        self.open()
        self.assertEqual(self.browser.find_elements(By.ID, "leftover-data"), [])
        self.status = "error"
        self.open()
        card = self.browser.find_element(By.ID, "leftover-data")
        self.assertIn("Couldn\u2019t check for leftover data just now.", card.text)
        self.assertEqual(card.find_elements(By.CSS_SELECTOR, "[data-bdh-hold]"), [])
        # Check again reloads the list, though the address is already this page.
        self.status, self.rows = "ok", [row("hello")]
        self.browser.execute_script("document.getElementById('ap-leftover').dataset.loaded = 'stale'")
        card.find_element(By.CSS_SELECTOR, "a.ap-recheck").click()
        self.button()
        self.assertTrue(self.browser.current_url.endswith("#leftover-data"))

    def test_rows_fit_a_phone_with_a_long_name(self):
        self.rows = [row("shuttle", state="partly_deleted", snapshot=True), row("hello")]
        self.browser.set_window_size(*PHONE)
        got = self.browser.execute_script("return [document.documentElement.clientWidth, innerHeight]")
        if got != list(PHONE):
            self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride",
                                         {"width": PHONE[0], "height": PHONE[1], "deviceScaleFactor": 1,
                                          "mobile": False})
            self.addCleanup(self.browser.execute_cdp_cmd, "Emulation.clearDeviceMetricsOverride", {})
        self.open()
        btn = self.button("shuttle")
        time.sleep(1.2)  # the scroll chevron is placed on the next frame and fades in
        self.assertEqual(check_scrolled(self.browser, ("#home-button", "#user-menu-button")), {})
        self.assertIn(LONG, btn.text)
        self.assertGreaterEqual(btn.rect["height"], 48)
        card = self.browser.find_element(By.ID, "leftover-data")
        self.assertLessEqual(btn.rect["x"] + btn.rect["width"], card.rect["x"] + card.rect["width"] + 0.5)
        self.assertIn("Partly deleted", card.text)
        self.assertLessEqual(*self.browser.execute_script(
            "const e = document.scrollingElement; return [e.scrollWidth, e.clientWidth]"), "the page scrolls sideways")
        ActionChains(self.browser).release().perform()
