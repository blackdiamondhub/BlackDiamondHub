"""Settings -> Wall screens and the wall screen's own page, in a real browser.

The screen's side is simulated: the hub's grant is captured where it would go
to the page's socket and redeemed with the screen's credential (rig.Wall), and
on the kiosk page a fake app stands in for BDH Display: it offers the page a
message port the way the app does (postWebMessage to the top frame) and
records what the page sends over it.
"""
import time
from unittest.mock import patch

from django.test import tag
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from broker import visitor
from hub import screens
from hub.tests import test_home_edit_ui as home_ui
from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint
from wallscreens import core
from wallscreens.models import ScreenLease, WallScreen

from .rig import Sent, Wall, admin

KIOSK_UA = ("Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/134.0.0.0 Safari/537.36 BDHDisplay/1.18")
BASE = "/settings/wall-screens/"

# Stands in for the kiosk app: window.__offer() posts the page its port, as the app does once a
# hub page has loaded; __bridge records what the page sends; __appSay answers over the port.
FAKE_BRIDGE = """
window.__bridge = [];
window.BDHDisplay = {
    screenId: function () {}, assistantEnabled: function () {}, listenHold: function () { return true; },
    info: function () { return '{}'; },
};
window.__offer = function () {
    var ch = new MessageChannel();
    window.__app = ch.port1;
    ch.port1.onmessage = function (e) { window.__bridge.push(JSON.parse(e.data)); };
    window.postMessage('bdh-wall:v1', '*', [ch.port2]);
    ch.port1.postMessage(JSON.stringify({t: 'hello', enrolled: false}));
};
window.__appSay = function (m) { window.__app.postMessage(JSON.stringify(m)); };
"""
AUTO_OFFER = """
window.addEventListener('load', function () { window.__offer(); });
"""


class _Base(SeleniumTestCase):
    def setUp(self):
        super().setUp()
        screens.reset()
        visitor.clear()
        core._pushed.clear()
        patch("wallscreens.core.kick").start()
        patch("wallscreens.core.stay_now", return_value=(core.NONE, None)).start()
        patch("wallscreens.core._push_offline").start()
        self.addCleanup(patch.stopall)
        self.addCleanup(screens.reset)
        self.stefan = admin()

    def wait(self, cond, timeout=15):
        return WebDriverWait(self.browser, timeout, poll_frequency=0.2).until(cond)

    def toasts(self):
        return [e.text for e in self.browser.find_elements(By.CSS_SELECTOR, ".bdh-toast-text")]


