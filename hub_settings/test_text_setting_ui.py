"""Settings page "text" rows in a real browser: the counter, pasted line breaks, the
dirty state, a refused save, the phone layout and the hub's own wall keyboard.

blackdiamondhub/bdh-app-voice#41 (design review item 5). The counter itself
(sdk/bdh/textsetting.js) is tested against the shared vectors in bdh-sdk; these
check that the hub wires it up and that its keyboard keeps the SDK's Enter rule.
"""
from django.contrib.auth.models import User
from django.test import override_settings, tag
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait

from hub_settings.models import AppSetting
from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint

from . import store, vault
from .test_text_setting import KEY, ODD_KEY, PLUGINS

WALL = (1920, 1080, False)
PHONE = (390, 844, True)
URL = "/settings/app/texty/"


@tag("selenium")
@override_settings(HUB_PLUGINS=PLUGINS, HUB_BRAND={"name": "Pine Cabin"})
class TextSettingUiTest(SeleniumTestCase):
    def setUp(self):
        super().setUp()
        store.clear()
        self.addCleanup(store.clear)
        vault.set_provider(vault.StaticKeyProvider(("k1", KEY)))
        self.addCleanup(vault.set_provider, None)
        self.browser.delete_all_cookies()
        User.objects.create_superuser("admin", "a@example.com", "pw-12345")
        self.logged_in = False

    def tearDown(self):
        try:
            self.js("try { localStorage.removeItem('hub-kb'); } catch (e) {}")
        finally:
            self.size(WALL)
            super().tearDown()

    # -- helpers ------------------------------------------------------------------

    def js(self, script, *args):
        return self.browser.execute_script(script, *args)

    def size(self, size):
        width, height, mobile = size
        self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": height, "deviceScaleFactor": 1, "mobile": mobile})

    def page(self, size=WALL, keyboard=False, url=URL):
        self.size(size)
        if not self.logged_in:
            login_via_browser(self.browser, self.live_server_url, "admin", "pw-12345")
            self.logged_in = True
        self.browser.get(self.live_server_url + url)
        self.js("localStorage.setItem('hub-kb', arguments[0] ? 'on' : 'off')", keyboard)
        self.browser.get(self.live_server_url + url)
        wait_for_paint(self.browser)
        WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return !!(window.bdh && bdh.textSetting)"))
        return self.field()

    def field(self):
        return self.browser.find_element(By.ID, "hst-text-1")

    def set_value(self, text):
        """Replace the field's text as typing would (an input event)."""
        self.js("const f = arguments[0]; f.focus(); f.value = arguments[1];"
                "f.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText'}));",
                self.field(), text)

    def count(self):
        return self.js("const c = document.querySelector('[data-bdh-text-count=\"hst-text-1\"]');"
                       "return [c.textContent.trim(), c.dataset.band || '', c.getAttribute('aria-hidden')];")

    def live(self):
        return self.js("return document.querySelector('[data-bdh-text-live=\"hst-text-1\"]').textContent.trim()")

    def breaks_shown(self):
        return self.js("const n = document.querySelector('[data-bdh-text-breaks=\"hst-text-1\"]');"
                       "return !n.hidden && n.getBoundingClientRect().height > 0;")

    def dirty(self):
        return self.js("const b = document.getElementById('hst-dirty');"
                       "return [b.classList.contains('on'), document.querySelector('button[data-save]').disabled];")

    # -- counter and typing -------------------------------------------------------

    def test_counter_bands_and_live_region(self):
        self.page()
        self.assertEqual(self.count(), ["0 / 300", "ok", "true"])
        self.set_value("a" * 270)
        self.assertEqual(self.count()[:2], ["270 / 300", "near"])
        self.assertEqual(self.live(), "30 characters left.")
        self.set_value("a" * 305)
        self.assertEqual(self.count()[:2], ["305 / 300 · 5 too many", "over"])
        self.assertEqual(self.live(), "5 characters too many.")
        self.assertEqual(len(self.field().get_attribute("value")), 305)  # never cut
        self.set_value("a" * 10)
        self.assertEqual(self.count()[:2], ["10 / 300", "ok"])
        self.assertEqual(self.live(), "Under 300 characters.")

    def test_pasted_line_breaks_become_spaces_and_mark_the_page_dirty(self):
        field = self.page()
        self.assertEqual(self.dirty(), [False, True])
        field.click()
        self.browser.execute_cdp_cmd("Input.insertText", {"text": "A cabin.\r\nGuests\nski."})
        self.assertEqual(field.get_attribute("value"), "A cabin. Guests ski.")
        self.assertTrue(self.breaks_shown())
        self.assertEqual(self.count()[0], "20 / 300")
        self.assertEqual(self.dirty(), [True, False])

    def test_hardware_enter_adds_nothing_and_does_not_submit(self):
        from selenium.webdriver.common.keys import Keys

        field = self.page()
        field.click()
        field.send_keys("Hello", Keys.ENTER, " world")
        self.assertEqual(field.get_attribute("value"), "Hello world")
        self.assertEqual(self.browser.current_url, self.live_server_url + URL)

    def test_refused_save_keeps_the_text_and_says_why(self):
        self.page()
        self.set_value("b" * 305)
        self.browser.find_element(By.CSS_SELECTOR, "button[data-save]").click()
        WebDriverWait(self.browser, 10).until(
            lambda d: d.find_elements(By.CSS_SELECTOR, ".hst-note.bad[role='alert']"))
        WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return !!(window.bdh && bdh.textSetting)"))
        note = self.browser.find_element(By.CSS_SELECTOR, ".hst-note.bad").text
        self.assertEqual(note, "Not saved. Some values need fixing; nothing on this page changed.")
        self.assertEqual(self.field().get_attribute("value"), "b" * 305)
        self.assertIn("bad", self.field().get_attribute("class"))
        self.assertIn("Too long: 305 characters, 300 at most.",
                      self.browser.find_element(By.CSS_SELECTOR, "label[for='hst-text-1'] .err").text)
        self.assertEqual(self.count()[:2], ["305 / 300 · 5 too many", "over"])
        self.assertEqual(self.dirty()[1], False)  # can be saved again as it is
        self.assertFalse(AppSetting.objects.filter(app_id="texty").exists())

    def test_saves_the_cleaned_text(self):
        self.page()
        self.set_value("  A  ski-in home.  ")
        self.browser.find_element(By.CSS_SELECTOR, "button[data-save]").click()
        # The page saves in place (a fetch, then a "Saved" toast); the field shows the cleaned text after a reload.
        WebDriverWait(self.browser, 10).until(
            lambda d: AppSetting.objects.filter(app_id="texty", key="about").exists())
        self.assertEqual(AppSetting.objects.get(app_id="texty", key="about").value, "A ski-in home.")
        self.browser.get(self.live_server_url + URL)
        wait_for_paint(self.browser)
        self.assertEqual(self.field().get_attribute("value"), "A ski-in home.")
        self.assertEqual(self.count()[0], "14 / 300")

    # -- layout -------------------------------------------------------------------

    def geometry(self):
        return self.js("""
            const f = document.getElementById('hst-text-1'), row = f.closest('.hst-row');
            const cs = getComputedStyle(row), r = f.getBoundingClientRect(), rr = row.getBoundingClientRect();
            const reset = row.querySelector('.hst-reset');
            return {field: r.width, inner: rr.width - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight),
                    height: r.height, font: parseFloat(getComputedStyle(f).fontSize),
                    sideways: document.scrollingElement.scrollWidth - window.innerWidth,
                    scroll: f.scrollHeight - f.clientHeight,
                    reset: reset ? [reset.getBoundingClientRect().width, reset.getBoundingClientRect().height] : null};
        """)

    def test_phone_and_wall_layout(self):
        AppSetting.objects.create(app_id="texty", key="about", value="word " * 55 + "end.")
        for size, min_height in ((PHONE, 128), (WALL, 104)):
            with self.subTest(size=size):
                self.page(size)
                g = self.geometry()
                self.assertAlmostEqual(g["field"], g["inner"], delta=1)  # full row width
                self.assertGreaterEqual(g["height"], min_height)
                self.assertEqual(g["font"], 16)  # no iOS zoom on focus
                self.assertLessEqual(g["sideways"], 0)
                self.assertLessEqual(g["scroll"], 0)  # grown to fit, no inner scrollbar
                self.assertGreaterEqual(min(g["reset"]), 48)
                self.assertTrue(self.browser.find_element(By.CSS_SELECTOR, "[data-site-facts]").is_displayed())

    # -- the hub's wall keyboard ----------------------------------------------------

    def go_key(self):
        return WebDriverWait(self.browser, 5).until(lambda d: next(
            (k for k in d.find_elements(By.CSS_SELECTOR, ".hub-kb .hub-kb-key[data-act='enter']") if k.is_displayed()),
            None))

    def kb_enter(self):
        ActionChains(self.browser).click(self.go_key()).perform()

    def kb_open(self):
        return self.js("return !!document.querySelector('.hub-kb.open')")

    def tap(self, el):
        ActionChains(self.browser).click(el).perform()
        WebDriverWait(self.browser, 5).until(lambda d: self.kb_open())

    def state(self, el):
        return self.js("const f = arguments[0]; return [f.value, f.selectionStart, f.selectionEnd];", el)

    def test_wall_keyboard_next_moves_on_and_keeps_the_text_and_the_selection(self):
        """On a one-paragraph field the go key reads Next and moves to the next field, like a
        one-line field's. The class of bug: the keyboard put a line break over the selection
        before asking the field, so Enter deleted the selected text."""
        field = self.page(keyboard=True)
        self.tap(field)
        self.assertEqual(self.go_key().text.strip(), "Next")
        self.js("const f = arguments[0]; f.value = 'Hello world'; f.setSelectionRange(0, 5);"
                "f.dispatchEvent(new InputEvent('input', {bubbles: true}));", field)
        self.kb_enter()
        WebDriverWait(self.browser, 5).until(lambda d: d.execute_script("return document.activeElement.id") == "hs-idle")
        self.assertTrue(self.kb_open())
        self.assertEqual(self.state(field), ["Hello world", 0, 5])
        self.assertFalse(self.breaks_shown())
        self.assertEqual(self.browser.current_url, self.live_server_url + URL)
        self.assertFalse(AppSetting.objects.filter(app_id="texty").exists())

    def test_wall_keyboard_done_on_the_last_field_closes_and_never_submits(self):
        self.page(keyboard=True, url="/settings/app/plain/")
        field = self.field()
        self.tap(field)
        self.assertEqual(self.go_key().text.strip(), "Done")
        self.js("const f = arguments[0]; f.value = 'Hello world'; f.setSelectionRange(6, 11);"
                "f.dispatchEvent(new InputEvent('input', {bubbles: true}));", field)
        self.kb_enter()
        WebDriverWait(self.browser, 5).until(lambda d: not self.kb_open())
        self.assertNotEqual(self.js("return document.activeElement"), field)
        self.assertEqual(self.state(field), ["Hello world", 6, 11])
        self.assertEqual(self.browser.current_url, self.live_server_url + "/settings/app/plain/")
        self.assertFalse(AppSetting.objects.filter(app_id="plain").exists())

    def test_wall_keyboard_enter_still_breaks_lines_in_other_textareas(self):
        self.page(keyboard=True)
        plain = self.js("const t = document.createElement('textarea'); t.id = 'plain';"
                        "document.querySelector('.hst-card').appendChild(t); return t;")
        self.tap(plain)
        self.assertEqual(self.go_key().text.strip(), "↵")
        self.js("const f = arguments[0]; f.value = 'ab'; f.setSelectionRange(1, 1);", plain)
        self.kb_enter()
        self.assertEqual(plain.get_attribute("value"), "a\nb")

    # -- the save bar ------------------------------------------------------------------

    def test_phone_scrolled_to_the_bottom_the_save_bar_leaves_the_last_row_clear(self):
        self.page(PHONE)
        self.set_value("A family ski cabin.")
        WebDriverWait(self.browser, 5).until(lambda d: self.dirty()[0])
        self.js("document.scrollingElement.scrollTop = 1e6; document.body.scrollTop = 1e6;")
        geo = ("const rows = document.querySelectorAll('.hst-row');"
               "return [rows[rows.length - 1].closest('.hst-card').getBoundingClientRect().bottom,"
               "document.getElementById('hst-dirty').getBoundingClientRect().top];")
        try:  # the bar slides up in 0.18 s
            WebDriverWait(self.browser, 3).until(lambda d: (lambda g: g[0] <= g[1] < 844 - 18)(self.js(geo)))
        except Exception:
            pass
        last, bar = self.js(geo)
        self.assertLess(bar, 844 - 18)
        self.assertLessEqual(last, bar)

    # -- keys that aren't selector-safe ------------------------------------------------

    def test_a_quote_in_a_key_doesnt_stop_the_rows_after_it(self):
        """textsetting.js puts ids in CSS selectors; a key with a quote used to be in the id,
        so the selector threw and the next text row never got its counter or Enter rule."""
        self.page(url="/settings/app/quoted/")
        rows = self.js("""return [...document.querySelectorAll('textarea[data-bdh-text]')].map(t => [
            t.name, !!t._bdhText, document.querySelector('[data-bdh-text-count="' + t.id + '"]').dataset.band || '']);""")
        self.assertEqual(rows, [[ODD_KEY, True, "ok"], ["second", True, "ok"]])
        second = self.browser.find_element(By.ID, "hst-text-2")
        second.click()
        second.send_keys("b" * 48, Keys.ENTER, "x")
        self.assertEqual(second.get_attribute("value"), "b" * 48 + "x")
        self.assertEqual(self.js(
            "return document.querySelector('[data-bdh-text-count=\"hst-text-2\"]').textContent.trim()"), "49 / 50")
        first = self.browser.find_element(By.ID, "hst-text-1")
        first.click()
        first.send_keys("one")
        self.js("document.querySelector('button[data-save]').click()")
        WebDriverWait(self.browser, 10).until(lambda d: AppSetting.objects.filter(app_id="quoted").count() == 2)
        self.assertEqual(dict(AppSetting.objects.filter(app_id="quoted").values_list("key", "value")),
                         {ODD_KEY: "one", "second": "b" * 48 + "x"})
