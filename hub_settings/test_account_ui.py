"""The account card's script in a real browser (#592; review A5, A9, A13): a formatted code is cleaned as the
SDK cleans it, a sign-in that is still finishing keeps its button busy through the polling window before the
reload note shows, and a lost answer redraws as "GE didn't answer" without sending the tap again."""
import time
from unittest import mock

from django.contrib.auth.models import User
from django.test import override_settings, tag
from selenium.common.exceptions import StaleElementReferenceException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from broker import remote
from broker.tests.base import make_install, reset_broker
from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint

from . import store, vault
from .models import AppSetting
from .test_account import PLUGINS, FakeApp, ge_manifest

URL = "/settings/app/smarthq/"
CODE = {"state": "needs_mfa", "mfa_stage": "code", "challenge": "c-code-1", "purpose": "mfa"}


class FinishingApp(FakeApp):
    """GE took the code; the connector is still finishing the sign-in afterwards. ``then_down``: after a tap
    the app can't be read any more ("lost": and the tap's own answer never came back either)."""

    then_down = None

    def __call__(self, install, method, path, payload, **kw):
        got = super().__call__(install, method, path, payload, **kw)
        if payload.get("hook") == "account_accept" and self.result.get("outcome") == "accepted":
            self.state = {"state": "finishing"}
        if payload.get("hook") == "account_accept" and self.then_down:
            self.down = True
            if self.then_down == "lost":
                import requests

                raise requests.Timeout("slow")
        return got