@tag("selenium")
class SettingsPageTests(_Base):
    def setUp(self):
        super().setUp()
        self.kitchen = Wall("Kitchen").boot()
        login_via_browser(self.browser, self.live_server_url, "stefan", "pw-stefan")

    def open(self):
        self.browser.get(self.live_server_url + BASE)
        wait_for_paint(self.browser)

    def row(self, name):
        for r in self.browser.find_elements(By.CSS_SELECTOR, "#wsc-rows .scr"):
            if r.find_element(By.CSS_SELECTOR, "[data-name]").text == name:
                return r
        return None

    # Presses go through the home screen tests' guarded helpers (test_selenium_hold_lint).
    arm_if_hold = home_ui.HomeEditUiTest.arm_if_hold
    wait_armed = home_ui.HomeEditUiTest.wait_armed
    press_down = home_ui.HomeEditUiTest.press_down

    def js(self, script, *args):
        return self.browser.execute_script(script, *args)

    def hold(self, el, seconds=2.0):
        self.press_down(el)
        try:
            time.sleep(seconds)
        finally:
            ActionChains(self.browser).release().perform()

    def test_sign_in_from_settings(self):
        self.open()
        row = self.row("Kitchen")
        btn = row.find_element(By.CSS_SELECTOR, "[data-act=in]")
        self.assertEqual(btn.text, "Sign in as Stefan")
        self.assertEqual(row.find_element(By.CSS_SELECTOR, "[data-text]").text, "Guest view")
        with Sent() as sent:
            self.hold(btn)
            self.wait(lambda d: sent.grants(self.kitchen.channel))
            # The screen's app redeems it.
            self.assertEqual(self.kitchen.redeem(sent.last_grant()).status_code, 200)
            self.wait(lambda d: "Kitchen is signed in as Stefan" in self.toasts())
        self.assertTrue(self.kitchen.user().is_authenticated)
        # The row follows: signed in, with a Sign out button.
        self.wait(lambda d: self.row("Kitchen").find_elements(By.CSS_SELECTOR, "[data-act=out]"), 12)
        self.assertIn("Signed in as Stefan", self.row("Kitchen").find_element(By.CSS_SELECTOR, "[data-text]").text)

    def test_a_short_press_does_nothing(self):
        self.open()
        with Sent() as sent:
            self.hold(self.row("Kitchen").find_element(By.CSS_SELECTOR, "[data-act=in]"), 0.4)
            time.sleep(1.5)
        self.assertEqual(sent.grants(), [])

    def test_no_reply_says_so(self):
        patch("wallscreens.core.ANSWER_S", 2).start()
        self.open()
        with Sent():
            self.hold(self.row("Kitchen").find_element(By.CSS_SELECTOR, "[data-act=in]"))
            self.wait(lambda d: "Kitchen didn\u2019t answer. It\u2019s still in the guest view." in self.toasts(), 12)
        self.wait(lambda d: self.row("Kitchen").find_element(By.CSS_SELECTOR, "[data-act=in]").text
                  == "Not signed in as Stefan", 3)
        res = self.row("Kitchen").find_element(By.CSS_SELECTOR, "[data-res]").text
        self.assertEqual(res, "No reply from the screen. Tap it to wake it, then try again.")
        self.assertFalse(self.kitchen.user().is_authenticated)

    def test_went_offline_outcome_and_state_line_agree(self):
        # The row's state line must not say "Online" next to "The screen went offline."
        self.open()
        with Sent() as sent:
            self.hold(self.row("Kitchen").find_element(By.CSS_SELECTOR, "[data-act=in]"))
            self.wait(lambda d: sent.grants(self.kitchen.channel))
            screens.gone(self.kitchen.channel)
            self.wait(lambda d: self.row("Kitchen").find_element(By.CSS_SELECTOR, "[data-res]").text
                      == "The screen went offline.", 12)
        # Within the outcome's 5 s, before the next 5 s poll would have caught up.
        self.wait(lambda d: self.row("Kitchen").find_element(By.CSS_SELECTOR, "[data-text]").text == "Offline", 3)
        self.assertEqual(self.row("Kitchen").find_element(By.CSS_SELECTOR, "[data-res]").text,
                         "The screen went offline.")

    def test_offline_screen_cant_be_held(self):
        screens.reset()  # its page went away
        self.open()
        btn = self.row("Kitchen").find_element(By.CSS_SELECTOR, "[data-act=in]")
        self.assertFalse(btn.is_enabled())
        self.assertEqual(btn.text, "Offline")

    def test_sign_out_from_settings(self):
        with Sent() as sent:
            core.sign_in(self.kitchen.screen, self.stefan, self.stefan)
            self.kitchen.redeem(sent.last_grant())
        self.open()
        with Sent() as sent:
            self.row("Kitchen").find_element(By.CSS_SELECTOR, "[data-act=out]").click()
            self.wait(lambda d: "Kitchen is signed out" in self.toasts())
            self.assertEqual(len(sent.signouts(self.kitchen.channel)), 1)
        self.assertFalse(self.kitchen.user().is_authenticated)
        self.wait(lambda d: self.row("Kitchen").find_elements(By.CSS_SELECTOR, "[data-act=in]"), 12)

    def test_remove_from_the_edit_panel(self):
        with Sent() as sent:
            core.sign_in(self.kitchen.screen, self.stefan, self.stefan)
            self.kitchen.redeem(sent.last_grant())
        self.open()
        row = self.row("Kitchen")
        row.find_element(By.CSS_SELECTOR, "[data-act=edit]").click()
        say = row.find_element(By.CSS_SELECTOR, "[data-say]").text
        self.assertEqual(say, "Kitchen leaves this list and can\u2019t be signed in from here. "
                              "Set it up again at the screen itself. It signs out now.")
        remove = row.find_element(By.CSS_SELECTOR, "[data-act=remove]")
        self.assertEqual(remove.text, "Remove Kitchen")
        with Sent():
            self.hold(remove)
            self.wait(lambda d: "Kitchen is removed and signed out" in self.toasts())
        self.assertFalse(WallScreen.objects.exists())
        self.assertFalse(self.kitchen.user().is_authenticated)
        self.assertTrue(self.browser.find_element(By.ID, "wsc-empty").is_displayed())

    def test_rename_in_the_edit_panel(self):
        self.open()
        row = self.row("Kitchen")
        row.find_element(By.CSS_SELECTOR, "[data-act=edit]").click()
        box = row.find_element(By.CSS_SELECTOR, "[data-rename]")
        box.clear()
        box.send_keys("Great room")
        row.find_element(By.CSS_SELECTOR, "[data-act=back]").click()
        self.wait(lambda d: "Saved \u2713" in self.toasts())
        self.assertEqual(WallScreen.objects.get().name, "Great room")

    def test_save_name(self):
        self.open()
        row = self.row("Kitchen")
        row.find_element(By.CSS_SELECTOR, "[data-act=edit]").click()
        save = row.find_element(By.CSS_SELECTOR, "[data-act=save]")
        self.assertEqual(save.text, "Save name")
        self.assertFalse(save.is_enabled(), "nothing to save yet")
        box = row.find_element(By.CSS_SELECTOR, "[data-rename]")
        box.clear()
        box.send_keys("Great room")
        self.wait(lambda d: save.is_enabled(), 3)
        self.assertGreaterEqual(self.js("return arguments[0].getBoundingClientRect().height", save), 48)
        # The name comes before the divider and what Remove does.
        order = self.js("""var p = arguments[0]; return ['[data-rename]', '.wsc-panel-div', '[data-say]',
            '[data-act=remove]'].map(function (q) { return p.querySelector(q).getBoundingClientRect().top; });""",
                        row.find_element(By.CSS_SELECTOR, "[data-panel]"))
        self.assertEqual(order, sorted(order), order)
        save.click()
        self.wait(lambda d: "Saved \u2713" in self.toasts())
        self.assertEqual(WallScreen.objects.get().name, "Great room")
        self.wait(lambda d: not save.is_enabled(), 3)

    def test_edit_is_a_48_px_target(self):
        for size in ((1920, 1080), (390, 844)):
            self.browser.set_window_size(*size)
            self.open()
            rect = self.js("var r = arguments[0].getBoundingClientRect(); return [r.width, r.height];",
                           self.row("Kitchen").find_element(By.CSS_SELECTOR, "[data-act=edit]"))
            self.assertGreaterEqual(min(rect), 48, (size, rect))
            self.row("Kitchen").find_element(By.CSS_SELECTOR, "[data-act=edit]").click()
            for q in ("[data-rename]", "[data-act=save]", "[data-act=remove]"):
                h = self.js("return arguments[0].getBoundingClientRect().height",
                            self.row("Kitchen").find_element(By.CSS_SELECTOR, q))
                self.assertGreaterEqual(h, 48, (size, q, h))
        self.browser.set_window_size(1920, 1080)

    def test_remove_with_no_reply_says_it_may_be_gone(self):
        self.open()
        row = self.row("Kitchen")
        row.find_element(By.CSS_SELECTOR, "[data-act=edit]").click()
        self.js("""var f = window.fetch; window.fetch = function (u, o) {
            return /\\/remove\\/$/.test(String(u)) ? Promise.reject(new TypeError('offline')) : f(u, o); };""")
        self.hold(row.find_element(By.CSS_SELECTOR, "[data-act=remove]"))
        self.wait(lambda d: "No reply from the hub. It may have been removed. Reload the page to check."
                  in self.toasts())

    def test_a_screen_set_up_since_appears(self):
        self.open()
        Wall("Bunk room").boot()
        self.wait(lambda d: self.row("Bunk room"), 12)


