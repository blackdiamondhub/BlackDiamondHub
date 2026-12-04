"""Hold buttons cancel when the finger slides off or the browser cancels the
pointer, on every hub page that has one (#474, ui-surfaces rule 11).

Each page in hold_pages.HOLD_PAGES has a ``case_<name>`` here that sets up
something to remove and returns where its hold is. Every test runs every case:
a touch that slides past the 16 px slop, a touch the browser cancels
(pointercancel), a mouse that slides off, and a full hold as the control, so
a cancelled hold is known to be one that would otherwise have acted.

Touches go through Chrome DevTools (Input.dispatchTouchEvent), the same path
as a finger on the wall screen, so the browser makes the pointer events.
"""
import time
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import tag
from django.urls import reverse
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint

from .hold_pages import HOLD_PAGES

# Records hold events and anything that would post, so a cancelled hold can be
# shown to have done nothing at all.
INSTRUMENT = """
window.__holdLog = [];
window.__posts = 0;
['bdh:holdstart', 'bdh:holdcancel', 'bdh:hold'].forEach(function (t) {
    document.addEventListener(t, function (e) { window.__holdLog.push([t, (e.detail || {}).reason || '']); }, true);
});
document.addEventListener('submit', function () { window.__posts++; }, true);
var f = window.fetch;
window.fetch = function (url, opts) {
    if (opts && String(opts.method || '').toUpperCase() === 'POST') window.__posts++;
    return f.apply(this, arguments);
};
var s = HTMLFormElement.prototype.submit;
HTMLFormElement.prototype.submit = function () { window.__posts++; return s.apply(this, arguments); };
"""

CENTER = """
var el = arguments[0];
el.scrollIntoView({block: 'center'});
var r = el.getBoundingClientRect();
return [r.left + r.width / 2, r.top + r.height / 2];
"""


