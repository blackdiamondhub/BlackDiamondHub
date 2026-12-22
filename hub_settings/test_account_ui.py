"""The account card's script in a real browser (#592; review A5, A9, A13): a formatted code is cleaned as the
SDK cleans it, a sign-in that is still finishing keeps its button busy through the polling window before the
reload note shows, and a lost answer redraws as "GE didn't answer" without sending the tap again."""
import time
from unittest import mock

from django.contrib.auth.models import User
from django.test import override_settings, tag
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
    """GE took the code; the connector is still finishing the sign-in afterwards."""

    def __call__(self, install, method, path, payload, **kw):
        got = super().__call__(install, method, path, payload, **kw)
        if payload.get("hook") == "account_accept" and self.result.get("outcome") == "accepted":
            self.state = {"state": "finishing"}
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
        return WebDriverWait(self.browser, timeout, poll_frequency=0.1).until(lambda d: check())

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