@tag("selenium")
class WallPageTests(_Base):
    """The wall screen's page: the grant goes only to the app, and the reload rules (UI rule 20)."""

    def setUp(self):
        super().setUp()
        self.browser.execute_cdp_cmd("Emulation.setUserAgentOverride", {"userAgent": KIOSK_UA})
        self.addCleanup(self.browser.execute_cdp_cmd, "Emulation.setUserAgentOverride",
                        {"userAgent": self.browser.execute_script("return navigator.userAgent")
                         .replace(" BDHDisplay/1.18", "")})
        s = self.browser.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": FAKE_BRIDGE})
        self.addCleanup(self.browser.execute_cdp_cmd, "Page.removeScriptToEvaluateOnNewDocument",
                        {"identifier": s["identifier"]})

    def load(self, path="/"):
        self.browser.get(self.live_server_url + path)
        wait_for_paint(self.browser)
        self.assertTrue(self.js("return !!window.BDHWallScreen"), "wallscreen.js loads on kiosk pages")

    def js(self, script, *args):
        return self.browser.execute_script(script, *args)

    def mark(self):
        self.js("window.__mark = 1")

    def signed_in_behind(self):
        """The session the app's redemption would have installed, so the reloaded page is
        really signed in (a notice that doesn't match the page is dropped)."""
        from django.conf import settings
        from django.test import Client

        c = Client()
        c.force_login(self.stefan)
        self.browser.add_cookie({"name": settings.SESSION_COOKIE_NAME,
                                 "value": c.cookies[settings.SESSION_COOKIE_NAME].value, "path": "/"})

    def reloaded(self):
        return self.js("return window.__mark !== 1 && document.readyState === 'complete'")

    GRANT = "G" * 43

    def sent(self):
        return self.js("return window.__bridge")

    def test_grant_goes_only_over_the_apps_port(self):
        self.load()
        self.js("BDHWallScreen.signin(arguments[0])", self.GRANT)
        self.assertEqual(self.sent(), [], "no port yet: queued, not handed over")
        # A frame on the page offering its own port is ignored (e.source is that frame).
        self.js("""
            var f = document.createElement('iframe'); document.body.appendChild(f);
            var ch = new MessageChannel(); window.__evil = [];
            ch.port1.onmessage = function (e) { window.__evil.push(e.data); };
            ch.port1.postMessage(JSON.stringify({t: 'hello', enrolled: true}));
            f.contentWindow.__p = ch.port2;
            f.contentWindow.eval("parent.postMessage('bdh-wall:v1', '*', [window.__p])");""")
        time.sleep(0.3)
        self.js("BDHWallScreen.signin(arguments[0])", self.GRANT)
        time.sleep(0.3)
        self.assertEqual(self.js("return window.__evil"), [], "the frame's port got nothing")
        self.js("window.__offer()")
        self.wait(lambda d: self.sent() == [{"t": "redeem", "grant": self.GRANT}], 5)
        self.assertEqual(self.js("return window.__evil"), [], "the frame's port got nothing")
        # A second port (a page script trying its own) is ignored: the first one stays.
        self.js("""var ch = new MessageChannel(); window.__second = [];
                   ch.port1.onmessage = function (e) { window.__second.push(e.data); };
                   window.postMessage('bdh-wall:v1', '*', [ch.port2]);""")
        time.sleep(0.3)
        self.js("BDHWallScreen.signin(arguments[0])", "H" * 43)
        self.wait(lambda d: len(self.sent()) == 2, 5)
        self.assertEqual(self.sent()[-1], {"t": "redeem", "grant": "H" * 43})
        self.assertEqual(self.js("return window.__second"), [])
        # Malformed grants never reach the app.
        self.js("BDHWallScreen.signin('short'); BDHWallScreen.signin(\"x');alert(1)//\" + 'a'.repeat(30))")
        time.sleep(0.3)
        self.assertEqual(len(self.sent()), 2)

    def test_not_in_frames(self):
        self.load()
        in_frame = self.js("""
            var f = document.createElement('iframe'); f.src = '/'; document.body.appendChild(f);
            return new Promise(function (ok) { f.onload = function () {
                ok(typeof f.contentWindow.BDHWallScreen); }; });""")
        self.assertEqual(in_frame, "undefined")

    def test_sign_in_reloads_only_when_idle(self):
        self.load()
        self.js("window.__idle = false; bdhClock.canReload = function () { return window.__idle; }")
        self.mark()
        self.signed_in_behind()
        self.js("BDHWallScreen.result({ok: true, name: 'Stefan', reason: 'manual'})")
        time.sleep(6.5)
        self.assertFalse(self.reloaded(), "a sign-in doesn't reload a screen someone is using")
        self.js("window.__idle = true")
        self.wait(lambda d: self.reloaded(), 10)
        wait_for_paint(self.browser)
        self.wait(lambda d: "Signed in as Stefan from Settings" in self.toasts(), 5)

    def test_stay_sign_in_toast(self):
        self.load()
        self.js("bdhClock.canReload = function () { return true; }")
        self.mark()
        self.signed_in_behind()
        self.js("BDHWallScreen.result({ok: true, name: 'Stefan', reason: 'stay'})")
        self.wait(lambda d: self.reloaded(), 10)
        self.wait(lambda d: "Signed in as Stefan for the admin stay" in self.toasts(), 5)

    def test_a_sign_in_notice_on_a_page_still_signed_out_is_dropped(self):
        # The redemption failed after all, or a sign-out landed first: never "Signed in" on a guest page.
        self.load()
        self.js("bdhClock.canReload = function () { return true; }")
        self.mark()
        self.js("BDHWallScreen.result({ok: true, name: 'Stefan', reason: 'stay'})")
        self.wait(lambda d: self.reloaded(), 10)
        wait_for_paint(self.browser)
        time.sleep(1.5)
        self.assertEqual(self.toasts(), [])

    def test_failed_result_does_nothing(self):
        self.load()
        self.js("bdhClock.canReload = function () { return true; }")
        self.mark()
        self.js("BDHWallScreen.result({ok: false, error: 'failed'})")
        time.sleep(6)
        self.assertFalse(self.reloaded())

    def test_sign_out_wins_over_a_waiting_sign_in_reload(self):
        # A sign-in waits for the screen to be idle; a sign-out meanwhile reloads at once, and the
        # page then says it's signed out, not signed in.
        self.load()
        self.js("bdhClock.canReload = function () { return false; }")
        self.mark()
        self.js("BDHWallScreen.result({ok: true, name: 'Stefan', reason: 'manual'})")
        time.sleep(1)
        self.assertFalse(self.reloaded())
        self.js("BDHWallScreen.signedOut('manual')")
        self.wait(lambda d: self.reloaded(), 4)
        wait_for_paint(self.browser)
        self.wait(lambda d: "Signed out. This screen shows the guest view." in self.toasts(), 5)
        self.mark()
        time.sleep(6)
        self.assertFalse(self.reloaded(), "the waiting sign-in reload didn't run after all")
        self.assertNotIn("Signed in as Stefan from Settings", self.toasts())

    def test_a_sign_out_held_by_a_pop_up_still_beats_the_sign_in_reload(self):
        # The sign-out waits for an open pop-up; the screen going idle meanwhile must not let
        # the earlier sign-in reload run and show "Signed in".
        self.load()
        self.js("bdhClock.canReload = function () { return window.__idle === true; }")
        self.js("window.__open = true; BDHAlerts.isOpen = function () { return window.__open; }")
        self.mark()
        self.js("BDHWallScreen.result({ok: true, name: 'Stefan', reason: 'manual'})")
        self.js("BDHWallScreen.signedOut('manual')")
        self.js("window.__idle = true")
        time.sleep(7)
        self.assertFalse(self.reloaded(), "the sign-in reload ran while the sign-out waited")
        self.js("window.__open = false")
        self.wait(lambda d: self.reloaded(), 4)
        wait_for_paint(self.browser)
        self.wait(lambda d: "Signed out. This screen shows the guest view." in self.toasts(), 5)
        self.assertNotIn("Signed in as Stefan from Settings", self.toasts())

    def test_sign_out_reloads_at_once(self):
        self.load()
        self.js("bdhClock.canReload = function () { return false; }")
        self.mark()
        self.js("BDHWallScreen.signedOut('manual')")
        self.wait(lambda d: self.reloaded(), 4)
        self.wait(lambda d: "Signed out. This screen shows the guest view." in self.toasts(), 5)

    def test_sign_out_waits_for_an_open_pop_up(self):
        self.load()
        self.js("window.__open = true; BDHAlerts.isOpen = function () { return window.__open; }")
        self.mark()
        self.js("BDHWallScreen.signedOut('manual')")
        time.sleep(3)
        self.assertFalse(self.reloaded(), "a doorbell pop-up is never reloaded away")
        self.js("window.__open = false")
        self.wait(lambda d: self.reloaded(), 4)

    def test_reload_behind_the_saver_keeps_it_up_without_a_toast(self):
        self.load()
        self.js("BDHSaver.show()")
        self.wait(lambda d: self.js("return BDHSaver.isUp()"), 10)
        self.mark()
        self.js("BDHWallScreen.signedOut('manual')")
        self.wait(lambda d: self.reloaded(), 6)
        wait_for_paint(self.browser)
        self.wait(lambda d: self.js("return !!(window.BDHSaver && BDHSaver.isUp())"), 10)
        time.sleep(1)
        self.assertEqual(self.toasts(), [])
        # The notice waits for the saver: whoever wakes the screen learns why it's in the guest view.
        self.js("BDHSaver.hide()")
        self.wait(lambda d: "Signed out. This screen shows the guest view." in self.toasts(), 5)

    def test_sign_in_behind_the_saver_says_nothing_later(self):
        self.load()
        self.js("BDHSaver.show()")
        self.wait(lambda d: self.js("return BDHSaver.isUp()"), 10)
        self.js("bdhClock.canReload = function () { return true; }")
        self.mark()
        self.js("BDHWallScreen.result({ok: true, name: 'Stefan', reason: 'stay'})")
        self.wait(lambda d: self.reloaded(), 10)
        wait_for_paint(self.browser)
        self.wait(lambda d: self.js("return !!(window.BDHSaver && BDHSaver.isUp())"), 10)
        self.js("BDHSaver.hide()")
        time.sleep(1.5)
        self.assertEqual(self.toasts(), [])

    def test_set_up_hands_the_code_to_the_app(self):
        self.load()
        self.assertFalse(self.js("return BDHWallScreen.canEnrol()"), "no app port yet")
        self.js("window.__offer()")
        self.wait(lambda d: self.js("return BDHWallScreen.canEnrol()"), 5)
        self.js("window.__r = null; BDHWallScreen.enrol('c'.repeat(43), 't'.repeat(64))"
                ".then(function (r) { window.__r = r; })")
        self.wait(lambda d: self.sent() == [{"t": "enrol", "code": "c" * 43, "csrf": "t" * 64}], 5)
        self.js("window.__appSay({t: 'enrolled', r: {ok: true, name: 'Kitchen'}})")
        self.wait(lambda d: self.js("return window.__r") == {"ok": True, "name": "Kitchen"}, 5)

    def test_speaker_ticket_comes_only_over_the_apps_port(self):
        # #597: the kiosk app hands the page the hub's speaker ticket after its native check-in.
        self.load()
        self.assertTrue(self.js("return !!window.BDHSpeaker"), "speaker.js loads on kiosk pages")
        self.js("""window.__tickets = []; var t = BDHSpeaker.ticket;
                   BDHSpeaker.ticket = function (v) { window.__tickets.push(v); t(v); };""")
        # A frame offering its own port and posting a ticket is ignored.
        self.js("""
            var f = document.createElement('iframe'); document.body.appendChild(f);
            var ch = new MessageChannel(); window.__evilPort = ch.port1;
            f.contentWindow.__p = ch.port2;
            f.contentWindow.eval("parent.postMessage('bdh-wall:v1', '*', [window.__p])");
            setTimeout(function () { ch.port1.postMessage(JSON.stringify({t: 'speaker', ticket: 'E'.repeat(40)})); },
                       100);""")
        time.sleep(0.5)
        self.assertEqual(self.js("return window.__tickets"), [])
        # A frame of the page gets no speaker at all.
        self.assertFalse(self.js("return !!document.querySelector('iframe').contentWindow.BDHSpeaker"))
        self.js("window.__offer()")
        self.js("window.__appSay({t: 'speaker', ticket: 'T'.repeat(40)})")
        self.wait(lambda d: self.js("return window.__tickets") == ["T" * 40], 5)