@tag("selenium")
class HoldCancelTests(SeleniumTestCase):
    databases = {"default", "history"}

    def setUp(self):
        super().setUp()
        from hub_settings import vault

        vault.set_provider(vault.StaticKeyProvider(("k1", vault.new_key())))
        self.addCleanup(vault.set_provider, None)
        get_user_model().objects.create_user("testuser", password="testpassword", is_staff=True)
        self.patch("hub_settings.apps_views._catalog", return_value=None)
        self.patch("hub_settings.apps_views._live_all", return_value={})
        self.patch("appliances.worker.nudge", return_value=None)
        self.patch("hub_settings.ha_views._probe", return_value="unreachable")
        self.patch("hub.events.sync_instances", return_value=None)
        # The browser is shared by the class; a touch screen left on by the
        # previous test would bring up the hub's on-screen keyboard at login.
        self.set_touch(False)
        self.addCleanup(self.set_touch, False)
        login_via_browser(self.browser, self.live_server_url)

    def set_touch(self, on):
        self.browser.execute_cdp_cmd(
            "Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 1} if on else {"enabled": False})

    def patch(self, target, **kw):
        patcher = mock.patch(target, **kw)
        self.addCleanup(patcher.stop)
        return patcher.start()

    # -- one case per page in HOLD_PAGES: (path, button selector, acted()) -------------------

    def case_manage(self):
        from broker.models import AppInstall

        AppInstall.objects.create(app_id="hello", runtime="container", memory_mb=128)
        self.patch("hub_settings.apps_views.services.uninstall",
                   side_effect=lambda app_id, purge=False: AppInstall.objects.filter(app_id=app_id).delete())
        return (reverse("hub_settings_app_manage", args=["hello"]), "#ap-uninstall-btn",
                lambda: not AppInstall.objects.filter(app_id="hello").exists())

    def case_connectors(self):
        from appliances.models import Appliance
        from appliances.tests.base import appliance, connector_install

        appliance(connector_install(app_id="hold_connector"), key="hold-heater", name="Hold heater")
        self.patch("appliances.remove.remove", side_effect=lambda a: a.delete())
        return (reverse("appliances_connectors"), ".ap-del [data-bdh-hold]",
                lambda: not Appliance.objects.filter(key="hold-heater").exists())

    def case_home_assistant(self):
        from hub_settings.models import HAInstance

        HAInstance.objects.create(id="holdha", name="Hold HA", url="http://a:8123", is_default=True)
        return (reverse("hub_settings_ha"), '[data-remove="holdha"]',
                lambda: not HAInstance.objects.filter(pk="holdha").exists())

    # -- helpers ----------------------------------------------------------------------------------

    def each_page(self, check):
        """Run ``check(name, path, selector, acted)`` for every page with a hold."""
        names = sorted(set(HOLD_PAGES.values()))
        self.assertTrue(names)
        for name in names:
            with self.subTest(page=name):
                check(name, *getattr(self, f"case_{name}")())

    def open(self, path, selector, touch=True):
        b = self.browser
        self.set_touch(touch)
        b.get(self.live_server_url + path)
        wait_for_paint(b)
        btn = WebDriverWait(b, 15).until(lambda d: d.find_element(By.CSS_SELECTOR, selector))
        WebDriverWait(b, 5).until(lambda d: btn.get_attribute("data-hold") == "idle")
        b.execute_script(INSTRUMENT)
        x, y = b.execute_script(CENTER, btn)
        ms = int(btn.get_attribute("data-hold-ms") or (1500 if btn.get_attribute("data-hold-variant") == "compact" else 3000))
        return btn, x, y, ms

    def touch(self, kind, x=None, y=None):
        points = [] if kind in ("touchEnd", "touchCancel") else [{"x": x, "y": y}]
        self.browser.execute_cdp_cmd("Input.dispatchTouchEvent", {"type": kind, "touchPoints": points})

    def assert_holding(self, btn):
        time.sleep(0.35)
        self.assertEqual(btn.get_attribute("data-hold"), "holding", "the hold never started")

    def assert_cancelled(self, btn, ms, acted, reasons):
        time.sleep(ms / 1000 + 0.6)  # well past the hold time: a hold that wasn't cancelled has fired
        log = self.browser.execute_script("return window.__holdLog")
        kinds = [k for k, _ in log]
        self.assertEqual(btn.get_attribute("data-hold"), "idle")
        self.assertIn("bdh:holdstart", kinds)
        self.assertNotIn("bdh:hold", kinds)
        self.assertIn([k for k in log if k[0] == "bdh:holdcancel"][0][1], reasons)
        self.assertEqual(self.browser.execute_script("return window.__posts"), 0)
        self.assertFalse(acted())

    # -- tests ------------------------------------------------------------------------------------

    def test_touch_sliding_off_cancels_every_hold(self):
        def check(name, path, selector, acted):
            btn, x, y, ms = self.open(path, selector)
            self.touch("touchStart", x, y)
            self.assert_holding(btn)
            self.touch("touchMove", x + 6, y)  # inside the slop: still holding
            self.assertEqual(btn.get_attribute("data-hold"), "holding")
            # Well past the 16 px slop below the button (a wide button can't be left sideways).
            self.touch("touchMove", x, y + btn.rect["height"] / 2 + 40)
            self.touch("touchEnd")
            self.assert_cancelled(btn, ms, acted, {"slide"})
        self.each_page(check)

    def test_pointercancel_cancels_every_hold(self):
        def check(name, path, selector, acted):
            btn, x, y, ms = self.open(path, selector)
            self.touch("touchStart", x, y)
            self.assert_holding(btn)
            self.touch("touchCancel")
            self.assert_cancelled(btn, ms, acted, {"cancel"})
        self.each_page(check)

    def test_mouse_sliding_off_cancels_every_hold(self):
        def check(name, path, selector, acted):
            btn, x, y, ms = self.open(path, selector, touch=False)
            ActionChains(self.browser).move_to_element(btn).click_and_hold().perform()
            self.assert_holding(btn)
            ActionChains(self.browser).move_by_offset(0, 80).perform()
            ActionChains(self.browser).release().perform()
            self.assert_cancelled(btn, ms, acted, {"slide"})
        self.each_page(check)

    def test_a_full_hold_acts(self):
        # The control: the same press, held to the end, does act.
        def check(name, path, selector, acted):
            btn, x, y, ms = self.open(path, selector)
            self.touch("touchStart", x, y)
            time.sleep(ms / 1000 + 0.4)
            self.touch("touchEnd")
            WebDriverWait(self.browser, 15).until(lambda d: acted(), f"{name}: a full hold didn't act")
        self.each_page(check)
