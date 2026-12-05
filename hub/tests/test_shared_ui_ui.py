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

from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint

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