@tag("selenium")
class SetUpRowTests(_Base):
    """The "This screen" set-up row: only at a kiosk, with an admin signed in there, not yet set up."""

    def setUp(self):
        super().setUp()
        self.browser.execute_cdp_cmd("Emulation.setUserAgentOverride", {"userAgent": KIOSK_UA})
        self.addCleanup(self.browser.execute_cdp_cmd, "Emulation.setUserAgentOverride",
                        {"userAgent": self.browser.execute_script("return navigator.userAgent")
                         .replace(" BDHDisplay/1.18", "")})
        s = self.browser.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument",
                                         {"source": FAKE_BRIDGE + AUTO_OFFER})
        self.addCleanup(self.browser.execute_cdp_cmd, "Page.removeScriptToEvaluateOnNewDocument",
                        {"identifier": s["identifier"]})
        login_via_browser(self.browser, self.live_server_url, "stefan", "pw-stefan")

    def test_set_up_this_screen(self):
        self.browser.get(self.live_server_url + BASE)
        wait_for_paint(self.browser)
        setup = self.browser.find_element(By.ID, "wsc-setup")
        self.wait(lambda d: setup.is_displayed(), 5)
        self.assertIn("Not set up for remote sign-in", setup.text)
        self.assertIn("Set it up to sign it in and out from Settings on a phone.", setup.text)
        self.assertEqual(setup.find_elements(By.CSS_SELECTOR, ".tag"), [], "no This screen chip on the set-up row")
        go = self.browser.find_element(By.ID, "wsc-setup-go")
        self.assertEqual(go.text, "Set up remote sign-in")
        name = self.browser.find_element(By.ID, "wsc-setup-name")
        self.assertEqual((name.get_attribute("value"), name.get_attribute("placeholder")), ("", "Like Great room"))
        self.assertFalse(go.is_enabled(), "disabled until there's a name")
        name.send_keys("   ")
        self.assertFalse(go.is_enabled())
        name.clear()
        name.send_keys("Kitchen")
        self.wait(lambda d: go.is_enabled(), 3)
        # Layout: the button sits inside its row on one line (it once spilled out of the card).
        box = self.browser.execute_script(
            "var b=arguments[0].getBoundingClientRect(), r=arguments[1].getBoundingClientRect();"
            "return [b.right <= r.right + 0.5, b.height <= 60, arguments[0].scrollWidth <= arguments[0].clientWidth];",
            go, setup)
        self.assertEqual(box, [True, True, True], "set-up button inside the row, one line, text not clipped")
        go.click()
        # The page got a one-use code and handed it, with its CSRF token, to the app.
        self.wait(lambda d: d.execute_script("return window.__bridge.length") == 1, 5)
        m = self.browser.execute_script("return window.__bridge[0]")
        self.assertEqual(m["t"], "enrol")
        code, csrf = m["code"], m["csrf"]
        # The app enrols (natively, with the WebView's cookie): simulate it with the browser's session.
        sessionid = self.browser.get_cookie("sessionid")["value"]
        from django.test import Client

        c = Client(enforce_csrf_checks=True, HTTP_USER_AGENT=KIOSK_UA)
        c.cookies["sessionid"] = sessionid
        r = c.post("/wall-screens/device/enrol/", '{"code": "%s", "secret": "%s"}' % (code, "s" * 43),
                   content_type="application/json", HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(r.status_code, 200, r.content)
        self.browser.execute_script("window.__appSay({t: 'enrolled', r: {ok: true, name: 'Kitchen'}})")
        # The page reloads: the screen is now a normal row, tagged "This screen".
        self.wait(lambda d: d.find_elements(By.CSS_SELECTOR, "#wsc-rows .scr .tag"), 10)
        self.wait(lambda d: any("Kitchen can now be signed in from Settings" in t for t in
                                [e.text for e in d.find_elements(By.CSS_SELECTOR, ".bdh-toast-text")]), 5)
        self.assertEqual(self.browser.find_elements(By.ID, "wsc-setup"), [], "set up: no set-up row any more")
        lease = ScreenLease.objects.get(screen=WallScreen.objects.get())
        self.assertEqual(lease.session_key, sessionid)

    def test_no_set_up_row_on_a_phone(self):
        self.browser.set_window_size(390, 844)
        self.addCleanup(self.browser.set_window_size, 1920, 1080)
        self.browser.get(self.live_server_url + BASE)
        wait_for_paint(self.browser)
        time.sleep(0.5)
        self.assertFalse(self.browser.find_element(By.ID, "wsc-setup").is_displayed())
