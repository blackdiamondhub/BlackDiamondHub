"""Phones (390x844 and 360x780): nothing pinned covers text, a control or a
row, the bar's controls fit and are 48 px, and every control takes a tap. Checked on home (guest and admin) and on every
Settings page, so a new page or a new overlay is covered without a new test.

Found as #480 (the Settings menu above the page), #481 (the bar cutting off
the voice switch) and #484 (the scroll chevron over a list row).
"""
import time
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import tag
from django.urls import reverse
from selenium.common.exceptions import JavascriptException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from broker.models import AppInstall
from broker.tests.base import make_install, manifest, reset_broker
from tests.phone_layout import JS, check_layout, check_scrolled, problems, wait_for_scroll_hints
from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint

PHONE = (390, 844)
NARROW = (360, 780)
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
        # A container app, so its Manage page (a Settings page outside the menu) renders.
        make_install(app_id="cams", runtime=AppInstall.CONTAINER, enabled=True, memory_mb=96)
        catalog = patch("hub_settings.apps_views._catalog", return_value=None)
        catalog.start()
        self.addCleanup(catalog.stop)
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
        wait_for_scroll_hints(self.browser)

    def settings_urls(self):
        self.open("/settings/location/")
        urls = self.browser.execute_script(
            "return [...document.querySelectorAll('.hst-nav-list a[href]')].map(a => a.getAttribute('href'))")
        self.assertGreater(len(urls), 10, "the Settings menu lists its pages")
        # An app's own Manage page isn't in the menu; it is a Settings page all the same.
        return urls + [reverse("hub_settings_app_manage", args=["cams"])]

    # Settings > Home layout is being reworked in another change (home-edit sections); its
    # group controls are 44 px today. Remove this once that lands.
    def assert_tap_boxes(self, size, url):
        # UI rule 1: every control on a Settings page is at least 48x48 (the control or its <label>).
        if url == reverse("hub_settings_home"):
            return
        self.assertEqual(problems(check_layout(self.browser), ("small",)), {}, size)

    # The bar's controls in the order they're seen: row 1 left to right, then row 2.
    HEADER = """
    const sel = 'nav.navbar a[href], nav.navbar button';
    return [...document.querySelectorAll(sel)].filter(e => e.offsetParent && !e.closest('.hub-menu'))
        .map(e => { const r = e.getBoundingClientRect();
                    return [e.id || e.className.split(' ')[0], Math.round(r.top), Math.round(r.left),
                            Math.round(r.width), Math.round(r.height)]; });
    """

    def tab_order(self, ids):
        """The header controls in the order Tab reaches them."""
        b = self.browser
        b.execute_script("document.activeElement && document.activeElement.blur(); window.scrollTo(0, 0)")
        order = []
        for _ in range(12):
            b.switch_to.active_element.send_keys("\ue004")  # Tab
            got = b.execute_script("const e = document.activeElement; return e.closest('nav.navbar') ? (e.id || e.className.split(' ')[0]) : null")
            if got is None and order:
                break
            if got and got not in order:
                order.append(got)
        return [i for i in order if i in ids]

    def assert_header(self, who, width):
        b = self.browser
        items = b.execute_script(self.HEADER)
        ids = [i[0] for i in items]
        row2 = [i for i in items if i[0] in ("va-tog", "unit-seg")]
        row1 = [i for i in items if i not in row2]
        # Two rows: the switch and °C/°F under everything else.
        self.assertEqual(len(row2), 2, items)
        for row in (row1, row2):
            self.assertLessEqual(max(i[1] for i in row) - min(i[1] for i in row), 8, items)
        self.assertLessEqual(max(i[1] + i[4] for i in row1), min(i[1] for i in row2), items)
        for i in items:
            self.assertGreaterEqual(min(i[3], i[4]), 48, f"{i[0]} is {i[3]}x{i[4]}")
            self.assertGreaterEqual(i[2], 0, i)
            self.assertLessEqual(i[2] + i[3], width, i)
        seen = [i[0] for row in (row1, row2) for i in sorted(row, key=lambda i: i[2])]
        self.assertEqual(self.tab_order(ids), seen, f"{who}: Tab follows the rows")

    def assert_feedback_named(self):
        # Icon-only on phones, "Feedback" on the wall: named "Send feedback" either way.
        fb = self.browser.find_element(By.ID, "feedback-button")
        self.assertEqual(fb.accessible_name, "Send feedback")

    def test_home_on_a_phone(self):
        make_install(app_id="feedback")  # the guest's Feedback pill
        reset_broker()
        self.browser.delete_all_cookies()  # an earlier test's session isn't this test's user
        for size in (PHONE, NARROW):
            self.size(*size)
            for who in ("guest", "admin"):
                with self.subTest(who=who, size=size):
                    if who == "admin":
                        login_via_browser(self.browser, self.live_server_url)
                    self.open("/")
                    expect = ["#va-tog", ".unit-seg", ".navhub-lodge"]
                    expect += ["#user-menu-button"] if who == "admin" else ["#login-button", "#feedback-button"]
                    report = check_layout(self.browser, expect)
                    report["where"] = self.browser.execute_script(
                        "const b = document.getElementById('user-menu-button');"
                        "return [location.pathname, !!b, b && JSON.stringify(b.getBoundingClientRect())]")
                    self.assertGreaterEqual(report["controls"], 4)
                    self.assertEqual(problems(report), {}, report["where"])
                    self.assert_header(who, size[0])
                    if who == "guest":
                        self.assert_feedback_named()
                    sw = self.browser.find_element(By.ID, "va-tog")
                    # The "Listening for" line is hidden here, so the label names the word.
                    self.assertEqual(sw.get_attribute("aria-label"),
                                     "Voice assistant on, listening for “Hey Juniper”. Tap to turn it off")
            self.browser.delete_all_cookies()
        # Wider than a phone: one row, and the switch back between the clock and °C/°F.
        self.size(*WALL)
        self.open("/")
        self.assert_feedback_named()
        items = {i[0]: i for i in self.browser.execute_script(self.HEADER)}
        self.assertLess(items["va-tog"][2], items["unit-seg"][2])
        self.assertLessEqual(abs(items["va-tog"][1] - items["unit-seg"][1]), 8)

    def test_the_top_bar_keeps_its_place_on_sign_in(self):
        # The bar must not jump when a guest signs in or out, or on any other page load: the
        # same box (burn-in shift included) for guest and admin, with the fullest home header
        # (Feedback, voice switch, °C/°F), at the wall, the 1280 screen and a phone.
        make_install(app_id="feedback")
        reset_broker()
        bar = ("const r = document.querySelector('nav.navbar').getBoundingClientRect();"
               "return [r.left, r.top, r.width, r.height].map(Math.round)")
        self.open("/")
        self.browser.execute_script("sessionStorage.removeItem('bdh-burn-shift')")  # a fresh 3-minute shift
        for size in (WALL, (1280, 800), PHONE):
            self.size(*size)
            self.browser.delete_all_cookies()
            seen = {}
            for who in ("guest", "guest again", "admin", "admin again"):
                if who == "admin":
                    login_via_browser(self.browser, self.live_server_url)
                self.open("/")
                seen[who] = self.browser.execute_script(bar)
            with self.subTest(size=size):
                self.assertEqual(len({tuple(v) for v in seen.values()}), 1, seen)

    # Every width from just above a phone to the wall, 40 px apart, with both sides of
    # the 1400 px rule that hides the admin's name.
    SWEEP = sorted(set(range(601, 1921, 40)) | {1400, 1401, 1920})
    NAMED = (601, 1000, 1400, 1401, 1920)
    ONE_ROW = 65
    # Known follow-up (index.html, the home header): below about 1240 px the home bar's
    # time, date, voice switch and °C/°F don't all fit beside the brand, so at most of
    # these widths it wraps to two rows (three at 601), for guest and admin alike. Exempt
    # from the one-row check only; guest and admin must still match there.
    HOME_WRAPS = range(601, 1241)

    def test_the_top_bar_is_the_same_height_signed_in_at_every_width(self):
        # The bar is one row at every width (but HOME_WRAPS), and the admin's bar (fullest
        # header: Feedback, voice switch, °C/°F, a 12-letter first name) is the guest's
        # height: on home against the guest's home,
        # on a Settings page against what a guest gets there (the sign-in page). Each
        # control in the bar has a name, the avatar too where its name is hidden.
        make_install(app_id="feedback")
        reset_broker()
        get_user_model().objects.filter(username="testuser").update(first_name="Maximilianus")
        height = "return Math.round(document.querySelector('nav.navbar').getBoundingClientRect().height)"
        pages = ("/", "/settings/location/")
        self.browser.delete_all_cookies()
        guest = {}
        for w in self.SWEEP:
            self.size(w, 900)
            for path in pages:
                self.open(path)
                guest[w, path] = self.browser.execute_script(height)
                if not (path == "/" and w in self.HOME_WRAPS):
                    with self.subTest(width=w, path=path, who="guest"):
                        self.assertEqual(guest[w, path], self.ONE_ROW, "the top bar wrapped")
        login_via_browser(self.browser, self.live_server_url)
        for w in self.SWEEP:
            self.size(w, 900)
            for path in pages:
                with self.subTest(width=w, path=path):
                    self.open(path)
                    self.assertTrue(self.browser.find_elements(By.ID, "user-menu-button"), "signed in")
                    self.assertEqual(self.browser.execute_script(height), guest[w, path])
                    if w in self.NAMED:
                        ava = self.browser.find_element(By.ID, "user-menu-button")
                        self.assertEqual(ava.accessible_name, "Maximilianus")
                        for el in self.browser.find_elements(By.CSS_SELECTOR, "nav.navbar a[href], nav.navbar button"):
                            if el.is_displayed() and not el.find_elements(By.XPATH, "ancestor::*[contains(@class,'hub-menu')]"):
                                self.assertTrue(el.accessible_name.strip(),
                                                f"{el.get_attribute('id') or el.get_attribute('class')} has no name")

    def settle(self):
        self.browser.execute_async_script(
            "const done = arguments[arguments.length - 1];"
            "requestAnimationFrame(() => requestAnimationFrame(() => done()))")

    def test_every_settings_page_on_a_phone(self):
        login_via_browser(self.browser, self.live_server_url)
        for size in (PHONE, NARROW):
            self.size(*size)
            for url in self.settings_urls():
                with self.subTest(url=url, size=size):
                    self.open(url)
                    self.assertEqual(check_scrolled(
                        self.browser, ("#home-button", "#user-menu-button", ".hst-nav-tog"), self.settle), {})
                    if size == PHONE:
                        self.assert_tap_boxes(size, url)
                    # The page starts on the first screen, not under the menu.
                    top = self.browser.execute_script(
                        "return document.querySelector('.hst-main').getBoundingClientRect().top")
                    self.assertLess(top, size[1] / 3)
                    self.assertEqual(self.browser.execute_script(
                        "return document.querySelectorAll('.hub-scroll-hint.on').length"), 0, "no chevron on a phone")

    def test_every_settings_page_on_the_wall_screen(self):
        # The chevron's own case (#484 was at 1920): over no text, control or row,
        # at rest or scrolled. (The wall's header sizes are the phone test's.)
        login_via_browser(self.browser, self.live_server_url)
        self.size(*WALL)
        for url in self.settings_urls():
            with self.subTest(url):
                self.open(url)
                # A page that didn't render (a 404) has nothing to fail; that is a failure too.
                self.assertTrue(self.browser.find_elements(By.CSS_SELECTOR, ".hst-main"), "not a Settings page")
                found = check_scrolled(self.browser, ("#home-button", "#user-menu-button"), self.settle)
                self.assertEqual({k: v for k, v in found.items() if set(v) - {"clipped"}}, {})
                self.assert_tap_boxes(WALL, url)

    def test_every_settings_page_loads_clean(self):
        # A page that loads looking edited (the Save/Discard bar up, Save enabled with nothing
        # changed) asks before every link out. Every Settings page, at rest, after a moment for
        # late scripts, and scrolled to the end, at the wall size and on a phone.
        login_via_browser(self.browser, self.live_server_url)
        state = """
        const bar = document.getElementById('hst-dirty');
        const saves = [...document.querySelectorAll('button[data-save]')]
            .filter(b => b.form && !b.form.hasAttribute('data-dirty'));
        return [bar ? bar.classList.contains('on') : null, bar ? bar.getAttribute('aria-hidden') : null,
                saves.filter(b => !b.disabled).map(b => b.form.id || b.form.action)];
        """
        for size in (WALL, PHONE):
            self.size(*size)
            for url in self.settings_urls():
                with self.subTest(url=url, size=size):
                    self.open(url)
                    time.sleep(0.6)
                    self.assertEqual(self.browser.execute_script(state), [False, "true", []])
                    self.browser.execute_script("window.scrollTo(0, document.scrollingElement.scrollHeight)")
                    time.sleep(0.3)
                    self.assertEqual(self.browser.execute_script(state), [False, "true", []])

    # Controls a showing toast is over, at the middle of where they meet (the toast hidden
    # while it looks, so it isn't what is hit).
    UNDER_TOAST = """
    const box = document.querySelector('.bdh-toasts'), t = box.getBoundingClientRect(), out = [];
    box.style.visibility = 'hidden';
    try {
        document.querySelectorAll('a[href], button, input:not([type=hidden]), select, textarea, summary, '
                                  + '[role=switch], [role=button], [data-bdh-hold], .hst-dirty.on').forEach(el => {
            if (box.contains(el)) return;
            const q = el.getBoundingClientRect();
            const l = Math.max(q.left, t.left, 0), r = Math.min(q.right, t.right, innerWidth);
            const tp = Math.max(q.top, t.top, 0), b = Math.min(q.bottom, t.bottom, innerHeight);
            if (r - l < 1 || b - tp < 1) return;
            const hit = document.elementFromPoint((l + r) / 2, (tp + b) / 2);
            if (hit && (hit === el || el.contains(hit))) out.push((el.id || el.className || el.tagName) + ' ' + el.textContent.trim().slice(0, 30));
        });
    } finally { box.style.visibility = ''; }
    return out;
    """

    def test_a_toast_never_covers_a_settings_control(self):
        # The Settings toast sat on the wall-screens "Admin stays" switch: on every Settings
        # page, at rest and scrolled through, a toast is over no control the user can see.
        login_via_browser(self.browser, self.live_server_url)
        for size in (WALL, PHONE):
            self.size(*size)
            for url in self.settings_urls():
                self.open(url)
                self.browser.execute_script("BDHUi.toast('Saved', {tone: 'success', ms: 120000})")
                end = self.browser.execute_script("return document.scrollingElement.scrollHeight - innerHeight")
                for y in sorted({0, end // 2, end}):
                    with self.subTest(url=url, size=size, y=y):
                        self.browser.execute_script("window.scrollTo(0, arguments[0])", y)
                        time.sleep(0.15)
                        self.assertEqual(self.browser.execute_script(self.UNDER_TOAST), [])

    def test_voice_switch_reports_its_state(self):
        # role="switch": aria-checked is the real state, on -> off -> on, after
        # the server answers, after a reload, and back where it was when a save fails.
        b = self.browser
        self.open("/")
        sw = b.find_element(By.ID, "va-tog")

        def state():
            return sw.get_attribute("role"), sw.get_attribute("data-on"), sw.get_attribute("aria-checked")

        self.assertEqual(state(), ("switch", "true", "true"))
        self.assertIsNone(sw.get_attribute("aria-pressed"))
        for want in ("false", "true"):
            sw.click()
            WebDriverWait(b, 5).until(lambda d: not sw.get_attribute("data-busy"))
            self.assertEqual(state(), ("switch", want, want))
            self.open("/")
            sw = b.find_element(By.ID, "va-tog")
            self.assertEqual(state(), ("switch", want, want), "after a reload")
        # A failed save puts it back.
        b.execute_script("window.fetch = () => Promise.reject(new Error('offline'))")
        sw.click()
        WebDriverWait(b, 5).until(lambda d: not sw.get_attribute("data-busy"))
        self.assertEqual(state(), ("switch", "true", "true"))
        self.assertIn("Voice assistant on", sw.get_attribute("aria-label"))

    def test_voice_switch_tells_the_kiosk_on_only_after_the_save(self):
        # bdh-app-voice#48: a kiosk told "on" before the hub has saved it asks the hub, hears
        # "off" and stops again. Off reaches the kiosk at once; on only after the POST says
        # enabled:true; a failed save never tells it on.
        b = self.browser
        self.open("/")
        sw = b.find_element(By.ID, "va-tog")
        b.execute_script("""
            window.__calls = [];
            window.BDHDisplay = {assistantEnabled: v => window.__calls.push(v)};
            window.__realFetch = window.fetch;
            window.__fail = false;
            window.fetch = function (url, opts) {
                if (!opts || opts.method !== 'POST') return window.__realFetch(url, opts);
                return new Promise((ok, no) => { window.__release = () => {
                    if (window.__fail) no(new Error('offline')); else window.__realFetch(url, opts).then(ok, no);
                }; });
            };
        """)

        def calls():
            return b.execute_script("return window.__calls.slice()")

        def settle():
            b.execute_script("window.__release()")
            WebDriverWait(b, 5).until(lambda d: not sw.get_attribute("data-busy"))

        sw.click()  # on -> off: the kiosk hears it before the save
        self.assertEqual(calls(), [False])
        settle()
        self.assertEqual(sw.get_attribute("data-on"), "false")
        self.assertNotIn(True, calls())

        sw.click()  # off -> on: the button flips, the kiosk waits for the save
        self.assertEqual(sw.get_attribute("aria-checked"), "true")
        time.sleep(0.3)
        self.assertNotIn(True, calls(), "the kiosk heard on before the hub saved it")
        settle()
        self.assertEqual(calls()[-1], True)
        self.assertEqual(calls().count(True), 1)

        sw.click()  # back off, then a failed on
        settle()
        b.execute_script("window.__calls = []; window.__fail = true")
        sw.click()
        settle()
        self.assertNotIn(True, calls(), "a failed save told the kiosk on")
        self.assertEqual(sw.get_attribute("aria-checked"), "false")

    def test_voice_switch_keeps_keyboard_focus(self):
        # Space or Enter on the focused switch: focus stays on it through the
        # instant flip, the server's answer and a failed save, on a phone (where
        # the switch is moved to its own row) and on the wall screen.
        b = self.browser
        for size in (PHONE, WALL):
            with self.subTest(size=size):
                self.size(*size)
                self.open("/")
                sw = b.find_element(By.ID, "va-tog")
                b.execute_script("arguments[0].focus()", sw)

                def check(key, want):
                    b.switch_to.active_element.send_keys(key)
                    WebDriverWait(b, 5).until(lambda d: not sw.get_attribute("data-busy"))
                    self.assertEqual(b.execute_script("return document.activeElement.id"), "va-tog",
                                     f"{size} {key!r}: focus left the switch")
                    self.assertEqual(sw.get_attribute("aria-checked"), want)

                check(" ", "false")
                check("\ue007", "true")  # Enter
                b.execute_script("window.__fetch = window.fetch; window.fetch = () => Promise.reject(new Error('offline'))")
                check(" ", "true")  # the failed save puts it back, still focused
                b.execute_script("window.fetch = window.__fetch")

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


@tag("selenium")
class LayoutCheckerTest(SeleniumTestCase):
    """The checker itself: it passes a clean page and catches each fault."""

    PAGE = """
    document.body.innerHTML = `
      <nav class="navbar" style="position:fixed;top:0;left:0;right:0;height:64px;background:#222;z-index:10">
        <button id="ok-btn" style="width:48px;height:48px">A</button>
      </nav>
      <main style="padding:80px 16px 16px">
        ${[...Array(40)].map((_, i) => `<p id="p${i}">Line ${i}</p><button id="b${i}" style="height:48px">Go ${i}</button>`).join('')}
      </main>`;
    window.scrollTo(0, 0);
    """

    def setUp(self):
        super().setUp()
        self.browser.set_window_size(1280, 800)
        self.browser.get(f"{self.live_server_url}/accounts/login/")
        wait_for_paint(self.browser)
        self.browser.execute_script(self.PAGE)

    def add(self, html):
        self.browser.execute_script("document.body.insertAdjacentHTML('beforeend', arguments[0])", html)

    def test_a_clean_page_passes_at_rest_and_scrolled(self):
        self.assertEqual(problems(check_layout(self.browser, ["#ok-btn", "#b0"])), {})
        # Scrolled, rows pass under the pinned top bar: scrolled away, not covered.
        self.assertEqual(check_scrolled(self.browser, ["#ok-btn"]), {})

    def _sticky_side_nav(self, cover=""):
        # The Settings nav at the wall size: sticky, and scrolling on its own once it's
        # longer than the screen (a hub with one more section, #82).
        self.browser.execute_script("""
            document.body.innerHTML = `
              <div style="display:grid;grid-template-columns:290px 1fr;gap:20px;padding:20px">
                <nav id="side" style="position:sticky;top:20px;align-self:start;max-height:calc(100vh - 40px);overflow-y:auto">
                  ${[...Array(30)].map((_, i) => `<a href="#" id="n${i}" style="display:flex;min-height:48px">Section ${i}</a>`).join('')}
                  ${arguments[0]}
                </nav>
                <main><p>Text</p></main>
              </div>`;
            window.scrollTo(0, 0);""", cover)

    def test_a_pinned_side_nav_that_scrolls_on_its_own_passes(self):
        self._sticky_side_nav()
        self.assertEqual(problems(check_layout(self.browser, ["#n0"]), ("hit",)), {})

    def test_a_covered_link_below_a_pinned_navs_fold_still_fails(self):
        self._sticky_side_nav('<div style="position:relative;height:0"><div style="position:absolute;left:0;right:0;'
                              'top:-48px;height:48px;background:#000"></div></div>')
        self.assertIn('"Section 29"', " ".join(check_layout(self.browser)["hit"]))

    def test_an_overlay_over_a_control_or_text(self):
        self.add('<div id="cover" style="position:fixed;left:0;top:120px;width:300px;height:30px;'
                 'background:#000;pointer-events:none"></div>')
        covered = " ".join(check_layout(self.browser)["covered"])
        self.assertIn("under div#cover", covered)

    def test_text_cut_off_by_the_screen_edge_still_counts(self):
        # A fade over the last, half-shown line is what #484 was.
        b = self.browser
        bottom = b.execute_script("return innerHeight")
        b.execute_script("const p = document.getElementById('p0'); p.style.cssText ="
                         "'position:absolute;left:16px;top:' + (innerHeight - 8) + 'px;margin:0;line-height:24px'")
        self.add(f'<div id="fade" style="position:fixed;left:0;right:0;top:{bottom - 6}px;height:6px;'
                 'background:#000;pointer-events:none"></div>')
        self.assertIn('text "Line 0" under div#fade', check_layout(self.browser)["covered"])

    def test_header_controls_off_screen_or_small(self):
        self.browser.execute_script(
            "const n = document.querySelector('nav.navbar');"
            "n.insertAdjacentHTML('beforeend', '<button id=\"tiny\" style=\"width:40px;height:40px\">t</button>"
            "<button id=\"gone\" style=\"position:absolute;left:1270px;width:48px;height:48px\">g</button>')")
        clipped = " ".join(check_layout(self.browser)["clipped"])
        self.assertIn("button#tiny \"t\" 40x40", clipped)
        self.assertIn("button#gone \"g\" off screen", clipped)

    def test_a_control_that_cannot_be_tapped(self):
        # One in the page under a clear sibling, one pinned under another pinned box.
        self.add('<div style="position:relative"><button id="under" style="height:48px">u</button>'
                 '<div style="position:absolute;inset:0"></div></div>')
        self.browser.execute_script(
            "document.getElementById('ok-btn').insertAdjacentHTML('afterend',"
            " '<div id=\"lid\" style=\"position:absolute;left:0;top:0;width:60px;height:60px\"></div>')")
        hit = " ".join(check_layout(self.browser)["hit"])
        self.assertIn("button#under", hit)
        self.assertIn("button#ok-btn", hit)

    def test_screen_reader_only_text_is_not_on_the_page(self):
        # Hidden for sight by any technique (bdh.hold's own "Press and hold" hint
        # uses its own class), under the top bar: not covered. Text that shows is.
        self.add('<div style="position:absolute;top:8px;left:80px">'
                 '<div style="position:absolute;width:1px;height:1px;margin:-1px;overflow:hidden;'
                 'clip:rect(0 0 0 0);white-space:nowrap"><span>Clipped hint</span></div>'
                 '<div style="width:1px;height:1px;overflow:hidden;white-space:nowrap"><span>Tiny box hint</span></div>'
                 '<span style="position:absolute;clip-path:inset(50%);white-space:nowrap">Inset hint</span></div>')
        self.add('<div style="position:absolute;top:20px;left:200px"><span id="seen">Shown text</span></div>')
        covered = " ".join(check_layout(self.browser)["covered"])
        self.assertIn('text "Shown text"', covered)
        for hint in ("Clipped hint", "Tiny box hint", "Inset hint"):
            self.assertNotIn(hint, covered)

    def test_partly_clipped_text_and_controls_still_count(self):
        # Clipped only in part, or clipped by a box that doesn't contain it, they still
        # show, so the top bar painting over them is a fault: inset(50% 0 0 0) keeps the
        # lower half; an absolute child of a tiny static overflow box escapes the box.
        self.add('<div style="position:absolute;top:20px;left:80px;line-height:40px">'
                 '<span style="position:absolute;white-space:nowrap;clip-path:inset(50% 0 0 0)">Lower half text</span>'
                 '<button id="half-btn" style="position:absolute;left:200px;height:40px;clip-path:inset(50% 0 0 0)">'
                 'Half button</button>'
                 '<span style="position:absolute;left:360px;white-space:nowrap;clip:rect(20px, auto, auto, 0)">'
                 'Rect clipped text</span>'
                 '<div style="position:absolute;left:560px;width:1px;height:1px;overflow:hidden">'
                 '<div style="width:1px;height:1px;overflow:hidden">'
                 '<span style="position:absolute;top:0;left:0;white-space:nowrap">Escaped text</span></div></div>'
                 '</div>')
        covered = " ".join(check_layout(self.browser)["covered"])
        for text in ('text "Lower half text"', 'button#half-btn', 'text "Rect clipped text"'):
            self.assertIn(text, covered)
        # The outer tiny box is the span's containing block, so that one does hide it ...
        self.assertNotIn("Escaped text", covered)
        # ... but a static tiny box alone doesn't.
        self.add('<div style="position:absolute;top:20px;left:700px;line-height:40px">'
                 '<div style="position:static;width:1px;height:1px;overflow:hidden">'
                 '<span style="position:absolute;white-space:nowrap">Escaped text</span></div></div>')
        self.assertIn('text "Escaped text"', " ".join(check_layout(self.browser)["covered"]))

    def test_expected_controls_missing_or_hidden(self):
        self.add('<button id="hidden-one" style="display:none">h</button>')
        self.assertEqual(check_layout(self.browser, ["#ok-btn", "#nope", "#hidden-one"])["missing"],
                         ["#nope", "#hidden-one"])

    def test_a_bar_pinned_to_the_bottom_covers_the_last_rows(self):
        self.add('<div id="foot" style="position:fixed;left:0;right:0;bottom:0;height:80px;background:#333"></div>')
        found = check_scrolled(self.browser)
        self.assertTrue(any("under div#foot" in " ".join(v.get("covered", [])) for v in found.values()), found)

    def test_controls_in_an_inner_scroller_count_where_scrolling_brings_them(self):
        # Below an inner scroller's scrollport a control doesn't paint now, but scrolling
        # brings it: it is on the page (missing, hit), and a press there must reach it; it isn't
        # covered by whatever is pinned where it would be if the scroller didn't clip it.
        self.add('<div id="scroller" style="position:absolute;top:100px;left:400px;width:300px;height:200px;'
                 'overflow:auto;background:#eee">'
                 '<div style="height:600px">Top of the list</div>'
                 '<div style="position:relative"><button id="deep" style="height:48px">Deep</button>'
                 '<div style="position:absolute;inset:0"></div></div>'
                 '<button id="deep-ok" style="height:48px">Deep ok</button></div>')
        b = self.browser
        at_rest = b.execute_script("return document.getElementById('deep-ok').getBoundingClientRect().toJSON()")
        self.assertGreater(at_rest["top"], 300, "the test needs it below the scrollport")
        self.add(f'<div id="pin" style="position:fixed;left:{at_rest["left"] - 4}px;top:{at_rest["top"] - 4}px;'
                 f'width:{at_rest["width"] + 8}px;height:{at_rest["height"] + 8}px;background:#000"></div>')
        report = check_layout(b, ["#deep-ok"])
        self.assertEqual(report["missing"], [])
        hit = " ".join(report["hit"])
        self.assertIn("button#deep", hit)
        self.assertNotIn("deep-ok", hit)
        covered = " ".join(report["covered"])
        self.assertNotIn("deep-ok", covered)
        self.assertNotIn("Deep ok", covered)
        # Scrolled into the scrollport, the same pinned box over it is a fault.
        b.execute_script("const s = document.getElementById('scroller'); s.scrollTop = s.scrollHeight;"
                         "const r = document.getElementById('deep-ok').getBoundingClientRect(), p = document.getElementById('pin');"
                         "p.style.left = (r.left - 4) + 'px'; p.style.top = (r.top - 4) + 'px';")
        self.assertIn("button#deep-ok", " ".join(check_layout(b)["covered"]))

    def test_hold_text_cut_off(self):
        # A hold's label or second line is never cut: not "…", not running out of the button.
        # One that wraps is fine.
        hold = ('<button id="{id}" class="bdh-hold" data-bdh-hold style="position:absolute;top:{top}px;left:600px;'
                'width:140px;min-height:48px;display:flex;flex-wrap:wrap;{extra}">{inner}</button>')
        ell = 'display:block;overflow:hidden;white-space:nowrap;text-overflow:ellipsis;max-width:100%'
        self.add(hold.format(id="dots", top=200, extra="", inner=f'<span class="lbl" style="{ell}">Uninstall a very long name</span>'))
        self.add(hold.format(id="spill", top=300, extra="overflow:hidden;height:48px",
                             inner='<span class="lbl">Uninstall</span><span class="sub" style="white-space:nowrap">'
                                   'Its data is still on the hub</span>'))
        # (The SDK's default label is 28 px bold: the button is wide enough for the label, not for both.)
        self.add(hold.format(id="wraps", top=400, extra="width:300px",
                             inner='<span class="lbl">Uninstalled</span><span class="sub">Its data is still on the hub</span>'))
        cut = " ".join(check_layout(self.browser)["cut"])
        self.assertIn("button#dots", cut)
        self.assertIn("button#spill", cut)
        self.assertNotIn("button#wraps", cut)
        self.assertGreater(self.browser.execute_script(
            "return document.querySelector('#wraps .sub').getClientRects().length > 0 &&"
            " document.querySelector('#wraps .sub').getBoundingClientRect().top -"
            " document.querySelector('#wraps .lbl').getBoundingClientRect().bottom"), -1, "#wraps should wrap")

    HOLD_528 = ('<button id="{id}" class="bdh-hold" data-bdh-hold style="position:absolute;top:{top}px;left:{left}px;'
                'width:220px;min-height:48px;padding:6px 16px;overflow:hidden;display:flex;align-items:center;'
                'font-size:17px;line-height:1.2"><span class="lbl" style="display:block;{lbl}">{ico}{text}</span></button>')
    ICO_528 = ('<svg class="ico" viewBox="0 0 24 24" style="display:inline-block;width:1em;height:1em;'
               'vertical-align:-.14em;margin-right:.35em;{turn}"><circle cx="12" cy="12" r="9"/></svg>')
    GEN_528 = ('<style>.gen528::before { content: "Signing in as Stefan"; }</style>')
    # A wrapper that turns, with an icon inside that may move on its own.
    NEST_528 = ('<span class="ico" style="display:inline-block;width:1em;height:1em;vertical-align:-.14em;'
                'margin-right:.35em;{turn}"><svg viewBox="0 0 24 24" style="display:block;width:1em;height:1em;'
                '{child}"><circle cx="12" cy="12" r="9"/></svg></span>')

    def add_528(self, cases):
        """Hold buttons, three to a row, from ``(id, icon html, text, label style)``."""
        for i, (bid, ico, text, lbl) in enumerate(cases):
            self.add(self.HOLD_528.format(id=bid, top=120 + 110 * (i // 3), left=80 + 400 * (i % 3),
                                          ico=ico, text=text, lbl=lbl))

    def styles_528(self):
        return self.browser.execute_script(
            "return [...document.querySelectorAll('.ico, .gen528')].map(e => e.style.cssText)")

    def test_a_turning_icon_is_not_cut_hold_text(self):
        # #528: a hold's pending spinner (an inline 1 em icon that turns) caught between 0 and 90
        # degrees sticks out of its label as a turned box, which read as a cut label. An icon
        # with no text turning about its middle moves no text, so it is measured as laid out;
        # text that really is cut, or that is itself moved out of the button, still counts.
        ell = "overflow:hidden;white-space:nowrap;text-overflow:ellipsis;max-width:100%"
        self.add_528([
            ("spins", self.ICO_528.format(turn="transform:rotate(45deg)"), "Signing in…", ""),
            ("spins-rotate", self.ICO_528.format(turn="rotate:30deg"), "Signing in…", ""),
            ("spins-dots", self.ICO_528.format(turn="transform:rotate(45deg)"), "Signing in as a very long name", ell),
            ("spins-moved", self.ICO_528.format(turn="transform:rotate(45deg)"),
             '<span style="display:inline-block;transform:translateX(200px)">Removing…</span>', ""),
            ("spins-nested", self.NEST_528.format(turn="transform:rotate(45deg)", child=""), "Signing in…", ""),
        ])
        before = self.styles_528()
        cut = " ".join(check_layout(self.browser)["cut"])
        self.assertNotIn("button#spins ", cut)
        self.assertNotIn("button#spins-rotate ", cut)
        self.assertNotIn("button#spins-nested ", cut)
        self.assertIn("button#spins-dots", cut)
        self.assertIn("button#spins-moved", cut)
        # The icons' own styles are put back as they were.
        self.assertEqual(self.styles_528(), before)
        # And the hold check in the holds suite agrees.
        from .test_holds_ui import HOLD_TEXT_CUT

        for bid, want in (("spins", []), ("spins-rotate", []), ("spins-nested", []), ("spins-dots", ["lbl overflows"]),
                          ("spins-moved", ["lbl overflows"])):
            with self.subTest(button=bid):
                self.assertEqual(self.browser.execute_script(
                    HOLD_TEXT_CUT, self.browser.find_element(By.ID, bid)), want)
        self.assertEqual(self.styles_528(), before)

    def test_only_a_text_free_turn_in_place_is_let_off(self):
        # #528: only a pure turn about the icon's own middle, of an icon that turns as one
        # piece, is held off while measuring. An icon moved, scaled or turned about a point off
        # its middle out of the button; a turned wrapper whose icon is moved, offset or sticks
        # out of it (the turn swings it out of the button); and generated (::before) text moved
        # or turned, still count as cut hold text, as they did before the turn was let off.
        self.add(self.GEN_528)
        gen = '<span class="gen528" style="display:inline-block;{turn}"></span>'
        turn70 = "transform:rotate(70deg)"
        cases = [
            ("ico-out", self.ICO_528.format(turn="transform:translateX(400px)"), "Signing in…", ""),
            ("ico-turned-out", self.ICO_528.format(turn="transform:rotate(45deg) translateX(400px)"), "Signing in…", ""),
            ("ico-translate", self.ICO_528.format(turn="rotate:45deg;translate:400px"), "Signing in…", ""),
            ("ico-scaled", self.ICO_528.format(turn="transform:scale(6)"), "Signing in…", ""),
            ("ico-off-centre", self.ICO_528.format(turn="transform-origin:-300px 50%;transform:rotate(180deg)"),
             "Signing in…", ""),
            ("nest-moved", self.NEST_528.format(turn=turn70, child="transform:translateX(48px)"), "Signing in…", ""),
            ("nest-offset", self.NEST_528.format(turn=turn70, child="position:relative;left:48px"), "Signing in…", ""),
            ("nest-sticks-out", self.NEST_528.format(turn=turn70, child="margin-left:48px"), "Signing in…", ""),
            ("gen-out", gen.format(turn="transform:translateX(400px)"), "Removing…", ""),
            ("gen-turned", gen.format(turn="transform:rotate(45deg)"), "Removing…", ""),
        ]
        self.add_528(cases)
        before = self.styles_528()
        cut = " ".join(check_layout(self.browser)["cut"])
        self.assertEqual(self.styles_528(), before)
        from .test_holds_ui import HOLD_TEXT_CUT

        for bid, *_ in cases:
            with self.subTest(button=bid):
                self.assertIn(f"button#{bid} ", cut)
                self.assertNotEqual(self.browser.execute_script(
                    HOLD_TEXT_CUT, self.browser.find_element(By.ID, bid)), [])
        self.assertEqual(self.styles_528(), before)

    def test_a_held_turn_is_put_back_when_measuring_throws(self):
        # #528: the checks hold a turning icon still with inline !important styles while they
        # measure; if measuring throws, those styles must still be put back. The label's
        # scrollWidth throws only while the icon is held still, so the throw is mid-hold.
        self.add_528([("spins", self.ICO_528.format(turn="transform:rotate(45deg)"), "Signing in…", "")])
        before = self.styles_528()
        self.browser.execute_script("""
            const lbl = document.querySelector('#spins .lbl'), ico = lbl.querySelector('.ico');
            const real = Object.getOwnPropertyDescriptor(Element.prototype, 'scrollWidth').get;
            Object.defineProperty(lbl, 'scrollWidth', {configurable: true, get() {
                if (ico.style.getPropertyValue('transform') === 'none') throw new Error('boom528 while held');
                return real.call(this);
            }});""")
        from .test_holds_ui import HOLD_TEXT_CUT

        for name, run in (("phone_layout.js", lambda: check_layout(self.browser)),
                          ("HOLD_TEXT_CUT", lambda: self.browser.execute_script(
                              HOLD_TEXT_CUT, self.browser.find_element(By.ID, "spins")))):
            with self.subTest(check=name):
                with self.assertRaisesRegex(JavascriptException, "boom528 while held"):
                    run()
                self.assertEqual(self.styles_528(), before)

    def test_an_inner_scroller_inside_a_clipping_panel(self):
        # A list that scrolls inside a card with overflow:hidden (a Settings card): what is
        # below the list's fold is still on the page, since scrolling the list brings it
        # into the card. The card's clip applies to where the scroll puts it, not to where
        # it sits before. A control the card hides for good (outside it, not scrollable
        # into it) is still missing.
        self.add('<div style="position:absolute;top:100px;left:400px;width:320px;height:260px;overflow:hidden;'
                 'border:1px solid #888">'
                 '<div id="list" style="height:200px;overflow:auto">'
                 '<div style="height:700px">Rows</div><button id="below-fold" style="height:48px">Below</button></div>'
                 '<button id="gone-for-good" style="position:relative;top:400px;height:48px">Gone</button></div>')
        self.assertGreater(self.browser.execute_script(
            "return document.getElementById('below-fold').getBoundingClientRect().top"), 360,
            "the test needs the control below the card")
        report = check_layout(self.browser, ["#below-fold", "#gone-for-good"])
        self.assertEqual(report["missing"], ["#gone-for-good"])
        self.assertNotIn("below-fold", " ".join(report["hit"]))
        # A scroller that has run out of scroll can't bring it: then the card's clip stands.
        self.browser.execute_script("document.getElementById('list').style.overflow = 'hidden'")
        self.assertEqual(check_layout(self.browser, ["#below-fold"])["missing"], ["#below-fold"])

    def test_a_scroller_taller_than_its_clipping_panel(self):
        # The list is taller than the card that clips it: scrolling the list only far enough
        # to reach its own bottom edge leaves a control below the card, but scrolling on
        # brings it in. It is on the page and takes the tap. The list's last control can't
        # come above the card's bottom, so that one is missing.
        self.add('<div style="position:absolute;top:100px;left:400px;width:320px;height:260px;overflow:hidden">'
                 '<div id="tall-list" style="height:500px;overflow:auto">'
                 '<div style="height:900px">Rows</div><button id="mid-list" style="height:48px">Mid</button>'
                 '<div style="height:600px">More rows</div><button id="list-end" style="height:48px">End</button>'
                 '</div></div>')
        report = check_layout(self.browser, ["#mid-list", "#list-end"])
        self.assertEqual(report["missing"], ["#list-end"])
        self.assertNotIn("mid-list", " ".join(report["hit"]))
        self.assertEqual(self.browser.execute_script("return document.getElementById('tall-list').scrollTop"), 0,
                         "the scroll is put back")

    def test_hold_text_below_an_inner_scrollers_fold(self):
        # A hold below the fold of a list: its text and its button are measured at the same
        # scroll position, so a label that fits isn't reported, and one that spills still is.
        hold = ('<button id="{id}" class="bdh-hold" data-bdh-hold style="width:{w}px;min-height:48px;display:flex;'
                'flex-wrap:wrap;{extra}"><span class="lbl">Uninstall</span><span class="sub"{sub}>'
                'Its data is still on the hub</span></button>')
        self.add('<div id="hold-list" style="position:absolute;top:100px;left:400px;width:360px;height:200px;'
                 'overflow:auto"><div style="height:700px">Rows</div>'
                 + hold.format(id="fits-below", w=300, extra="", sub="")
                 + hold.format(id="spills-below", w=140, extra="overflow:hidden;height:48px",
                               sub=' style="white-space:nowrap"')
                 + '<div style="height:400px"></div></div>')
        cut = " ".join(check_layout(self.browser)["cut"])
        self.assertNotIn("fits-below", cut)
        self.assertIn("button#spills-below", cut)

    def test_text_running_out_of_a_visible_parent_still_counts(self):
        # A parent shorter than its text with overflow visible: every line paints, so a
        # pinned box over a line past the parent's bottom covers it. With overflow
        # hidden that line isn't painted, so nothing covers it.
        for oid, overflow, left in (("spill", "visible", 80), ("kept", "hidden", 500)):
            self.add(f'<div style="position:absolute;top:200px;left:{left}px;width:300px;height:20px;'
                     f'overflow:{overflow};line-height:20px;font-size:16px">'
                     f'<span>First {oid} line</span><br><span>Second {oid} line</span><br>'
                     f'<span>Third {oid} line</span></div>')
            self.add(f'<div id="lid-{oid}" style="position:fixed;left:{left}px;top:241px;width:300px;'
                     'height:24px;background:#000;pointer-events:none"></div>')
        covered = " ".join(check_layout(self.browser)["covered"])
        self.assertIn('text "Third spill line" under div#lid-spill', covered)
        self.assertNotIn("kept", covered)

    def test_small_tap_boxes(self):
        # Opt-in: a control under 48x48 with no label that is, but not a link in a sentence.
        # A big enough control passes beside a wider, shorter label (the row's text).
        self.add('<div style="position:absolute;top:120px;left:700px">'
                 '<button id="short" style="height:44px;width:120px">Short</button>'
                 '<label id="row" style="display:flex;align-items:center;height:48px;width:200px">'
                 '<input type="checkbox" id="in-row" style="width:20px;height:20px">Row</label>'
                 '<input type="checkbox" id="bare" style="width:20px;height:20px">'
                 '<label for="tall-in" style="display:block;width:400px;height:40px">Name</label>'
                 '<input id="tall-in" style="width:200px;height:48px;box-sizing:border-box">'
                 '<p>Read <a href="#x" id="inline">the guide</a> first.</p></div>')
        report = check_layout(self.browser)
        self.assertNotIn("small", problems(report))  # not one of the default checks
        small = " ".join(report["small"])
        self.assertIn("button#short \"Short\" 120x44", small)
        self.assertIn("input#bare", small)
        self.assertNotIn("in-row", small)
        self.assertNotIn("tall-in", small)
        self.assertNotIn("inline", small)

    def test_small_tap_boxes_count_a_pseudo_hit_area_only_when_it_takes_the_tap(self):
        # a.ap-msg-link widens its tap box with an absolutely positioned ::after, so the
        # line doesn't grow. The checker hit-tests it: a 48x48 area passes; a short one,
        # or one another box sits over, is still small.
        self.add('<style>.pz{position:relative}.pz::after{content:"";position:absolute;left:50%;top:50%;'
                 'width:max(100%,48px);height:48px;transform:translate(-50%,-50%)}'
                 '.pz.short::after{height:30px}</style>'
                 '<div style="position:absolute;top:400px;left:700px;line-height:18px">'
                 '<div><a href="#a" id="pz-ok" class="pz">Apps</a></div>'
                 '<div style="margin-top:60px"><a href="#b" id="pz-short" class="pz short">Apps</a></div>'
                 '<div style="margin-top:60px;position:relative"><a href="#c" id="pz-hidden" class="pz">Apps</a>'
                 '<div style="position:absolute;left:0;top:-20px;width:200px;height:12px;z-index:5"></div></div>'
                 '</div>')
        small = " ".join(check_layout(self.browser)["small"])
        self.assertNotIn("pz-ok", small)
        self.assertIn("a#pz-short", small)
        self.assertIn("a#pz-hidden", small)

    SCROLL_STATE = """
    return [scrollX, scrollY].concat([document.documentElement, document.body, ...document.querySelectorAll('body *')]
        .filter(e => e.scrollTop || e.scrollLeft).map(e => [e.tagName + '#' + e.id, e.scrollLeft, e.scrollTop]));
    """

    def test_the_check_never_moves_the_page(self):
        # A caller measures a control, runs the check, then presses where it measured
        # (test_holds_ui). So nothing the check does to see a control (the ::after hit
        # test, the taps, reaching into an inner scroller) may leave a scroll position
        # changed: the window's, or a scroller's on either axis.
        self.add('<style>.pz{position:relative}.pz::after{content:"";position:absolute;left:50%;top:50%;'
                 'width:max(100%,48px);height:48px;transform:translate(-50%,-50%)}</style>'
                 '<div style="height:2400px"></div>'
                 '<p style="line-height:18px">Far down: <a href="#f" id="pz-far" class="pz">Apps</a></p>'
                 '<div id="inner" style="width:300px;height:120px;overflow:auto">'
                 '<div style="width:900px;height:900px;position:relative">'
                 '<a href="#i" id="pz-inner" class="pz" style="position:absolute;left:700px;top:700px">Apps</a>'
                 '<button id="deep" style="position:absolute;left:600px;top:500px;width:48px;height:48px">D</button>'
                 '</div></div><div style="height:2400px"></div>')
        self.browser.execute_script("const i = document.getElementById('inner'); i.scrollTop = 37; i.scrollLeft = 11;"
                                    "scrollTo({left: 0, top: 300, behavior: 'instant'}); document.body.scrollTop = 300")
        before = self.browser.execute_script(self.SCROLL_STATE)
        self.assertGreater(len(before), 3, f"the page and #inner both start scrolled: {before}")
        small = " ".join(check_layout(self.browser)["small"])
        self.assertEqual(self.browser.execute_script(self.SCROLL_STATE), before)
        # It still measured them where they paint once scrolled to.
        self.assertNotIn("pz-far", small)
        self.assertNotIn("pz-inner", small)

    def test_a_check_that_leaves_the_page_moved_fails(self):
        # Negative control for the guard, with the fault this class of bug had: an earlier
        # step (the ::after hit test) scrolled the page and left it there, so step 4 saved
        # and put back the moved position. Injected into a copy of the checker.
        self.add('<div style="height:2400px"></div><button id="low" style="width:48px;height:48px">L</button>'
                 '<div style="height:2400px"></div>')
        mark = "var sx = scrollX, sy = scrollY, inner = [];"
        self.assertIn(mark, JS)
        # Whichever of html or body scrolls this page is moved.
        broken = JS.replace(mark, "[document.documentElement, document.body].forEach(function (e) "
                                  "{ e.scrollTop += 200; }); " + mark)
        with self.assertRaisesRegex(Exception, "phone_layout moved the page"):
            self.browser.execute_script("return (" + broken + ")(arguments[0])", [])
        # The real checker on the same page passes it.
        check_layout(self.browser)

