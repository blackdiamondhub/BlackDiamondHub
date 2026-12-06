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
GEN2 = "c" * 32
CARD = ".hst-card.ap-left"  # the card (#leftover-data wraps it and a delete's outcome)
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


def row(app_id, state="not_installed", snapshot=False, generation=GEN):
    vols = [{"name": f"bdh-app-{app_id}-data", "role": "data"}]
    if snapshot:
        vols.append({"name": f"bdh-app-{app_id}-data-snap", "role": "snapshot"})
    return {"app_id": app_id, "generation": generation, "state": state, "volumes": vols}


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
        self.outcomes = []  # what the next deletes answer (default: deleted)

        def delete(app_id, generation, by=""):
            self.calls.append((app_id, generation))
            time.sleep(self.delay)
            outcome = self.outcomes.pop(0) if self.outcomes else "deleted"
            if outcome == "partial":  # the snapshot went; the data is listed again with a new generation
                self.rows = [row(app_id, state="partly_deleted", generation=GEN2) if r["app_id"] == app_id else r
                             for r in self.rows]
                return services.DataDeleted("partial", [f"bdh-app-{app_id}-data-snap"],
                                            [{"name": f"bdh-app-{app_id}-data", "reason_code": "driver"}])
            if outcome == "unknown":
                return services.DataDeleted("unknown")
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
        self.assertTrue(all(label == "Deleting\u2026" for _s, _d, label in pending), log)  # UX
        self.assertEqual(states[states.index("pending"):], ["pending"] * len(pending), log)  # until unload
        WebDriverWait(self.browser, 10).until(
            lambda d: d.execute_script("return document.getElementById('ap-leftover').dataset.loaded === '1'"))
        self.assertEqual(self.browser.find_elements(By.CSS_SELECTOR, CARD), [])
        self.assertTrue(self.browser.current_url.endswith("#leftover-data"))

    def test_the_card_shows_only_with_rows_or_a_failed_check(self):
        self.rows = []
        self.open()
        self.assertEqual(self.browser.find_elements(By.CSS_SELECTOR, CARD), [])
        self.status = "error"
        self.open()
        card = self.browser.find_element(By.CSS_SELECTOR, CARD)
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
        card = self.browser.find_element(By.CSS_SELECTOR, CARD)
        self.assertLessEqual(btn.rect["x"] + btn.rect["width"], card.rect["x"] + card.rect["width"] + 0.5)
        self.assertIn("Partly deleted", card.text)
        self.assertLessEqual(*self.browser.execute_script(
            "const e = document.scrollingElement; return [e.scrollWidth, e.clientWidth]"), "the page scrolls sideways")
        ActionChains(self.browser).release().perform()

    # --- #477 final round (reviewer R1, R3, R4; UX 3, 4, 7) ---

    def phone(self):
        self.browser.set_window_size(*PHONE)
        got = self.browser.execute_script("return [document.documentElement.clientWidth, innerHeight]")
        if got != list(PHONE):
            self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride",
                                         {"width": PHONE[0], "height": PHONE[1], "deviceScaleFactor": 1,
                                          "mobile": False})
            self.addCleanup(self.browser.execute_cdp_cmd, "Emulation.clearDeviceMetricsOverride", {})

    def hold_through(self, btn):
        """A full hold that posts; returns once the next page is back and its card is loaded."""
        self.browser.execute_script("window.__before = 1")
        with self.held(btn):
            time.sleep(1.5 + 0.6)
        WebDriverWait(self.browser, 10).until(
            lambda d: d.execute_script("const s = document.getElementById('ap-leftover');"
                                       "return !window.__before && !!s && s.dataset.loaded === '1'"))
        time.sleep(0.3)  # the landing scroll after the card fills in

    IN_VIEW = """
        const r = arguments[0].getBoundingClientRect();
        const bar = document.querySelector('.navbar');
        const top = bar ? bar.getBoundingClientRect().bottom : 0;
        return [r.top >= top - 0.5 && r.bottom <= innerHeight + 0.5, Math.round(r.top), Math.round(r.bottom),
                innerHeight, scrollY];
    """

    def assert_in_view(self, el):
        got = self.browser.execute_script(self.IN_VIEW, el)
        self.assertTrue(got[0], f"not in view: {got}")

    def on_every_page(self, script):
        """Run ``script`` in each page this test opens, before the page's own scripts."""
        got = self.browser.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": script})
        self.addCleanup(self.browser.execute_cdp_cmd, "Page.removeScriptToEvaluateOnNewDocument",
                        {"identifier": got["identifier"]})

    def test_after_a_delete_the_outcome_is_in_view_on_a_phone(self):
        # R1: the page comes back to the outcome, above the card, on a phone; with rows left
        # (a partial) and with none (deleted), and a retry posts the refreshed generation.
        self.rows = [row("shuttle"), row("hello", snapshot=True)]
        self.outcomes = ["partial", "deleted"]
        self.phone()
        self.on_every_page(SPACER)
        self.open()
        btn = self.button("hello")
        self.browser.execute_script("arguments[0].scrollIntoView({block: 'center'})", btn)
        self.hold_through(btn)
        msg = WebDriverWait(self.browser, 10).until(lambda d: d.find_element(By.CSS_SELECTOR, "#ap-leftover-msg .hst-note"))
        self.assertIn("Only some of Hello data was deleted.", msg.text)
        self.assertGreater(self.browser.execute_script(SCROLLED), 0, "the page didn't need a scroll")
        self.assert_in_view(msg)
        self.assertEqual(self.browser.find_element(
            By.CSS_SELECTOR, '.ap-left-del[action$="/leftover/hello/delete/"] input[name="generation"]')
            .get_attribute("value"), GEN2)
        # Retry: the refreshed generation goes, and the outcome is in view again with no Hello row left.
        self.rows = [r for r in self.rows if r["app_id"] == "hello"]
        self.browser.execute_script("arguments[0].scrollIntoView({block: 'center'})", self.button("hello"))
        self.hold_through(self.button("hello"))
        self.assertEqual(self.calls, [("hello", GEN), ("hello", GEN2)])
        msg = WebDriverWait(self.browser, 10).until(lambda d: d.find_element(By.CSS_SELECTOR, "#ap-leftover-msg .hst-note"))
        self.assertEqual(msg.text, "Hello data deleted.")
        self.assertEqual(self.browser.find_elements(By.CSS_SELECTOR, CARD), [])  # no rows left: no card
        self.assert_in_view(msg)

    def test_a_link_to_the_card_shows_it_checking_at_once_then_fills_it_in(self):
        # UX 7: opened at #leftover-data the card is there before the list (which is slow here),
        # in view; without the anchor the slot stays empty until the list comes.
        real = services.Leftovers

        def slow(*a, **kw):
            time.sleep(2.5)
            return real(self.status, list(self.rows))
        self.patch("hub_settings.apps_views.services.leftover_data", side_effect=slow)
        self.phone()
        url = self.live_server_url + reverse("hub_settings_apps")
        self.browser.get("about:blank")
        self.browser.get(url + "#leftover-data")
        card = self.browser.find_element(By.CSS_SELECTOR, CARD)  # straight away
        self.assertIn("Checking for leftover data\u2026", card.text)
        self.assertFalse(self.browser.execute_script("return document.getElementById('ap-leftover').dataset.loaded"))
        self.assert_in_view(card)
        btn = self.button("hello")  # filled in
        self.assertNotIn("Checking", self.browser.find_element(By.CSS_SELECTOR, CARD).text)
        self.assert_in_view(self.browser.find_element(By.CSS_SELECTOR, CARD + " h3"))
        self.assertTrue(btn.is_displayed())
        self.browser.get("about:blank")
        self.browser.get(url)
        self.assertEqual(self.browser.find_element(By.ID, "ap-leftover").get_attribute("innerHTML"), "")
        self.button("hello")

    def test_a_sign_in_page_is_never_put_in_the_card(self):
        # R3: the card's fetch may end at a sign-in page (a 200 after a redirect) or any other
        # page; only the card's own reply goes in, anything else is "couldn't check".
        for redirected in (True, False):
            with self.subTest(redirected=redirected):
                self.on_every_page("""
                    (function () {
                        const real = window.fetch;
                        window.__leftoverInit = null;
                        window.fetch = function (url, init) {
                            if (!String(url).includes('/settings/apps/leftover/')) return real.apply(this, arguments);
                            window.__leftoverInit = init || null;
                            const r = new Response('<form id="stub-login"><input name="password"></form>',
                                                   {status: 200, headers: {'Content-Type': 'text/html'}});
                            Object.defineProperty(r, 'redirected', {value: %s});
                            return Promise.resolve(r);
                        };
                    })();
                """ % ("true" if redirected else "false"))
                self.open()
                card = self.browser.find_element(By.CSS_SELECTOR, CARD)
                self.assertIn("Couldn\u2019t check for leftover data just now.", card.text)
                self.assertEqual(self.browser.find_elements(By.ID, "stub-login"), [])
                self.assertEqual(self.browser.find_elements(By.CSS_SELECTOR, "#ap-leftover input[name=password]"), [])
                self.assertEqual(self.browser.execute_script("return window.__leftoverInit.redirect"), "error")

    LABEL = """
        const b = arguments[0], l = b.querySelector('.lbl'), f = b.closest('form');
        const br = b.getBoundingClientRect(), lr = l.getBoundingClientRect(), fr = f.getBoundingClientRect();
        const name = b.closest('.ap-left-row').querySelector(':scope > .lbl').getBoundingClientRect();
        const range = document.createRange();
        range.selectNodeContents(l);
        const lines = new Set([...range.getClientRects()].map(r => Math.round(r.top))).size;
        return {hold: br.width, form: fr.width, name: name.width, lines: lines,
                clipped: l.scrollWidth > l.clientWidth + 0.5 || lr.left < br.left - 0.5 || lr.right > br.right + 0.5};
    """

    def test_holds_fill_their_row_on_a_phone(self):
        # R4: under 600 px the hold is the width of its form, with a short or a long name, uncut.
        self.rows = [row("shuttle"), row("hello")]
        self.phone()
        self.open()
        for app_id in ("hello", "shuttle"):
            with self.subTest(app_id):
                got = self.browser.execute_script(self.LABEL, self.button(app_id))
                self.assertAlmostEqual(got["hold"], got["form"], delta=1, msg=got)
                self.assertFalse(got["clipped"], got)

    def test_wall_holds_stop_at_360_and_wrap_a_long_name(self):
        # UX 3: above 600 px a hold is at most ~360 px, its label wraps centred, and the name
        # column is at least as wide; a short name stays on one line.
        self.rows = [row("shuttle"), row("hello")]
        self.open()
        long, short = (self.browser.execute_script(self.LABEL, self.button(a)) for a in ("shuttle", "hello"))
        self.assertLessEqual(long["hold"], 362, long)
        self.assertGreater(long["lines"], 1, long)
        self.assertGreaterEqual(long["name"], long["hold"] - 0.5, long)
        self.assertFalse(long["clipped"], long)
        self.assertEqual(short["lines"], 1, short)
        self.assertFalse(short["clipped"], short)
        self.assertEqual(self.browser.execute_script(
            "return getComputedStyle(arguments[0].querySelector('.lbl')).textAlign", self.button("shuttle")), "center")

    def test_no_gap_before_the_full_stop_after_a_link(self):
        # UX 4: "...check again." - the link has no side padding, so the stop sits against it; its touch
        # target is a 48x48 ::after overlay, which doesn't grow the line.
        self.outcomes = ["unknown"]
        self.open()
        self.hold_through(self.button())
        gap = self.browser.execute_script("""
            const a = document.querySelector('#ap-leftover-msg a.ap-msg-link');
            const t = a.nextSibling, r = document.createRange();
            r.setStart(t, 0); r.setEnd(t, 1);
            return [t.textContent[0], r.getBoundingClientRect().left - a.getBoundingClientRect().right,
                    getComputedStyle(a, '::after').height, getComputedStyle(a).paddingTop];
        """)
        self.assertEqual(gap[0], ".")
        self.assertLess(abs(gap[1]), 1, gap)
        self.assertEqual(gap[2], "48px")  # the tall touch target stays
        self.assertEqual(gap[3], "0px")  # ...without padding that grows the line

    def test_the_link_hit_area_is_48px_and_the_line_is_no_taller(self):
        # A message link (a.ap-msg-link) is a 48x48 touch target through an ::after overlay, so the
        # line it sits in is exactly as tall as the same line with plain text in its place.
        self.outcomes = ["unknown"]
        self.open()
        self.hold_through(self.button())
        got = self.browser.execute_script("""
            const a = document.querySelector('#ap-leftover-msg a.ap-msg-link');
            a.scrollIntoView({block: 'center'});
            const r = a.getBoundingClientRect(), cx = (r.left + r.right) / 2, cy = (r.top + r.bottom) / 2;
            const w = Math.max(r.width, 48) / 2 - 1, hits = [];
            for (const [dx, dy] of [[0, -23], [0, 23], [-w, 0], [w, 0]]) {
                const e = document.elementFromPoint(cx + dx, cy + dy);
                hits.push(e === a || a.contains(e));
            }
            const p = a.parentElement, withLink = p.getBoundingClientRect().height;
            const s = document.createElement('span');
            s.textContent = a.textContent;
            a.replaceWith(s);
            const plain = p.getBoundingClientRect().height;
            s.replaceWith(a);
            return {hits: hits, withLink: withLink, plain: plain};
        """)
        self.assertEqual(got["hits"], [True] * 4, got)
        self.assertEqual(got["withLink"], got["plain"], got)

# How far the page (or the box it scrolls in) is scrolled.
SCROLLED = "return Math.max(scrollY, ...[...document.querySelectorAll('*')].map(e => e.scrollTop))"

# Pads the page above the Leftover data slot, as many installed apps would (added before the
# page's own scripts run on DOMContentLoaded, so its landing scroll sees it).
SPACER = """
document.addEventListener('DOMContentLoaded', function () {
    const at = document.getElementById('leftover-data');
    if (!at) return;
    const s = document.createElement('div');
    s.style.height = '1600px';
    at.before(s);
});
"""
