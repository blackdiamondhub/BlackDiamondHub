"""The wall-screen keyboard in the BDH Display kiosk (#561).

Android's own keyboard came up over ours on the Mercer Island screen: an app
re-rendered its sign-in form and called focus() on a new field in the same
task, before the MutationObserver had set inputmode="none" on it, and Blink
raised Android's keyboard for that focus. keyboard.js now sets it on focusin,
which Blink fires before it decides about Android's keyboard. These run the
hub's copy against the sign-in page; bdh-sdk's tests/test_keyboard.py runs the
same checks on the copy apps load.
"""
from django.test import tag
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from tests.selenium_helpers import SeleniumTestCase, wait_for_paint

# What an app's re-render does: swap the HTML, then focus the new field at once.
RERENDER = """
const [html, id] = arguments;
const box = document.getElementById('kb561') || document.createElement('div');
box.id = 'kb561';
document.querySelector('form').appendChild(box);
box.innerHTML = html;
const el = document.getElementById(id);
el.focus();
return [document.activeElement === el, el.getAttribute('inputmode')];
"""


@tag('selenium')
class KioskKeyboardTest(SeleniumTestCase):
    def setUp(self):
        super().setUp()
        self.marker = None
        self.addCleanup(self.reset)

    def reset(self):
        if self.marker:
            self.browser.execute_cdp_cmd('Page.removeScriptToEvaluateOnNewDocument', {'identifier': self.marker})
        self.browser.execute_cdp_cmd('Emulation.clearDeviceMetricsOverride', {})

    def load(self, kiosk=True, width=1000, height=800):
        # A desktop Chrome (mouse, hover) at a width the touch heuristic alone
        # wouldn't turn the keyboard on for; the kiosk is told apart by the
        # APK's window.BDHDisplay bridge, which it adds to every frame.
        self.browser.execute_cdp_cmd('Page.enable', {})
        if kiosk and not self.marker:
            self.marker = self.browser.execute_cdp_cmd(
                'Page.addScriptToEvaluateOnNewDocument', {'source': 'window.BDHDisplay = {};'})['identifier']
        self.browser.execute_cdp_cmd('Emulation.setDeviceMetricsOverride', {
            'width': width, 'height': height, 'deviceScaleFactor': 1, 'mobile': False})
        self.browser.get(f'{self.live_server_url}/accounts/login/')
        self.browser.execute_script("localStorage.removeItem('hub-kb')")
        wait_for_paint(self.browser)

    def js(self, script, *args):
        return self.browser.execute_script(script, *args)

    def is_open(self):
        return self.js("return !!document.querySelector('.hub-kb.open')")

    def tap_blank(self):
        self.browser.find_element(By.CSS_SELECTOR, '.login-sub').click()

    def test_kiosk_marker_turns_it_on_and_autofocus_stays_quiet(self):
        self.load()
        self.assertTrue(self.js('return !!window.hubKeyboard'))
        username = self.browser.find_element(By.ID, 'id_username')
        self.assertEqual(username.get_attribute('inputmode'), 'none')
        # The sign-in page autofocuses the username; no keyboard until a tap.
        self.assertEqual(self.browser.switch_to.active_element.get_attribute('id'), 'id_username')
        self.assertFalse(self.is_open())

    def test_off_in_a_desktop_browser(self):
        self.load(kiosk=False, width=1920)
        self.assertFalse(self.js('return !!window.hubKeyboard'))
        self.assertNotEqual(self.browser.find_element(By.ID, 'id_username').get_attribute('inputmode'), 'none')

    def test_script_focus_on_a_new_field_is_suppressed_and_opens_ours(self):
        self.load()
        self.tap_blank()
        for html in ('<input id="f" type="text">',
                     '<input id="f" type="email">',
                     '<input id="f" type="password">',
                     '<input id="f" type="number">',
                     '<input id="f" type="text" inputmode="numeric" autocomplete="one-time-code">',
                     '<textarea id="f"></textarea>'):
            with self.subTest(field=html):
                self.assertEqual(self.js(RERENDER, html, 'f'), [True, 'none'])
                WebDriverWait(self.browser, 5).until(lambda d: self.is_open())
                self.assertEqual(self.js("return document.querySelector('.hub-kb-field').id"), 'f')

    def test_number_pad_only_for_digits_only_fields(self):
        self.load()
        self.tap_blank()
        cases = {
            '<input id="f" type="text" inputmode="numeric" autocomplete="one-time-code">': True,
            '<input id="f" type="text" inputmode="numeric" pattern="[0-9]{4,8}">': True,
            '<input id="f" type="tel">': True,
            # Season dates (MM-DD) and drive times (h:mm) need - and :.
            '<input id="f" type="text" inputmode="numeric" placeholder="MM-DD">': False,
            '<input id="f" type="text" inputmode="numeric" pattern="[0-9]{1,2}:[0-9]{2}">': False,
        }
        for html, num in cases.items():
            with self.subTest(field=html):
                self.js(RERENDER, html, 'f')
                self.assertEqual(
                    self.js("return document.querySelector('.hub-kb-keys').classList.contains('num')"), num)

    # -- the keyboard never hides the button that sends the form (PR #563) ----------------------

    def submit_clear_of_keyboard(self, button_id):
        """Wait for the keyboard to finish opening and the page to stop scrolling, then
        [the button sits wholly above the keyboard, a tap at its centre lands on it]."""
        state = """
            const b = document.getElementById(arguments[0]).getBoundingClientRect();
            const kb = document.querySelector('.hub-kb.open');
            if (!kb) return null;
            const top = kb.getBoundingClientRect().top;
            const hit = document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);
            return [b.bottom <= top, !!hit && document.getElementById(arguments[0]).contains(hit),
                    Math.round(top), Math.round(b.bottom), Math.round(scrollY)];
        """
        last = {}

        def settled(d):
            now = self.js(state, button_id)
            done = now is not None and now == last.get('v') and now[2] + 1 >= self.js(
                "return innerHeight - document.querySelector('.hub-kb').offsetHeight")
            last['v'] = now
            return now if done else False

        got = WebDriverWait(self.browser, 5, poll_frequency=0.25).until(settled)
        return got[:2]

    def test_sign_in_stays_above_the_keyboard(self):
        # The wall screen and a smaller kiosk; the username and the password each bring
        # the keyboard up, and Sign in must stay tappable for both.
        for width, height in ((1920, 1080), (1280, 800), (1280, 720)):
            for field in ('id_username', 'id_password'):
                with self.subTest(size=(width, height), field=field):
                    self.load(width=width, height=height)
                    self.browser.find_element(By.ID, field).click()
                    self.assertEqual(self.submit_clear_of_keyboard('login-submit'), [True, True])
                    # Raises if anything (a key row) would take the tap instead.
                    self.browser.find_element(By.ID, 'login-submit').click()

    def test_any_form_low_on_the_page_keeps_its_submit_above_the_keyboard(self):
        self.load(width=1920)
        self.js("""
            const f = document.createElement('form');
            f.id = 'low'; f.style.cssText = 'margin: 0 auto; width: 400px';
            f.onsubmit = () => { window.__sent = true; return false; };
            f.innerHTML = '<input id="low-name" type="text"><p style="height: 120px"></p>' +
                          '<button id="low-go">Save</button>';
            document.querySelector('.content-wrapper').appendChild(f);
            f.scrollIntoView({block: 'end'});
        """)
        self.browser.find_element(By.ID, 'low-name').click()
        self.assertEqual(self.submit_clear_of_keyboard('low-go'), [True, True])
        self.browser.find_element(By.ID, 'low-go').click()
        self.assertTrue(self.js('return window.__sent === true'))