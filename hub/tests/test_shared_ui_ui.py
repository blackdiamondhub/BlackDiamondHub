"""The hub's shared toast and confirm (hub/static/hub/ui.js) in a real browser (#476).

Hub pages get the same API app pages have (bdh.toast, bdh.confirm, bdh.alert,
data-bdh-confirm), drawn by one component with a night variant.
"""
import time

from django.contrib.auth import get_user_model
from django.test import tag
from django.urls import reverse
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from tests.selenium_helpers import SeleniumTestCase, login_via_browser, shown_toast, wait_for_paint

TOASTS = """
return [...document.querySelectorAll('.bdh-toast')].map(t => [
    t.className, t.textContent.trim(), getComputedStyle(t).fontSize, getComputedStyle(t).backgroundColor]);
"""


@tag("selenium")
class SharedUiTests(SeleniumTestCase):
    def setUp(self):
        super().setUp()
        from unittest import mock

        for target, value in (("hub_settings.ha_views._probe", "unreachable"), ("hub.events.sync_instances", None)):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.browser.execute_cdp_cmd("Emulation.setTouchEmulationEnabled", {"enabled": False})
        get_user_model().objects.create_user("testuser", password="testpassword", is_staff=True)
        login_via_browser(self.browser, self.live_server_url)
        self.addCleanup(self.size, 1920, 1080)

    def size(self, width, height):
        self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False})

    def page(self, path=None):
        self.browser.get(self.live_server_url + (path or reverse("hub_settings_ha")))
        wait_for_paint(self.browser)
        WebDriverWait(self.browser, 5).until(lambda d: d.execute_script("return !!(window.bdh && bdh.toast)"))

    def js(self, script, *args):
        return self.browser.execute_script(script, *args)

    def test_one_toast_at_a_time_and_wall_sized_text(self):
        for width, height, font in ((1920, 1080, "20px"), (390, 844, "17px")):
            with self.subTest(width=width):
                self.size(width, height)
                self.page()
                self.js("bdh.toast('First'); bdh.toast('Second', 'error');")
                time.sleep(0.2)
                toasts = self.js(TOASTS)
                self.assertEqual(len(toasts), 1, toasts)
                cls, text, size, bg = toasts[0]
                self.assertIn("tone-error", cls)
                self.assertEqual(text, "Second")
                self.assertEqual(size, font)
                self.assertEqual(bg, "rgb(185, 28, 28)")
                # The old amber name still maps to the warning tone.
                self.js("BDHUi.toast('Careful', {tone: 'amber'})")
                time.sleep(0.2)
                self.assertIn("tone-warning", self.js(TOASTS)[0][0])

    def test_a_toast_reads_once_it_is_on_screen(self):
        # #520: a toast is inserted at opacity 0 and fades in from the next animation frame,
        # and WebDriver reads hidden text as ''. Frames held back, the toast exists but reads
        # '' and shown_toast keeps waiting; let the frame run and shown_toast reads it. The test
        # owns the toast's life: its dismissal timer is set past the test (ms) and the test
        # closes it, so only the held frame decides what the reads see.
        from selenium.common.exceptions import TimeoutException

        self.page()
        restore = ("if (window.__raf) { window.requestAnimationFrame = window.__raf; delete window.__raf; }"
                   "if (window.__t) { window.__t.close(true); window.__t = null; }")
        self.addCleanup(self.js, restore)
        self.js("window.__raf = window.requestAnimationFrame; window.__held = [];"
                "window.requestAnimationFrame = function (f) { window.__held.push(f); return 0; };")
        self.js("window.__t = BDHUi.toast('No reply from the hub.', {tone: 'warning', ms: 3600000})")
        toast = self.js("return document.querySelector('.bdh-toast')")
        self.assertEqual(self.js("return getComputedStyle(arguments[0]).opacity", toast), "0")
        self.assertEqual(toast.text, "")
        with self.assertRaises(TimeoutException):
            shown_toast(self.browser, 1)
        self.js("const held = window.__held; window.__held = [];"
                "window.requestAnimationFrame = window.__raf; delete window.__raf; held.forEach(f => f());")
        seen = shown_toast(self.browser, 3)
        self.assertEqual(seen["text"], "No reply from the hub.")
        self.assertIn("tone-warning", seen["classes"])

    def test_a_toast_without_an_action_has_its_content_in_the_middle(self):
        # The wall screen's info toast sat 12 px right of centre: the padding kept room for an
        # action button it didn't have. Every tone, short and wrapping text, both screens.
        insets = """
            const t = document.querySelector('.bdh-toast'), r = t.getBoundingClientRect();
            let l = Infinity, rt = -Infinity;
            for (const c of t.children) {
                let rects = [c.getBoundingClientRect()];
                if (c.classList.contains('bdh-toast-text')) {
                    const g = document.createRange(); g.selectNodeContents(c); rects = [...g.getClientRects()];
                }
                for (const q of rects) { l = Math.min(l, q.left); rt = Math.max(rt, q.right); }
            }
            return [Math.round(l - r.left), Math.round(r.right - rt)];
        """
        long = "The wall screen in the kitchen is signed in as you until someone signs it out"
        for width, height in ((1920, 1080), (390, 844)):
            self.size(width, height)
            self.page()
            for tone in ("info", "success", "warning", "error"):
                for text in ("Saved", long):
                    with self.subTest(width=width, tone=tone, text=text[:10]):
                        self.js("BDHUi.toast(arguments[0], {tone: arguments[1]})", text, tone)
                        time.sleep(0.25)
                        left, right = self.js(insets)
                        self.assertLessEqual(abs(left - right), 1, (left, right))
            # With an action the button's side stays narrow (its own padding frames it).
            self.js("BDHUi.toast('Removed', {action: {label: 'Undo', run() {}}})")
            time.sleep(0.25)
            left, right = self.js(insets)
            self.assertLess(right, left, (width, left, right))

    def test_saved_toast_is_the_shared_one(self):
        self.page(reverse("hub_settings_ha") + "?saved=1")
        WebDriverWait(self.browser, 3).until(lambda d: d.execute_script(TOASTS))
        cls, text, _size, _bg = self.js(TOASTS)[0]
        self.assertIn("tone-success", cls)
        self.assertEqual(text, "Saved")
        self.assertFalse(self.browser.find_elements(By.CSS_SELECTOR, ".hst-toast"))

    def test_confirm_starts_on_cancel_for_a_removal_and_escape_says_no(self):
        self.page()
        self.js("window.__r = 'unset'; bdh.confirm('Remove it?', {ok: 'Remove', danger: true})"
                ".then(v => window.__r = v)")
        sheet = WebDriverWait(self.browser, 3).until(lambda d: d.find_element(By.CSS_SELECTOR, ".bdh-sheet"))
        self.assertEqual(self.js("return document.activeElement.textContent"), "Cancel")
        self.assertIn("is-danger", sheet.find_elements(By.CSS_SELECTOR, ".bdh-sheet-btn")[-1].get_attribute("class"))
        self.js("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}))")
        WebDriverWait(self.browser, 3).until(lambda d: d.execute_script("return window.__r") is False)
        self.assertFalse(self.browser.find_elements(By.CSS_SELECTOR, ".bdh-sheet"))

    def test_data_bdh_confirm_asks_then_repeats_the_click_once(self):
        self.page()
        self.js("""
            window.__clicks = 0;
            const b = document.createElement('button');
            b.id = 'cf'; b.type = 'button'; b.textContent = 'Clear';
            b.setAttribute('data-bdh-confirm', 'Clear the list?');
            b.setAttribute('data-bdh-confirm-ok', 'Clear');
            b.addEventListener('click', () => window.__clicks++);
            document.body.appendChild(b);
        """)
        self.js("document.getElementById('cf').click()")
        sheet = WebDriverWait(self.browser, 3).until(lambda d: d.find_element(By.CSS_SELECTOR, ".bdh-sheet"))
        self.assertEqual(self.js("return window.__clicks"), 0, "the click went through before the answer")
        next(b for b in sheet.find_elements(By.CSS_SELECTOR, ".bdh-sheet-btn") if b.text == "Clear").click()
        WebDriverWait(self.browser, 3).until(lambda d: d.execute_script("return window.__clicks") == 1)
        time.sleep(0.2)
        self.assertEqual(self.js("return window.__clicks"), 1)
        self.assertFalse(self.browser.find_elements(By.CSS_SELECTOR, ".bdh-sheet"))

    def test_a_toast_replacing_one_that_is_fading_out_is_the_only_one_on_screen(self):
        # A toast that had timed out was still fading (and no longer tracked), so the next
        # one appeared beside it.
        self.page()
        self.js("BDHUi.toast('Old', {ms: 300})")
        time.sleep(0.4)  # timed out, mid-fade
        self.js("BDHUi.toast('New')")
        toasts = self.js(TOASTS)
        self.assertEqual([t[1] for t in toasts], ["New"], toasts)

    def test_a_saved_message_survives_the_toast_it_replaced(self):
        # The replaced toast's close used to delete whatever message was saved for the
        # reload, including the newer one.
        saved = "return sessionStorage.getItem('bdh-ui-toast') && JSON.parse(sessionStorage.getItem('bdh-ui-toast')).text"
        for name, script in (
            ("persist replaces persist", "BDHUi.toast('First', {persist: true}); BDHUi.toast('Second', {persist: true})"),
            ("persist times out after an afterReload", "BDHUi.toast('First', {persist: true, ms: 300});"
                                                       "BDHUi.toast('Second', {afterReload: true})"),
            ("plain replaces persist after an afterReload", "BDHUi.toast('First', {persist: true});"
                                                            "BDHUi.toast('Second', {afterReload: true}); BDHUi.toast('Plain')"),
        ):
            with self.subTest(name):
                self.page()
                self.js("sessionStorage.clear()")
                self.js(script)
                time.sleep(0.8)  # past the first toast's time and fade
                self.assertEqual(self.js(saved), "Second")
                self.browser.refresh()
                WebDriverWait(self.browser, 5).until(lambda d: d.execute_script(TOASTS))
                self.assertEqual([t[1] for t in self.js(TOASTS)], ["Second"])

    def make_confirm_button(self):
        self.js("""
            window.__clicks = 0;
            const b = document.createElement('button');
            b.id = 'cf'; b.type = 'button'; b.textContent = 'Clear';
            b.setAttribute('data-bdh-confirm', 'Clear the list?');
            b.setAttribute('data-bdh-confirm-ok', 'Clear');
            b.addEventListener('click', () => window.__clicks++);
            document.querySelector('main, .container, body').prepend(b);
        """)

    def answer(self, label):
        sheet = WebDriverWait(self.browser, 3).until(lambda d: d.find_element(By.CSS_SELECTOR, ".bdh-sheet"))
        from selenium.webdriver.support import expected_conditions as EC

        next(b for b in sheet.find_elements(By.CSS_SELECTOR, ".bdh-sheet-btn") if b.text == label).click()
        # This sheet goes; a queued question may take its place straight away.
        WebDriverWait(self.browser, 3).until(EC.staleness_of(sheet))

    def test_the_confirm_keeps_focus_inside_and_gives_it_back(self):
        from selenium.webdriver.common.action_chains import ActionChains
        from selenium.webdriver.common.keys import Keys

        self.page()
        self.make_confirm_button()
        self.js("document.getElementById('cf').focus()")
        ActionChains(self.browser).send_keys(Keys.ENTER).perform()
        WebDriverWait(self.browser, 3).until(lambda d: d.find_element(By.CSS_SELECTOR, ".bdh-sheet"))
        inside = "return !!document.activeElement.closest('.bdh-sheet')"
        name = "return document.activeElement.textContent"
        seen = []
        for keys in [Keys.TAB] * 3 + [Keys.SHIFT + Keys.TAB] * 3:
            ActionChains(self.browser).send_keys(keys).perform()
            self.assertTrue(self.js(inside), f"Tab left the sheet for {self.js(name)!r}")
            seen.append(self.js(name))
        self.assertEqual(set(seen), {"Cancel", "Clear"})
        # A script moving focus to the page is pulled back.
        self.js("document.querySelector('a[href], input, select')?.focus()")
        self.assertTrue(self.js(inside))
        # Escape closes it, says no, and focus is back on the button that asked.
        ActionChains(self.browser).send_keys(Keys.ESCAPE).perform()
        WebDriverWait(self.browser, 3).until(lambda d: not d.find_elements(By.CSS_SELECTOR, ".bdh-sheet"))
        self.assertEqual(self.js("return document.activeElement.id"), "cf")
        self.assertEqual(self.js("return window.__clicks"), 0)

    def test_repeated_activation_asks_once(self):
        self.page()
        self.make_confirm_button()
        self.js("const b = document.getElementById('cf'); b.click(); b.click(); b.click();")
        time.sleep(0.2)
        self.assertEqual(len(self.browser.find_elements(By.CSS_SELECTOR, ".bdh-sheet")), 1)
        self.answer("Clear")
        time.sleep(0.2)
        self.assertEqual(self.js("return window.__clicks"), 1)
        # bdh.confirm calls queue: one sheet at a time, each answered in turn.
        self.js("window.__a = []; bdh.confirm('One?').then(v => __a.push(['one', v]));"
                "bdh.confirm('Two?').then(v => __a.push(['two', v]));")
        time.sleep(0.2)
        self.assertEqual(len(self.browser.find_elements(By.CSS_SELECTOR, ".bdh-sheet")), 1)
        self.answer("Cancel")
        WebDriverWait(self.browser, 3).until(lambda d: d.find_elements(By.CSS_SELECTOR, ".bdh-sheet"))
        self.assertEqual(self.browser.find_element(By.CSS_SELECTOR, ".bdh-sheet h2").text, "Two?")
        self.answer("OK")
        WebDriverWait(self.browser, 3).until(lambda d: len(d.execute_script("return __a")) == 2)
        self.assertEqual(self.js("return __a"), [["one", False], ["two", True]])

    def test_a_confirmed_click_that_cannot_land_leaves_no_pass_behind(self):
        # Yes to a button that was disabled or taken off the page meanwhile: the repeated
        # click goes nowhere, and the next click must still ask.
        for name, before, after in (
            ("disabled", "b.disabled = true", "b.disabled = false"),
            ("detached", "b.remove()", "document.body.prepend(b)"),
        ):
            with self.subTest(name):
                self.page()
                self.make_confirm_button()
                self.js("document.getElementById('cf').click()")
                WebDriverWait(self.browser, 3).until(lambda d: d.find_element(By.CSS_SELECTOR, ".bdh-sheet"))
                self.js(f"window.__b = document.getElementById('cf'); const b = __b; {before}")
                self.answer("Clear")
                self.js(f"const b = __b; {after}; b.click()")
                WebDriverWait(self.browser, 3).until(lambda d: d.find_elements(By.CSS_SELECTOR, ".bdh-sheet"))
                self.assertEqual(self.js("return window.__clicks"), 0, "a later click skipped the question")
                self.answer("Cancel")

    KEYS = {"Enter": ("Enter", 13, "\r"), " ": ("Space", 32, " ")}

    def key(self, kind, key, repeat=False):
        """A real key event from the browser (keyDown or keyUp), as a held key's repeats come."""
        code, vk, text = self.KEYS[key]
        params = {"type": kind, "key": key, "code": code, "windowsVirtualKeyCode": vk,
                  "nativeVirtualKeyCode": vk, "autoRepeat": repeat}
        if kind == "keyDown":
            params["text"] = text
        self.browser.execute_cdp_cmd("Input.dispatchKeyEvent", params)

    def sheets(self):
        return len(self.browser.find_elements(By.CSS_SELECTOR, ".bdh-sheet"))

    def test_a_held_key_that_asked_never_answers(self):
        # Enter held on a button that asks: the key that opened the sheet (its repeats, or a
        # second keydown before it is let go) must not press the sheet's OK. Only a fresh press does.
        for name, again in (
            ("auto-repeat", lambda: [self.key("keyDown", "Enter", repeat=True) for _ in range(5)]),
            ("keydown again before keyup", lambda: self.key("keyDown", "Enter")),
        ):
            with self.subTest(name):
                self.page()
                self.make_confirm_button()
                self.js("const b = document.getElementById('cf'); b.setAttribute('data-bdh-confirm-danger', '0'); b.focus()")
                self.key("keyDown", "Enter")
                WebDriverWait(self.browser, 3).until(lambda d: d.find_element(By.CSS_SELECTOR, ".bdh-sheet"))
                self.assertEqual(self.js("return document.activeElement.textContent"), "Clear")
                again()
                self.key("keyUp", "Enter")
                time.sleep(0.3)
                self.assertEqual((self.sheets(), self.js("return window.__clicks")), (1, 0),
                                 "the key that opened the sheet answered it")
                # A fresh press does answer.
                self.key("keyDown", "Enter")
                self.key("keyUp", "Enter")
                WebDriverWait(self.browser, 3).until(lambda d: d.execute_script("return window.__clicks") == 1)
                self.assertEqual(self.sheets(), 0)

    def test_a_space_begun_before_the_sheet_never_answers(self):
        # Space held when the sheet appears, let go on its focused OK: not an answer. A fresh
        # Space press is.
        self.page()
        self.js("window.__r = 'unset'; document.activeElement && document.activeElement.blur()")
        self.key("keyDown", " ")
        self.js("bdh.confirm('Go on?').then(v => window.__r = v)")
        WebDriverWait(self.browser, 3).until(lambda d: d.find_element(By.CSS_SELECTOR, ".bdh-sheet"))
        self.assertEqual(self.js("return document.activeElement.textContent"), "OK")
        self.key("keyDown", " ", repeat=True)
        self.key("keyUp", " ")
        time.sleep(0.3)
        self.assertEqual((self.sheets(), self.js("return window.__r")), (1, "unset"))
        self.key("keyDown", " ")
        self.key("keyUp", " ")
        WebDriverWait(self.browser, 3).until(lambda d: d.execute_script("return window.__r") is True)

    def test_one_sheet_at_a_time_across_confirm_and_sheet(self):
        # bdh.confirm and BDHUi.sheet (the home tile menu, the editor's questions) share one
        # queue: never two sheets stacked, each shown in turn, and a waiting one can be withdrawn.
        title = "return [...document.querySelectorAll('.bdh-sheet h2')].map(h => h.textContent)"
        self.page()
        self.js("""
            window.__a = [];
            bdh.confirm('First?').then(v => __a.push(['first', v]));
            window.__s = BDHUi.sheet({title: 'Second', buttons: [{label: 'Fine', value: 'fine'}]});
            __s.done.then(v => __a.push(['second', v]));
            window.__w = BDHUi.sheet({title: 'Withdrawn', buttons: [{label: 'Never', value: 'never'}]});
            __w.done.then(v => __a.push(['withdrawn', v]));
        """)
        time.sleep(0.2)
        self.assertEqual(self.js(title), ["First?"])
        self.js("__w.close('gone')")
        self.answer("OK")
        WebDriverWait(self.browser, 3).until(lambda d: d.execute_script(title) == ["Second"])
        # A sheet first, then a confirm: the same.
        self.js("bdh.confirm('Third?').then(v => __a.push(['third', v]))")
        time.sleep(0.2)
        self.assertEqual(self.js(title), ["Second"])
        self.answer("Fine")
        WebDriverWait(self.browser, 3).until(lambda d: d.execute_script(title) == ["Third?"])
        self.answer("Cancel")
        WebDriverWait(self.browser, 3).until(lambda d: len(d.execute_script("return __a")) == 4)
        self.assertEqual(self.js("return __a"),
                         [["withdrawn", "gone"], ["first", True], ["second", "fine"], ["third", False]])
        self.assertEqual(self.sheets(), 0)

    def test_a_toast_never_covers_an_open_bottom_sheet(self):
        # A toast showing while a phone's bottom sheet is open (the home tile menu, a confirm)
        # sat on the sheet's buttons, so the press meant for them hit the toast. It moves above
        # any showing [data-bdh-toast-clear] panel it would cover, and back down when it closes.
        overlap = """
            const a = document.querySelector('.bdh-toast').getBoundingClientRect();
            const b = document.querySelector(arguments[0]).getBoundingClientRect();
            return a.bottom > b.top && a.top < b.bottom && a.right > b.left && a.left < b.right;
        """
        bottom = "return innerHeight - document.querySelector('.bdh-toasts').getBoundingClientRect().bottom"
        self.size(390, 844)
        self.page()
        # Only the panels here: the page's own controls also move the toast (the next tests).
        self.js("document.querySelector('.hst').style.visibility = 'hidden'")
        self.js("""
            const p = document.createElement('div');
            p.id = 'panel'; p.setAttribute('data-bdh-toast-clear', '');
            p.style.cssText = 'position:fixed;left:0;right:0;bottom:0;height:360px;background:#16223a';
            document.body.appendChild(p);
        """)
        self.js("bdh.toast('Not uninstalled', 'error')")
        time.sleep(0.3)
        self.assertFalse(self.js(overlap, "#panel"), "the toast covers the open panel")
        self.js("document.getElementById('panel').remove(); BDHUi.clearToast()")
        self.assertLess(self.js(bottom), 40, "the toast stayed up after the panel closed")
        # The shared confirm sheet is one too, whichever opens first.
        self.js("bdh.confirm('Remove it?', {ok: 'Remove', danger: true})")
        WebDriverWait(self.browser, 3).until(lambda d: d.find_element(By.CSS_SELECTOR, ".bdh-sheet"))
        self.assertFalse(self.js(overlap, ".bdh-sheet"), "the toast covers the confirm sheet")
        self.js("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}))")
        WebDriverWait(self.browser, 3).until(lambda d: not d.find_elements(By.CSS_SELECTOR, ".bdh-sheet"))
        self.assertLess(self.js(bottom), 40)
        self.js("bdh.confirm('Remove it?', {ok: 'Remove', danger: true}); bdh.toast('Saved', 'success')")
        time.sleep(0.3)
        self.assertFalse(self.js(overlap, ".bdh-sheet"), "a new toast covers the confirm sheet")
        # On the wall a panel that doesn't reach the toast's spot leaves it where it is.
        self.js("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}))")
        self.size(1920, 1080)
        self.js("""
            const p = document.createElement('div');
            p.setAttribute('data-bdh-toast-clear', '');
            p.style.cssText = 'position:fixed;left:1200px;top:150px;width:400px;height:380px';
            document.body.appendChild(p);
            bdh.toast('Saved', 'success');
        """)
        time.sleep(0.3)
        self.assertLess(self.js(bottom), 40)

    def test_a_toast_moves_off_the_controls_under_it(self):
        # Settings' toasts sat on the wall-screens "Admin stays" switch: a toast is placed
        # clear of any control that shows under its spot, as the page scrolls too, and
        # stays put for one that is hidden behind something else.
        overlap = """
            const a = document.querySelector('.bdh-toast').getBoundingClientRect();
            const b = document.getElementById(arguments[0]).getBoundingClientRect();
            return a.bottom > b.top && a.top < b.bottom && a.right > b.left && a.left < b.right;
        """
        bottom = "return innerHeight - document.querySelector('.bdh-toasts').getBoundingClientRect().bottom"
        for width, height in ((1920, 1080), (390, 844)):
            with self.subTest(width=width):
                self.size(width, height)
                self.page()
                self.js("document.querySelector('.hst').style.visibility = 'hidden'")
                self.js("""
                    document.body.insertAdjacentHTML('beforeend',
                        '<button id="pinned" style="position:fixed;left:calc(50% - 100px);bottom:30px;width:200px;height:48px">Admin stays</button>');
                    BDHUi.toast('Signed in', {ms: 60000});
                """)
                time.sleep(0.3)
                self.assertFalse(self.js(overlap, "pinned"), "the toast covers a pinned control")
                # In the page, brought under the toast by scrolling.
                self.js("""
                    document.getElementById('pinned').remove(); BDHUi.clearToast();
                    document.body.insertAdjacentHTML('beforeend',
                        '<div style="height:3000px"></div><button id="inpage" style="display:block;margin:0 auto;width:200px;height:48px">Admin stays</button><div style="height:20px"></div>');
                    window.scrollTo(0, 0);
                    BDHUi.toast('Signed in', {ms: 60000});
                """)
                time.sleep(0.3)
                self.assertLess(self.js(bottom), 40, "nothing under it at the top of the page")
                self.js("window.scrollTo(0, document.scrollingElement.scrollHeight)")
                time.sleep(0.3)
                self.assertFalse(self.js(overlap, "inpage"), "the toast covers a control scrolled under it")
                # Behind a scrim it isn't in the way.
                self.js("""
                    document.body.insertAdjacentHTML('beforeend',
                        '<div id="scrim" style="position:fixed;inset:0;z-index:1090;background:rgba(0,0,0,.5)"></div>');
                    BDHUi.toast('Signed in', {ms: 60000});
                """)
                time.sleep(0.3)
                self.assertLess(self.js(bottom), 40, "a control behind a scrim moved the toast")

    OVERLAP = """
        const a = document.querySelector('.bdh-toast').getBoundingClientRect();
        const el = typeof arguments[0] === 'string' ? document.querySelector(arguments[0]) : arguments[0];
        const b = el.getBoundingClientRect();
        return a.bottom > b.top && a.top < b.bottom && a.right > b.left && a.left < b.right;
    """

    def test_a_toast_clears_a_control_that_only_partly_shows(self):
        # A control cut off by a box that clips it: the part that shows is in the way even
        # when its middle is cut off (the toast looked at the middle only).
        for width, height in ((1920, 1080), (390, 844)):
            with self.subTest(width=width):
                self.size(width, height)
                self.page()
                self.js("document.querySelector('.hst').style.visibility = 'hidden'")
                self.js("""
                    document.body.insertAdjacentHTML('beforeend',
                        '<div id="clipper" style="position:fixed;left:calc(50% - 150px);bottom:30px;width:300px;height:60px;overflow:hidden">'
                        + '<button id="tall" style="position:relative;top:-100px;width:300px;height:140px">Admin stays</button></div>');
                    BDHUi.toast('Signed in', {ms: 60000});
                """)
                time.sleep(0.3)
                self.assertTrue(self.js("""
                    const r = document.getElementById('tall').getBoundingClientRect();
                    const hit = document.elementFromPoint(r.left + r.width / 2, Math.min(r.top + r.height / 2, innerHeight - 1));
                    return !document.getElementById('tall').contains(hit);"""), "the test needs its middle cut off")
                self.assertFalse(self.js(self.OVERLAP, "#clipper"), "the toast covers the part that shows")

    def test_a_toast_moves_when_the_save_bar_opens_under_it(self):
        # The toast shows first, then an edit opens Settings' Save/Discard bar where it is.
        for width, height in ((1920, 1080), (390, 844)):
            with self.subTest(width=width):
                self.size(width, height)
                self.page()
                self.js("BDHUi.toast('Saved', {ms: 60000})")
                time.sleep(0.3)
                bar = self.browser.find_element(By.ID, "hst-dirty")
                self.js("window.scrollTo(0, 0)")
                # What an edit does (_layout.html refresh()): the bar slides in.
                self.js("const b = document.getElementById('hst-dirty'); b.classList.add('on');"
                        "b.setAttribute('aria-hidden', 'false')")
                time.sleep(0.6)
                self.assertTrue(self.js("const r = arguments[0].getBoundingClientRect(); return r.top < innerHeight",
                                        bar), "the bar shows")
                self.assertFalse(self.js(self.OVERLAP, bar), "the toast covers the Save/Discard bar")

    def test_a_toast_on_a_crowded_screen(self):
        # Controls everywhere, so no place clears them all: the toast still never covers
        # the Save/Discard bar, the top bar or the focused control, and a tap dismisses it.
        for width, height in ((1920, 1080), (390, 844)):
            with self.subTest(width=width):
                self.size(width, height)
                self.page()
                self.js("""
                    const g = document.createElement('div');
                    g.id = 'crowd';
                    g.style.cssText = 'position:fixed;inset:0;z-index:5;overflow:hidden;display:grid;'
                        + 'grid-template-columns:repeat(auto-fill, 60px);grid-auto-rows:60px';
                    for (let i = 0; i < 700; i++) g.insertAdjacentHTML('beforeend', '<button style="width:56px;height:56px">' + i + '</button>');
                    document.body.appendChild(g);
                    const b = document.getElementById('hst-dirty'); b.classList.add('on'); b.setAttribute('aria-hidden', 'false');
                """)
                time.sleep(0.4)
                focused = self.js("""
                    const bar = document.getElementById('hst-dirty').getBoundingClientRect();
                    const f = document.elementFromPoint(innerWidth / 2, bar.top - 70).closest('button');
                    f.focus(); return f;""")
                self.js("BDHUi.toast('Saved', {ms: 60000})")
                time.sleep(0.3)
                self.assertTrue(self.js("return document.querySelector('.bdh-toasts').classList.contains('is-crowded')"))
                self.assertFalse(self.js(self.OVERLAP, "#hst-dirty"), "over the Save/Discard bar")
                self.assertFalse(self.js(self.OVERLAP, focused), "over the focused control")
                self.assertFalse(self.js(self.OVERLAP, "nav.navbar"), "over the top bar")
                self.browser.find_element(By.CSS_SELECTOR, ".bdh-toast-text").click()
                WebDriverWait(self.browser, 3).until(
                    lambda d: not d.find_elements(By.CSS_SELECTOR, ".bdh-toast"), "a tap dismisses it")
                # With room to spare, a tap on the toast is only a tap: it stays.
                self.js("document.getElementById('crowd').remove(); BDHUi.toast('Saved', {ms: 60000})")
                time.sleep(0.3)
                self.assertFalse(self.js("return document.querySelector('.bdh-toasts').classList.contains('is-crowded')"))
                self.browser.find_element(By.CSS_SELECTOR, ".bdh-toast-text").click()
                time.sleep(0.4)
                self.assertTrue(self.browser.find_elements(By.CSS_SELECTOR, ".bdh-toast"))

    def test_night_variants(self):
        self.page()
        self.js("document.body.classList.add('theme-night'); bdh.toast('Night'); bdh.confirm('Sure?');")
        WebDriverWait(self.browser, 3).until(lambda d: d.find_element(By.CSS_SELECTOR, ".bdh-sheet"))
        colors = self.js("""
            const s = getComputedStyle(document.querySelector('.bdh-sheet'));
            const t = getComputedStyle(document.querySelector('.bdh-toast'));
            return [s.backgroundColor, s.color, t.backgroundColor, t.color];
        """)
        self.assertEqual(colors, ["rgb(30, 22, 14)", "rgb(245, 230, 211)", "rgb(30, 22, 14)", "rgb(245, 230, 211)"])
