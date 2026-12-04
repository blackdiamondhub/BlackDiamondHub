"""Open screens follow the guest list (#469) in a real browser.

R6: an open app page is torn down to "Not available here" only after the hub
says no for that app, never on a view change alone, and at once when the
page comes back to the foreground (UX condition 3). The home screen reloads
only when the view changed, waits while a pop-up is open, and waits until the
screen has been left alone for 10 s (the lead's screenshot notes); until then
a gone app leaves empty slots and nothing moves (UX condition 1).

The 20 s polls are driven by hand through ``BDHShellGuard.poll`` and
``hubViewPoll`` so the tests don't wait for them.
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from django.core.cache import cache
from django.test import override_settings, tag
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from broker.tests.base import make_install, reset_broker
from hub import guest_access
from hub.tests.test_tools import PLUGINS
from hub_settings import store as hub_store
from hub_settings.models import GuestShares
from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint


def set_shared(*ids):
    GuestShares.objects.update_or_create(pk=1, defaults={"apps": sorted(ids), "revision": 1})
    guest_access.invalidate()


def shares_decide(test):
    patcher = mock.patch.object(guest_access, "guest_can_use", lambda app_id: app_id in guest_access.shared_ids())
    patcher.start()
    test.addCleanup(patcher.stop)


class _AppPage(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"<!doctype html><title>Cams</title><p id=live>live camera</p>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@tag("selenium")
class ShellTeardownTest(SeleniumTestCase):
    """R6, and UX condition 3 (foreground recheck): hide the open app and the page says so."""
    FRAME = (By.ID, "bdh-app-frame")
    GONE = (By.CSS_SELECTOR, ".na-title")

    def setUp(self):
        super().setUp()
        self.app = ThreadingHTTPServer(("127.0.0.1", 0), _AppPage)
        threading.Thread(target=self.app.serve_forever, daemon=True).start()
        self.addCleanup(self.app.server_close)
        self.addCleanup(self.app.shutdown)
        port = self.app.server_address[1]
        make_install(port=port, upstream=f"http://127.0.0.1:{port}")
        make_install("timers")  # another app, so a share change changes the view
        reset_broker()
        self.addCleanup(reset_broker)
        shares_decide(self)
        self.addCleanup(guest_access.invalidate)
        set_shared("cams", "timers")

    def open_shell(self):
        browser = self.browser
        browser.get(f"{self.live_server_url}/apps/cams/")
        wait_for_paint(browser)
        WebDriverWait(browser, 10).until(EC.presence_of_element_located(self.FRAME))
        # Let the guard's first poll settle (it learns the current view).
        WebDriverWait(browser, 10).until(lambda b: b.execute_script(
            "return !!window.BDHShellGuard"))
        time.sleep(0.5)

    def poll(self):
        self.browser.execute_script("BDHShellGuard.poll()")
        time.sleep(1.5)

    def test_hidden_app_is_replaced_by_not_available(self):
        self.open_shell()
        set_shared("timers")
        self.poll()
        WebDriverWait(self.browser, 10).until(EC.visibility_of_element_located(self.GONE))
        self.assertEqual(self.browser.find_element(*self.GONE).text, "Not available here")
        self.assertFalse(self.browser.find_elements(*self.FRAME))
        self.assertEqual(self.browser.title, "Not available")
        self.assertNotIn("live camera", self.browser.page_source)

    def test_another_apps_change_leaves_the_page_alone(self):
        # The view changes (timers hidden) but this app is still allowed:
        # the guard asks _access for cams, gets 204 and keeps the frame.
        self.open_shell()
        asked = "return performance.getEntriesByType('resource').filter(" \
                "e => e.name.indexOf('/apps/cams/_access') !== -1).length"
        before = self.browser.execute_script(asked)
        set_shared("cams")
        self.poll()
        self.assertGreater(self.browser.execute_script(asked), before)
        self.assertTrue(self.browser.find_elements(*self.FRAME))
        self.assertFalse(self.browser.find_elements(*self.GONE))

    def test_a_failed_recheck_leaves_the_page_alone(self):
        self.open_shell()
        self.browser.execute_script(
            "window.fetch = function () { return Promise.reject(new Error('offline')); }")
        set_shared("timers")
        self.poll()
        self.assertTrue(self.browser.find_elements(*self.FRAME))
        self.assertFalse(self.browser.find_elements(*self.GONE))

    def test_r7_failed_access_retries_then_tears_down(self):
        # The view changes, but the app check fails once (a blip): the page
        # stays, and the very next poll (same signature, no foreground event)
        # asks again and tears it down.
        self.open_shell()
        self.browser.execute_script(
            "window.__realFetch = window.fetch; window.__failed = 0;"
            "window.fetch = function (url, opts) {"
            "  if (String(url).indexOf('/_access') !== -1 && window.__failed === 0) {"
            "    window.__failed = 1; return Promise.reject(new Error('blip')); }"
            "  return window.__realFetch(url, opts); };")
        set_shared("timers")
        self.poll()
        self.assertEqual(self.browser.execute_script("return window.__failed"), 1)
        self.assertTrue(self.browser.find_elements(*self.FRAME))
        self.poll()
        WebDriverWait(self.browser, 10).until(EC.visibility_of_element_located(self.GONE))
        self.assertFalse(self.browser.find_elements(*self.FRAME))

    def test_coming_back_to_the_foreground_rechecks(self):
        self.open_shell()
        set_shared("timers")
        self.browser.execute_script("document.dispatchEvent(new Event('visibilitychange'))")
        WebDriverWait(self.browser, 10).until(EC.visibility_of_element_located(self.GONE))


@tag("selenium")
class BrowserCacheTest(SeleniumTestCase):
    """R-3 / T7 in a real browser: an admin's copy of an app's media is cached
    only while guests may use that app too, and never outlives a sign-out.

    The app sends ``Cache-Control: max-age=600``; the hub's answer decides what
    Chrome keeps. Fetches use the browser's default cache mode, so a reused
    copy never reaches the app (``hits`` stays the same)."""
    URL = "/apps/cams/_raw/pic.png"

    def setUp(self):
        super().setUp()
        hits = self.hits = []

        class Pic(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                body = f"png {len(hits)}".encode()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "max-age=600")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.app = ThreadingHTTPServer(("127.0.0.1", 0), Pic)
        threading.Thread(target=self.app.serve_forever, daemon=True).start()
        self.addCleanup(self.app.server_close)
        self.addCleanup(self.app.shutdown)
        port = self.app.server_address[1]
        make_install(port=port, upstream=f"http://127.0.0.1:{port}")
        reset_broker()
        self.addCleanup(reset_broker)
        shares_decide(self)
        self.addCleanup(guest_access.invalidate)
        from django.contrib.auth.models import User

        User.objects.create_user("stefan", password="testpassword", is_staff=True)

    def fetch(self):
        """(status, body) of a plain fetch() of the media from the hub page."""
        return self.browser.execute_async_script(
            "var done = arguments[arguments.length - 1];"
            "fetch(arguments[0], {credentials: 'same-origin'}).then(function (r) {"
            "  return r.text().then(function (t) { done([r.status, t]); }); })"
            ".catch(function (e) { done([0, String(e)]); });", self.URL)

    def sign_out(self):
        """The hub's own sign-out form (the CSRF token lives in the session)."""
        self.browser.get(self.live_server_url + "/")
        old = self.browser.get_cookie("sessionid")
        self.assertIsNotNone(old)
        self.browser.execute_script("document.getElementById('logout-button').closest('form').submit();")
        WebDriverWait(self.browser, 10).until(
            lambda b: (b.get_cookie("sessionid") or {}).get("value") != old["value"]
            and b.execute_script("return document.readyState") == "complete")

    def test_r3_t7_hidden_app_media_is_never_kept_for_staff(self):
        set_shared()
        login_via_browser(self.browser, self.live_server_url, "stefan")
        self.browser.get(self.live_server_url + "/")
        before = len(self.hits)
        first, second = self.fetch(), self.fetch()
        self.assertEqual((first[0], second[0]), (200, 200))
        self.assertNotEqual(first[1], second[1])            # no-store: asked again
        self.assertEqual(len(self.hits), before + 2)
        self.sign_out()
        self.assertEqual(self.fetch()[0], 404)
        self.assertEqual(len(self.hits), before + 2)

    def test_r3_t7_shared_copy_is_dropped_by_unshare_and_sign_out(self):
        set_shared("cams")
        login_via_browser(self.browser, self.live_server_url, "stefan")
        self.browser.get(self.live_server_url + "/")
        first = self.fetch()
        before = len(self.hits)
        self.assertEqual(first[0], 200)
        self.assertEqual(self.fetch(), first)               # kept: guests may see it too
        self.assertEqual(len(self.hits), before)
        set_shared()
        self.sign_out()
        # Vary: Cookie, and the session cookie changed: the browser asks the
        # hub, which says no; the admin's copy isn't shown to the guest.
        self.assertEqual(self.fetch()[0], 404)
        self.assertEqual(len(self.hits), before)


