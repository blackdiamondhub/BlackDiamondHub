"""The burn-in shift (display/static/display/saver.js) moves the page on a schedule,
never on a page load: the top bar jumped a few pixels on every navigation, signing in
and out among them, because each page picked a new offset.

One offset per tab (sessionStorage), restored in <head> before the first paint, and
picked again every BURN_EVERY_MS. Driven by a fake clock here, not by waiting.
"""
import re
from unittest.mock import patch

from django.test import TestCase, tag

from display.options import BY_KEY
from display.templatetags.display_tags import BURN_EVERY_MS, BURN_KEY, BURN_RULES
from tests.selenium_helpers import SeleniumTestCase, wait_for_paint

from . import test_home_edit_ui as home_ui

T0 = 1_900_000_000_000

# Before any page script: Date.now and Math.random read from sessionStorage when the
# test sets them, and saver.js's long timers are kept for the test to run by hand.
FAKE = """
(() => {
    const realNow = Date.now.bind(Date), realRandom = Math.random, realSet = window.setTimeout;
    Date.now = () => { const f = sessionStorage.getItem('fake-now'); return f ? Number(f) : realNow(); };
    Math.random = () => { const f = sessionStorage.getItem('fake-rand'); return f ? Number(f) : realRandom(); };
    window.__timers = [];
    window.setTimeout = function (fn, ms, ...rest) {
        if (typeof fn === 'function' && String(fn).includes('pick()')) { window.__timers.push([fn, ms]); return 0; }
        return realSet.call(window, fn, ms, ...rest);
    };
})();
"""

STATE = """
const d = document.documentElement.style, s = JSON.parse(sessionStorage.getItem(arguments[0]) || 'null');
return {bx: d.getPropertyValue('--bx'), by: d.getPropertyValue('--by'), saved: s,
        shared: localStorage.getItem(arguments[0]), timers: window.__timers.map(t => t[1])};
"""