@tag("selenium")
@override_settings(HUB_PLUGINS=PLUGINS)
class AccountCardUiTest(SeleniumTestCase):
    def setUp(self):
        super().setUp()
        reset_broker()
        self.addCleanup(reset_broker)
        store.clear()
        self.addCleanup(store.clear)
        vault.set_provider(vault.StaticKeyProvider(("k1", b"\x05" * 32)))
        self.addCleanup(vault.set_provider, None)
        self.install = make_install("smarthq", manifest=ge_manifest())
        from appliances import registry

        registry.record("smarthq", "", self.install.manifest)
        User.objects.create_superuser("admin", "a@example.com", "pw-12345")
        AppSetting.objects.create(app_id="smarthq", key="email", value="s@example.com")
        vault.set_secret("smarthq", "password", "pw-not-shown")
        self.app = FinishingApp(state=dict(CODE))
        for target, value in (("broker.remote.signed_request", self.app),
                              ("broker.remote.fetch_manifest", lambda install, **kw: None),
                              # The live server's peer is 127.0.0.1; the card is drawn as on the home network.
                              ("hub_settings.account.lan_origin", lambda request: True)):
            p = mock.patch(target, value)
            p.start()
            self.addCleanup(p.stop)
        self.browser.delete_all_cookies()
        login_via_browser(self.browser, self.live_server_url, "admin", "pw-12345")
        self.browser.get(self.live_server_url + URL)
        wait_for_paint(self.browser)
        WebDriverWait(self.browser, 10).until(lambda d: d.find_elements(By.ID, "sq-code"))

    def js(self, script, *args):
        return self.browser.execute_script(script, *args)

    def type_code(self, text):
        self.js("const f = document.getElementById('sq-code'); f.focus(); f.value = arguments[0];"
                "f.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertFromPaste'}));", text)

    def sign_in(self):
        return self.browser.find_element(By.CSS_SELECTOR, '#account [data-acct="mfa_verify"]')

    def wait(self, check, timeout=10):
        # The script replaces the card's HTML while a check may be reading it: a stale element is "not yet".
        return WebDriverWait(self.browser, timeout, poll_frequency=0.1,
                             ignored_exceptions=(StaleElementReferenceException,)).until(lambda d: check())

    def test_a_formatted_paste_is_cleaned_as_the_sdk_does(self):
        self.type_code("482\u2013913")  # an en dash, as a mail client may format it
        self.assertTrue(self.sign_in().is_enabled())
        self.sign_in().click()
        self.wait(lambda: self.app.taps())
        self.assertEqual(self.app.taps()[0]["code"], "482913")

    def test_finishing_keeps_the_button_busy_through_the_poll_then_shows_the_reload_note(self):
        self.app.result = {"outcome": "accepted"}
        self.js("window.bdhAccountPollMs = 300; window.bdhAccountPollForMs = 2500;")
        self.type_code("482913")
        started = time.monotonic()
        self.sign_in().click()
        self.wait(lambda: self.app.taps())
        time.sleep(1.2)
        # Still inside the window: the tapped button is busy, the reload note and button not shown yet.
        btn = self.sign_in()
        self.assertFalse(btn.is_enabled())
        self.assertIn("Signing in", btn.text)
        self.assertFalse(self.js("return [...document.querySelectorAll('#account [data-after-poll]')]"
                                 ".some(e => !e.hidden && e.offsetParent !== null)"))
        # After it: "Checking the sign-in…" with the reload note and button.
        self.wait(lambda: self.js("return [...document.querySelectorAll('#account [data-after-poll]')]"
                                  ".some(e => !e.hidden && e.offsetParent !== null)"), timeout=10)
        self.assertGreater(time.monotonic() - started, 2.4)
        text = self.browser.find_element(By.ID, "account").text
        # The spinner has stopped; Code sent above the reload note (ux review U1).
        self.assertIn("Code sent", text)
        self.assertNotIn("Checking the sign-in", text)
        self.assertFalse(self.js("return !!document.querySelector('#account .fa-spinner')"))
        self.assertIn("GE took the code.", text)
        self.assertLess(text.index("Code sent"), text.index("GE took the code."))
        self.assertTrue(self.browser.find_element(By.CSS_SELECTOR, "#account [data-acct-reload]").is_displayed())
        self.assertEqual(len(self.app.taps()), 1)

    def test_an_accept_that_is_still_finishing_ends_with_neutral_copy(self):
        # Review r3 hub 2: an Accept (or Allow) hop pending at GE never reads as "Code sent" or "GE took the code".
        from .account import FINISHING_AFTER, FINISHING_NOTE

        self.app.state = {"state": "needs_terms", "challenge": "c-terms-1", "purpose": "terms"}
        self.app.result = {"outcome": "accepted"}
        self.browser.get(self.live_server_url + URL)
        wait_for_paint(self.browser)
        self.js("window.bdhAccountPollMs = 300; window.bdhAccountPollForMs = 1500;")
        self.browser.find_element(By.CSS_SELECTOR, '#account [data-acct="accept"]').click()
        self.wait(lambda: self.js("return [...document.querySelectorAll('#account [data-after-poll]')]"
                                  ".some(e => !e.hidden && e.offsetParent !== null)"), timeout=10)
        text = self.account_text()
        self.assertIn(FINISHING_AFTER[0], text)
        self.assertIn(FINISHING_NOTE, text)
        self.assertNotIn("Code sent", text)
        self.assertNotIn("GE took the code", text)
        self.assertFalse(self.js("return !!document.querySelector('#account .fa-spinner')"))
        self.assertEqual(len(self.app.taps()), 1)

    def test_one_deadline_and_one_tap_across_starting_and_finishing(self):
        # Review r4 hub 1: a move between the two waiting states near the deadline neither restarts the window
        # nor forgets this page's own tap: Reload shows on time, and the card still reads as Code sent.
        self.app.result = {"outcome": "accepted"}
        self.js("window.bdhAccountPollMs = 250; window.bdhAccountPollForMs = 3000;")
        self.type_code("482913")
        started = time.monotonic()
        self.sign_in().click()
        self.wait(lambda: self.app.taps())
        time.sleep(max(0, started + 1.6 - time.monotonic()))
        self.app.state = {"state": "starting"}
        time.sleep(max(0, started + 2.4 - time.monotonic()))
        self.app.state = {"state": "finishing"}
        self.wait(lambda: self.js("return [...document.querySelectorAll('#account [data-after-poll]')]"
                                  ".some(e => !e.hidden && e.offsetParent !== null)"), timeout=10)
        took = time.monotonic() - started
        self.assertGreater(took, 2.9)
        self.assertLess(took, 4.2)  # a restarted window would end at 1.6 s + 3 s or later
        text = self.account_text()
        self.assertIn("Code sent", text)  # the tap's via survived the move through starting
        self.assertFalse(self.js("return !!document.querySelector('#account .fa-spinner')"))
        self.assertTrue(self.browser.find_element(By.CSS_SELECTOR, "#account [data-acct-reload]").is_displayed())
        self.assertEqual(len(self.app.taps()), 1)

    def test_a_card_read_during_another_screens_tap_stops_spinning(self):
        # Review r3 hub 2: "starting" (another screen's tap under way) polls for a bounded window, redraws as
        # soon as the state settles, or else stops the spinner and offers Reload.
        from .account import FINISHING_AFTER

        # The page starts polling on load: shorten its window before any of its scripts run.
        got = self.browser.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
            "source": "window.bdhAccountPollMs = 300; window.bdhAccountPollForMs = 1500;"})
        self.addCleanup(self.browser.execute_cdp_cmd, "Page.removeScriptToEvaluateOnNewDocument",
                        {"identifier": got["identifier"]})
        self.app.state = {"state": "starting"}
        self.browser.get(self.live_server_url + URL)
        wait_for_paint(self.browser)
        self.assertTrue(self.js("return !!document.querySelector('#account .fa-spinner')"))
        # Stuck: the window ends, the spinner stops and Reload shows.
        self.wait(lambda: self.js("return [...document.querySelectorAll('#account [data-after-poll]')]"
                                  ".some(e => !e.hidden && e.offsetParent !== null)"), timeout=10)
        self.assertFalse(self.js("return !!document.querySelector('#account .fa-spinner')"))
        self.assertIn(FINISHING_AFTER[0], self.account_text())
        self.assertTrue(self.browser.find_element(By.CSS_SELECTOR, "#account [data-acct-reload]").is_displayed())
        # Settles while polling: the card redraws at once.
        self.app.state = {"state": "starting"}
        self.browser.get(self.live_server_url + URL)
        wait_for_paint(self.browser)
        self.app.state = dict(CODE)
        self.wait(lambda: self.browser.find_elements(By.ID, "sq-code"), timeout=10)
        self.assertFalse(self.js("return !!document.querySelector('#account .fa-spinner')"))
        self.assertEqual(self.app.taps(), [])

    def test_a_lost_answer_says_ge_didnt_answer_and_sends_nothing_more(self):
        # The tap reaches the hub, but its answer never reaches the page.
        self.js("const f = window.fetch; window.fetch = function (u, o) {"
                " if (o && o.method === 'POST') return f(u, o).then(() => { throw new TypeError('lost'); });"
                " return f(u, o); };")
        self.type_code("482913")
        self.sign_in().click()
        self.wait(lambda: "GE didn\u2019t answer" in self.browser.find_element(By.ID, "account").text
                  or "GE didn't answer" in self.browser.find_element(By.ID, "account").text)
        self.assertEqual(len(self.app.taps()), 1)
        self.assertEqual(self.js("return document.getElementById('sq-code').value"), "482913")
        self.assertTrue(self.sign_in().is_enabled())  # the same code can be tried again by hand
        time.sleep(1)
        self.assertEqual(len(self.app.taps()), 1)  # no retry

    def test_a_csrf_refusal_restores_the_card(self):
        # Review R3: the hub's real JSON 403 from the CSRF check (no view ran, nothing was sent). The card
        # comes back with the typed code, the button usable and a note above the buttons (U2).
        self.js("document.querySelectorAll('input[name=csrfmiddlewaretoken]').forEach(e => { e.value = 'x'.repeat(64); })")
        status = self.js("return fetch(document.getElementById('account').dataset.url, {method: 'POST',"
                         " credentials: 'same-origin', headers: {'X-CSRFToken': 'x'.repeat(64), 'Accept': 'application/json'},"
                         " body: new URLSearchParams({action: 'mfa_verify', challenge: 'c'})})"
                         ".then(r => r.json().then(j => [r.status, j.error]))")
        self.assertEqual(status, [403, "csrf"])  # what the card's own post gets
        self.type_code("482913")
        self.sign_in().click()
        self.wait(lambda: "The hub refused that before anything was sent."
                  in self.js("return document.getElementById('account').innerText"))  # the card is replaced
        self.assertEqual(self.app.taps(), [])
        self.assertEqual(self.js("return document.getElementById('sq-code').value"), "482913")
        self.assertTrue(self.sign_in().is_enabled())
        self.assertEqual(self.sign_in().text, "Sign in")
        self.assertFalse(self.js("return !!document.querySelector('#account .fa-spinner')"))
        self.assertTrue(self.js("const n = [...document.querySelectorAll('#account .hst-note')].pop();"
                                " const b = document.querySelector('#account [data-acct=\"mfa_verify\"]');"
                                " return !!(n.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);"))

    def test_a_used_challenge_offers_refresh_which_keeps_the_code(self):
        # Review R1: the card's challenge was used elsewhere; no live tap, Refresh reads a new one.
        from django.utils import timezone

        from .models import AccountChallenge

        AccountChallenge.objects.update(consumed_at=timezone.now())
        self.browser.get(self.live_server_url + URL)
        wait_for_paint(self.browser)
        self.type_code("482913")
        self.assertFalse(self.sign_in().is_enabled())
        self.app.state = {**CODE, "challenge": "c-code-2"}
        self.browser.find_element(By.CSS_SELECTOR, "#account [data-acct-refresh]").click()
        self.wait(lambda: self.js("return !document.getElementById('account').hasAttribute('data-locked')"))
        self.assertEqual(self.js("return document.getElementById('sq-code').value"), "482913")
        self.assertTrue(self.sign_in().is_enabled())
        self.assertEqual(self.app.taps(), [])

    def account_text(self):
        return self.js("return document.getElementById('account').innerText")

    def test_a_lost_sign_in_with_the_app_unreadable_keeps_the_line_and_the_code(self):
        # Review R2: the Sign in may have reached GE, and the recovery read can't reach the app either. The
        # card keeps the Sign in line, the typed code and offers Refresh; nothing is resent.
        line = "Not signed in yet: GE didn't answer. Wait a minute, then tap Sign in again with the same code."
        for how in ("browser", "lost"):
            with self.subTest(how=how):
                self.app.down, self.app.calls = False, []
                self.app.state = {**CODE, "challenge": f"c-{how}"}
                self.browser.get(self.live_server_url + URL)
                wait_for_paint(self.browser)
                if how == "browser":  # the hub's answer never reaches the page
                    self.app.then_down = "down"
                    self.js("const f = window.fetch; window.fetch = function (u, o) {"
                            " if (o && o.method === 'POST') return f(u, o).then(() => { throw new TypeError('lost'); });"
                            " return f(u, o); };")
                else:  # the hub's own dispatch timed out after reaching the app
                    self.app.then_down = "lost"
                self.type_code("482913")
                self.sign_in().click()
                self.wait(lambda: line in self.account_text())
                self.assertEqual(len(self.app.taps()), 1)
                self.assertEqual(self.js("return document.getElementById('sq-code').value"), "482913")
                self.assertFalse(self.js("return document.getElementById('sq-code').readOnly"))
                self.assertFalse(self.js("return !!document.querySelector('#account .fa-spinner')"))
                refresh = self.browser.find_element(By.CSS_SELECTOR, "#account [data-acct-refresh]")
                self.assertFalse(self.sign_in().is_enabled())
                # Still down: Refresh keeps the card and the code.
                refresh.click()
                time.sleep(0.8)
                self.assertIn(line, self.account_text())
                self.assertEqual(self.js("return document.getElementById('sq-code').value"), "482913")
                # Back up: Refresh draws the app's card with the code kept, still not resent.
                self.app.then_down, self.app.down = None, False
                self.app.state = {**CODE, "challenge": f"c-{how}-2"}
                self.browser.find_element(By.CSS_SELECTOR, "#account [data-acct-refresh]").click()
                self.wait(lambda: not self.js("return document.getElementById('account').hasAttribute('data-locked')"))
                self.assertEqual(self.js("return document.getElementById('sq-code').value"), "482913")
                self.assertTrue(self.sign_in().is_enabled())
                self.assertEqual(len(self.app.taps()), 1)

    def test_a_wait_that_outlives_the_challenge_never_enables_a_stale_button(self):
        # Review R1: a cooldown (here a daily limit) that ends after the challenge's ten minutes. When the wait
        # ends the card is read again instead of re-enabling the button; nothing stale is ever tapped.
        from datetime import timedelta

        from django.utils import timezone

        from .models import AccountChallenge

        for how in ("same", "new", "down"):
            with self.subTest(how=how):
                self.app.down, self.app.calls = False, []
                self.app.state = {**CODE, "challenge": f"c-wait-{how}", "last_error": "daily_limit",
                                  "retry_at": time.time() + 3 * 3600}
                self.browser.get(self.live_server_url + URL)
                wait_for_paint(self.browser)
                send = '#account [data-acct="mfa_send"]'
                self.assertTrue(self.js(f"return document.querySelector('{send}').hasAttribute('data-until')"))
                expires = float(self.js("return document.getElementById('account').dataset.expires"))
                self.assertLess(expires, time.time() + 3 * 3600)
                # Hours pass: the challenge's row runs out, then the wait does.
                AccountChallenge.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
                if how == "new":
                    self.app.state = {**CODE, "challenge": "c-wait-fresh"}
                elif how == "down":
                    self.app.down = True
                self.js("const c = document.getElementById('account'); c.dataset.expires = String(Date.now() / 1000 - 1);"
                        f"document.querySelector('{send}').dataset.until = String(Date.now() / 1000 + 1);")
                seen = []
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline:  # never enabled with the old challenge
                    seen.append(self.js("const c = document.getElementById('account'), b = c.querySelector("
                                        "'[data-acct=\"mfa_send\"]'); return [c.dataset.challenge, !!b && !b.disabled];"))
                    time.sleep(0.1)
                self.assertNotIn([f"c-wait-{how}", True], seen)
                text = self.account_text()
                if how == "new":  # the read brought the app's new challenge: a live button
                    self.assertEqual(seen[-1], ["c-wait-fresh", True])
                else:  # the old one only (or no read): Refresh and the out-of-date line
                    self.assertIn("This page is out of date: the sign-in was used or opened on another screen. "
                                  "Tap Refresh to update it.", text)
                    self.assertTrue(self.browser.find_elements(By.CSS_SELECTOR, "#account [data-acct-refresh]"))
                self.assertEqual(self.app.taps(), [])
