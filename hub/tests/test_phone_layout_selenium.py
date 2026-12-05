"""Phones (390x844 and 360x780): nothing pinned covers text, a control or a
row, the bar's controls fit and are 48 px, and every control takes a tap. Checked on home (guest and admin) and on every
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
from tests.phone_layout import check_layout, check_scrolled, problems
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
                found = check_scrolled(self.browser, ("#home-button", "#user-menu-button"), self.settle)
                self.assertEqual({k: v for k, v in found.items() if set(v) - {"clipped"}}, {})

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