@tag("selenium")
@override_settings(HUB_PLUGINS=PLUGINS)
class HomeReloadTest(SeleniumTestCase):
    """Reload only on a change, never under a pop-up, and only after 10 s
    without a touch. A hidden app's tile and buttons go at once, as empty
    slots (UX condition 1)."""
    MARK = "return window.__bdhNoReload === 1"

    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        hub_store.clear()
        self.addCleanup(hub_store.clear)
        shares_decide(self)
        self.addCleanup(guest_access.invalidate)
        set_shared("lights", "heat")

    def open_home(self):
        browser = self.browser
        browser.get(f"{self.live_server_url}/")
        wait_for_paint(browser)
        WebDriverWait(browser, 10).until(lambda b: b.execute_script("return !!window.hubViewPoll"))
        browser.execute_script("window.__bdhNoReload = 1")

    def still_here(self):
        return self.browser.execute_script(self.MARK)

    def touch(self):
        self.browser.execute_script(
            "document.body.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true}))")

    def test_no_change_no_reload(self):
        self.open_home()
        self.browser.execute_script("hubViewPoll()")
        time.sleep(3)
        self.assertTrue(self.still_here())

    def rects(self, css):
        return self.browser.execute_script(
            "return Array.from(document.querySelectorAll(arguments[0])).map(function (n) {"
            " var r = n.getBoundingClientRect(); return [n.getAttribute('data-plugin') || n.getAttribute('data-id'),"
            " Math.round(r.left), Math.round(r.top), Math.round(r.width)]; })", css)

    def two_groups(self):
        """The quick bar: a "Heat" group, then a "Lights" one (grouped, so a divider between)."""
        def sc(plugin, i, title):
            return {"plugin": plugin, "app": plugin.title(), "id": i, "title": title, "icon": "fas fa-bolt",
                    "order": 0, "pinned": False}
        data = {"status": {}, "refreshing": False, "grouped": True,
                "shortcuts": [sc("heat", "warm", "Warm up"), sc("lights", "on", "Lights on")]}
        patcher = mock.patch("hub.status.home_data", lambda mode, timeout=None: json.loads(json.dumps(data)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_r3_ux8_no_divider_beside_an_empty_slot(self):
        # Round 3, UX 8: the hidden group's slot keeps its width, and the
        # divider beside it goes too; nothing moves.
        self.two_groups()
        self.open_home()
        self.touch()
        seps = self.rects(".hub-quick-sep")
        groups = self.rects(".hub-quick-grp")
        self.assertEqual(len(seps), 1)
        set_shared("lights")
        self.browser.execute_script("hubViewPoll()")
        sep = self.browser.find_element(By.CSS_SELECTOR, ".hub-quick-sep")
        WebDriverWait(self.browser, 5).until(lambda b: "is-gone" in sep.get_attribute("class"))
        time.sleep(0.4)
        self.assertEqual(float(sep.value_of_css_property("opacity")), 0)
        heat = self.browser.find_element(By.CSS_SELECTOR, '.hub-quick-grp[data-plugin="heat"]')
        self.assertEqual(float(heat.value_of_css_property("opacity")), 0)
        lights = self.browser.find_element(By.CSS_SELECTOR, '.hub-quick-grp[data-plugin="lights"]')
        self.assertEqual(float(lights.value_of_css_property("opacity")), 1)
        self.assertEqual(self.rects(".hub-quick-sep"), seps)
        self.assertEqual(self.rects(".hub-quick-grp"), groups)

    def empty_home_overflow(self, width, height):
        from BlackDiamondHub import views

        for name, value in (("tiles_for_mode", []), ("lodge_card", None)):
            patcher = mock.patch.object(views, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride",
                                     {"width": width, "height": height, "deviceScaleFactor": 1,
                                      "mobile": width < 600})
        self.addCleanup(self.browser.execute_cdp_cmd, "Emulation.clearDeviceMetricsOverride", {})
        self.browser.get(f"{self.live_server_url}/")
        wait_for_paint(self.browser)
        self.browser.find_element(By.ID, "hub-empty")
        time.sleep(1.5)  # scrollhint.js rescans every second
        return self.browser.execute_script(
            "var e = document.scrollingElement; return [e.scrollHeight - e.clientHeight,"
            " document.querySelectorAll('.hub-scroll-hint.on').length, window.innerWidth]")

    def test_r3_ux7_empty_home_has_no_scroll_chevron_on_a_phone(self):
        # Round 3, UX 7: nothing to scroll on the empty guest home, so no chevron.
        extra, hints, inner = self.empty_home_overflow(390, 844)
        self.assertEqual(inner, 390)
        self.assertLessEqual(extra, 0, "the empty home overflows the phone screen")
        self.assertEqual(hints, 0)

    def test_r3_ux7_empty_home_has_no_scroll_chevron_on_the_wall_screen(self):
        extra, hints, _inner = self.empty_home_overflow(1920, 1080)
        self.assertLessEqual(extra, 0)
        self.assertEqual(hints, 0)

    def test_ux1_a_hidden_app_leaves_empty_slots_and_nothing_moves(self):
        # UX condition 1: the gone tile and quick-action button keep their
        # space (empty, untappable) so nothing slides under a finger.
        self.two_groups()
        self.open_home()
        self.touch()  # keep the reload off while we look
        tiles, buttons = self.rects(".hub-tile[data-plugin]"), self.rects(".hub-quick-btn[data-id]")
        self.assertIn("heat/warm", [b[0] for b in buttons])
        set_shared("lights")
        self.browser.execute_script("hubViewPoll()")
        gone_tile = self.browser.find_element(By.CSS_SELECTOR, '.hub-tile[data-plugin="heat"]')
        WebDriverWait(self.browser, 5).until(lambda b: "is-gone" in gone_tile.get_attribute("class"))
        button = self.browser.find_element(By.CSS_SELECTOR, '.hub-quick-btn[data-id="heat/warm"]')
        self.assertIn("is-gone", button.get_attribute("class"))
        self.assertFalse(button.is_enabled())
        self.assertEqual(self.browser.find_element(
            By.CSS_SELECTOR, '.hub-quick-btn[data-id="lights/on"]').get_attribute("class").count("is-gone"), 0)
        time.sleep(0.4)  # past the 200 ms fade
        self.assertEqual(float(gone_tile.value_of_css_property("opacity")), 0)
        self.assertEqual(self.rects(".hub-tile[data-plugin]"), tiles)
        self.assertEqual(self.rects(".hub-quick-btn[data-id]"), buttons)
        self.assertTrue(self.still_here())

    def test_a_hidden_tile_goes_at_once_and_the_page_reloads_when_idle(self):
        self.open_home()
        tile = self.browser.find_element(By.CSS_SELECTOR, '.hub-tile[data-plugin="heat"]')
        set_shared("lights")
        self.browser.execute_script("hubViewPoll()")
        WebDriverWait(self.browser, 5).until(lambda b: "is-gone" in tile.get_attribute("class"))
        self.assertEqual(tile.get_attribute("aria-hidden"), "true")
        self.assertIsNone(tile.get_attribute("href"))
        WebDriverWait(self.browser, 15).until(lambda b: not self.still_here())
        WebDriverWait(self.browser, 10).until(
            lambda b: b.execute_script("return document.readyState") == "complete")
        self.assertFalse(self.browser.find_elements(By.CSS_SELECTOR, '.hub-tile[data-plugin="heat"]'))

    def gone_at_once(self, plugin="heat"):
        """R-7: the hidden app's tile goes right away, even while the reload waits."""
        tile = self.browser.find_element(By.CSS_SELECTOR, f'.hub-tile[data-plugin="{plugin}"]')
        WebDriverWait(self.browser, 3).until(lambda b: "is-gone" in tile.get_attribute("class"))
        self.assertIsNone(tile.get_attribute("href"))
        self.assertTrue(self.still_here())

    def test_a_recent_touch_defers_the_reload(self):
        self.open_home()
        self.touch()
        set_shared("lights")
        self.browser.execute_script("hubViewPoll()")
        self.gone_at_once()
        for _ in range(7):  # keep touching for ~7 s: no reload
            time.sleep(1)
            self.touch()
        self.assertTrue(self.still_here())
        time.sleep(5)  # 5 s after the last touch: still inside the 10 s
        self.assertTrue(self.still_here())
        WebDriverWait(self.browser, 10).until(lambda b: not self.still_here())

    def test_an_open_pop_up_blocks_the_reload(self):
        self.open_home()
        self.browser.execute_script(
            "BDHAlerts.show({key: 'k', title: 'Door', embed_url: '/hub/api/alerts/sample/', ttl: 120})")
        set_shared("lights")
        self.browser.execute_script("hubViewPoll()")
        self.gone_at_once()
        time.sleep(13)  # past the 10 s idle wait
        self.assertTrue(self.still_here())
        self.browser.execute_script("BDHAlerts.close()")
        WebDriverWait(self.browser, 5).until(lambda b: not self.still_here())