@tag("selenium")
class BurnInShiftTests(SeleniumTestCase):
    def setUp(self):
        super().setUp()
        self.fake = self.browser.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": FAKE})
        self.addCleanup(self.browser.execute_cdp_cmd, "Page.removeScriptToEvaluateOnNewDocument",
                        {"identifier": self.fake["identifier"]})
        self.browser.get(self.live_server_url + "/accounts/login/")
        self.addCleanup(self.browser.execute_script, "sessionStorage.clear()")

    def at(self, now, rand):
        self.browser.execute_script(
            "sessionStorage.setItem('fake-now', arguments[0]); sessionStorage.setItem('fake-rand', arguments[1])",
            str(now), str(rand))

    def load(self, path="/"):
        self.browser.get(self.live_server_url + path)
        wait_for_paint(self.browser)
        return self.browser.execute_script(STATE, BURN_KEY)

    def test_the_shift_moves_on_schedule_and_not_on_a_page_load(self):
        b = self.browser
        b.execute_script("sessionStorage.removeItem(arguments[0])", BURN_KEY)
        self.at(T0, 0.5)
        first = self.load()
        self.assertEqual(first["saved"], {"x": -3, "y": -3, "at": T0})
        self.assertEqual((first["bx"], first["by"]), ("-3px", "-3px"))
        self.assertEqual(first["timers"], [BURN_EVERY_MS], "the next shift is one period away")
        self.assertIsNone(first["shared"], "per tab: nothing in storage other tabs share")

        # Page loads within the period (sign in, other pages): the same offset, and the
        # next shift still due when the first page said.
        for path, now in (("/accounts/login/", T0 + 60_000), ("/", T0 + BURN_EVERY_MS - 1000)):
            with self.subTest(path=path, now=now):
                self.at(now, 0.0)
                again = self.load(path)
                self.assertEqual(again["saved"], first["saved"])
                self.assertEqual((again["bx"], again["by"]), ("-3px", "-3px"))
                self.assertEqual(again["timers"], [T0 + BURN_EVERY_MS - now])

        # The timer comes due: a new offset, and the one after a period later.
        self.at(T0 + BURN_EVERY_MS, 1.0)
        b.execute_script("window.__timers.shift()[0]()")
        due = b.execute_script(STATE, BURN_KEY)
        self.assertEqual(due["saved"], {"x": -6, "y": -6, "at": T0 + BURN_EVERY_MS})
        self.assertEqual((due["bx"], due["by"]), ("-6px", "-6px"))
        self.assertEqual(due["timers"], [BURN_EVERY_MS])

        # A page loaded after the offset ran out (the tab was away): picked again on load.
        late = T0 + 2 * BURN_EVERY_MS + 5000
        self.at(late, 0.0)
        later = self.load()
        self.assertEqual(later["saved"], {"x": 0, "y": 0, "at": late})
        self.assertEqual((later["bx"], later["by"]), ("0px", "0px"))

    def test_the_page_paints_shifted_from_the_first_frame(self):
        # The offset and the rules that move the page are both in <head>. A stylesheet at the
        # end of <body> applies after the first paint (wall screens also block on a script
        # before it), so the top bar painted at 0 and then jumped. Here that sheet never
        # loads, and the navbar and content are read as the parser adds them, before any
        # deferred script: they must already sit at the saved offset.
        b = self.browser
        b.execute_script("sessionStorage.setItem(arguments[0], arguments[1])",
                         BURN_KEY, '{"x": -4, "y": -5, "at": %d}' % T0)
        self.at(T0 + 1000, 0.0)
        b.execute_cdp_cmd("Network.enable", {})
        b.execute_cdp_cmd("Network.setBlockedURLs", {"urls": ["*/display/saver.css*"]})
        self.addCleanup(b.execute_cdp_cmd, "Network.setBlockedURLs", {"urls": []})
        seen = b.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": """
            window.__first = {};
            const read = {
                '.navbar.fixed-top': el => getComputedStyle(el).translate,
                '.content-wrapper': el => { const c = getComputedStyle(el); return [c.left, c.top].join(' '); },
            };
            new MutationObserver((m, o) => {
                for (const sel in read) {
                    const el = !(sel in window.__first) && document.querySelector(sel);
                    if (el) window.__first[sel] = read[sel](el);
                }
                if (Object.keys(window.__first).length === 2) o.disconnect();
            }).observe(document, {childList: true, subtree: true});
        """})
        self.addCleanup(b.execute_cdp_cmd, "Page.removeScriptToEvaluateOnNewDocument",
                        {"identifier": seen["identifier"]})
        for path in ("/", "/accounts/login/"):
            with self.subTest(path=path):
                self.load(path)
                self.assertEqual(b.execute_script("return window.__first"), {
                    ".navbar.fixed-top": "-4px -5px", ".content-wrapper": "-4px -5px"})
        # A fresh tab has no offset to restore: the kiosk recreates its WebView (empty
        # sessionStorage) after a renderer crash, often under the screensaver. <head> picks
        # the first one too, so that page also paints where it stays.
        with self.subTest(fresh=True):
            b.execute_script("sessionStorage.removeItem(arguments[0])", BURN_KEY)
            self.at(T0, 1.0)
            state = self.load("/")
            self.assertEqual(b.execute_script("return window.__first"), {
                ".navbar.fixed-top": "-6px -6px", ".content-wrapper": "-6px -6px"})
            self.assertEqual(state["saved"], {"x": -6, "y": -6, "at": T0})


# Every frame: where the navbar and the content are, and the page scroll.
RECORD = """
window.__frames = []; window.__stop = false;
(function frame() {
    const n = document.querySelector('nav.navbar').getBoundingClientRect(),
          c = document.querySelector('.content-wrapper').getBoundingClientRect();
    window.__frames.push([n.left, n.top, c.left, c.top, scrollX, scrollY].join(' '));
    if (!window.__stop) requestAnimationFrame(frame);
})();
"""


@tag("selenium")
class SaverWakeTests(SeleniumTestCase):
    """Waking the wall screen (a touch on the screensaver) must not move the page: the
    saver fades away over a page that is already where it stays."""

    # Presses go through the home screen tests' guarded helpers (test_selenium_hold_lint).
    js = home_ui.HomeEditUiTest.js
    arm_if_hold = home_ui.HomeEditUiTest.arm_if_hold
    wait_armed = home_ui.HomeEditUiTest.wait_armed
    touch = home_ui.HomeEditUiTest.touch

    def test_waking_the_saver_with_a_touch_never_moves_the_page(self):
        from selenium.webdriver.support.ui import WebDriverWait

        b = self.browser
        b.set_window_size(1920, 1080)
        b.get(self.live_server_url + "/")
        self.addCleanup(b.execute_script, "sessionStorage.clear()")
        wait_for_paint(b)
        b.execute_script("BDHSaver.show()")
        WebDriverWait(b, 10).until(lambda d: d.execute_script(
            "const r = document.querySelector('.bdh-saver');"
            "return !!r && r.classList.contains('on') && getComputedStyle(r).opacity === '1'"))
        before = b.execute_script("const d = document.documentElement.style;"
                                  "return [d.getPropertyValue('--bx'), d.getPropertyValue('--by')]")
        b.execute_script(RECORD)
        # A finger, as on the wall screen: touch events, which the browser turns into the
        # pointer events the saver wakes on.
        b.execute_cdp_cmd("Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 5})
        self.addCleanup(b.execute_cdp_cmd, "Emulation.setTouchEmulationEnabled", {"enabled": False})
        self.touch("touchStart", 960, 540)
        self.touch("touchEnd")
        # Settled: the saver is gone (display none after its 1.2 s fade), plus a few frames.
        WebDriverWait(b, 10).until(lambda d: d.execute_script(
            "return getComputedStyle(document.querySelector('.bdh-saver')).display === 'none'"))
        n = b.execute_script("return window.__frames.length")
        WebDriverWait(b, 5).until(lambda d: d.execute_script("return window.__frames.length") > n + 10)
        frames = b.execute_script("window.__stop = true; return window.__frames")
        self.assertFalse(b.execute_script("return BDHSaver.isUp()"), "the touch woke the screen")
        self.assertGreater(len(frames), 30)
        self.assertEqual(sorted(set(frames)), [frames[0]], "the page moved while the saver went away")
        self.assertEqual(b.execute_script("const d = document.documentElement.style;"
                                          "return [d.getPropertyValue('--bx'), d.getPropertyValue('--by')]"),
                         before)


class BurnInRestoreTagTests(TestCase):
    def head(self):
        html = self.client.get("/accounts/login/").content.decode()
        return re.search(r"<head>(.*?)</head>", html, re.S).group(1)

    def test_the_restore_is_in_the_head_when_burn_in_is_on(self):
        head = self.head()
        self.assertIn(BURN_RULES, head)
        self.assertIn(f"'{BURN_KEY}'", head)
        self.assertIn("sessionStorage.getItem(k)", head)
        self.assertIn(f"a<{BURN_EVERY_MS}", head)
        self.assertNotIn("localStorage", head)

    def test_no_restore_with_burn_in_off(self):
        off = {**{k: s.default for k, s in BY_KEY.items()}, "burn_in": False}
        with patch("display.options.value", side_effect=off.__getitem__):
            head = self.head()
            self.assertNotIn(BURN_KEY, head)
            self.assertNotIn("--bx", head)
