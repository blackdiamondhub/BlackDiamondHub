"""Selenium: the Controls section and Settings → Connectors' control rows in a real browser (plan §7).

``ControlsFlowTests`` run in CI. ``ControlsShotsTests`` is the §8.6 screenshot sweep: it runs only
with ``BDH_SHOTS=<dir>`` set and writes one PNG per state, width and theme there.
"""
import base64
import json
import math
import os
import time
from datetime import timedelta
from datetime import timezone as dt_timezone
from pathlib import Path
from unittest import mock, skipUnless

from django.contrib.auth import get_user_model
from django.test import override_settings, tag
from django.urls import reverse
from django.utils import timezone
from selenium.common.exceptions import StaleElementReferenceException
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from appliances.control import pipeline, policy, rate, ui
from appliances.control.common import ACCEPTED, GUEST, HUB, OBSERVED
from appliances.models import (Appliance, AuthEpoch, Command, CommandAttempt, CommandRequest, ControlApproval,
                               ControlOverride, CurrentValue, Intent)
from bdh_sdk import appliances as ap
from hub_settings.models import GuestShares
from hub.tests import test_home_edit_ui as home_ui
from tests.selenium_helpers import SeleniumTestCase, login_via_browser

from .base import appliance, approved_mapping, supervisor_runs_admitted
from .test_app_view_r1 import other_connector
from .test_control import CLIMATE, CTRL_ROLES, CTRL_SPEC, FAKE, approve, control_connector

SHOTS = os.environ.get("BDH_SHOTS", "")
GRID_C = [43.33333] + [float(c) for c in range(44, 61)]


class ControlsRig:
    """The heater with control allowed, its values, and switches for the link, units, stay and limits."""

    databases = {"default", "history"}

    def rig(self):
        supervisor_runs_admitted(self, spec=CTRL_SPEC)
        self.install = control_connector()
        self.heater = appliance(self.install)
        AuthEpoch.objects.get_or_create(appliance=self.heater)
        approved_mapping(self.heater, host="127.0.0.1", spec=CTRL_SPEC, roles=CTRL_ROLES)
        self.admin = get_user_model().objects.create_user("testuser", password="testpassword", is_staff=True,
                                                          first_name="Stefan")
        self.approval = approve(self.heater, self.admin)
        Appliance.objects.filter(pk=self.heater.pk).update(verdict=ap.GOOD, headline="Hot water ready",
                                                           verdict_at=timezone.now())
        self.values(mode="eco", setpoint=55.0, vacation=False)
        self.link_state, self.imperial, self.stay, self.budget, self.cap, self.external = (
            ui.OK, False, None, False, False, [])
        real_quota, real_caps = rate.class_quota, rate.caps
        for target, kw in (
                ("appliances.worker.nudge", {"return_value": None}),
                ("appliances.outbox.site_tz", {"return_value": dt_timezone.utc}),
                ("appliances.control.ui.link", {"side_effect": lambda a, r: (self.link_state, CLIMATE)}),
                ("bdh_sdk.units.system", {"side_effect": lambda: "imperial" if self.imperial else "metric"}),
                ("hub.status.current_stay", {"side_effect": lambda *a, **k: self.stay}),
                ("appliances.control.ui._external", {"side_effect": lambda a, n: self.external}),
                ("appliances.control.ui.rate.class_quota", {"side_effect": lambda *a: (
                    # ``budget``: the control whose admin budget is used up (only that one; UX)
                    (False, timezone.now() + timedelta(minutes=17)) if self.budget == a[1] else real_quota(*a))}),
                ("appliances.control.ui.rate.caps", {"side_effect": lambda *a, **k: (
                    (False, timezone.now() + timedelta(minutes=41)) if self.cap else real_caps(*a, **k))})):
            p = mock.patch(target, **kw)
            p.start()
            self.addCleanup(p.stop)

    def values(self, **kw):
        sensors = {"mode": "mode_setting", "setpoint": "setpoint", "vacation": "vacation_on"}
        for k, v in kw.items():
            CurrentValue.objects.update_or_create(appliance=self.heater, sensor=sensors[k],
                                                  defaults={"value": v, "observed_at": timezone.now(),
                                                            "source": "esphome"})

    def submit(self, control="mode", value="high_demand", **kw):
        kw.setdefault("user", self.admin)
        kw.setdefault("label", "Stefan")
        return pipeline.accept(self.heater, control, value, **kw)

    def settle(self, cmd, state, reason="", observed=None, ago=0, **kw):
        at = timezone.now() - timedelta(minutes=ago)
        Command.objects.filter(pk=cmd.pk).update(state=state, reason=reason, value_observed=observed,
                                                 observed_at=at if observed is not None else None,
                                                 settled_at=None if state in (ACCEPTED, "dispatched") else at, **kw)

    # -- browser -------------------------------------------------------------------------------------
    def js(self, script, *args):
        return self.browser.execute_script(script, *args)

    def wait(self, cond, timeout=10):
        # A section re-render can swap an element between find and read; re-evaluate instead of erroring.
        return WebDriverWait(self.browser, timeout, ignored_exceptions=(StaleElementReferenceException,)).until(cond)

    def open(self, url_name="appliances", ready=".apc-sec"):
        self.browser.get(self.live_server_url + reverse(url_name))
        return self.wait(EC.presence_of_element_located((By.CSS_SELECTOR, ready)))

    def ctl(self, name):
        return self.browser.find_element(By.CSS_SELECTOR, f'.apc-ctl[data-control="{name}"]')

    def click(self, css):
        # A stale element dispatches nothing, so re-finding after a re-render can't double-click.
        for attempt in range(3):
            el = self.wait(EC.element_to_be_clickable((By.CSS_SELECTOR, css)))
            try:
                el.click()
                return el
            except StaleElementReferenceException:
                if attempt == 2:
                    raise

    def phone(self, on):
        if on:
            self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride",
                                         {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True})
        else:
            self.browser.execute_cdp_cmd("Emulation.clearDeviceMetricsOverride", {})


@tag("selenium")
@override_settings(BDH_DEVICE_WRITE_HOSTS=FAKE)
class ControlsFlowTests(ControlsRig, SeleniumTestCase):
    arm_if_hold = home_ui.HomeEditUiTest.arm_if_hold
    wait_armed = home_ui.HomeEditUiTest.wait_armed
    press_down = home_ui.HomeEditUiTest.press_down

    def setUp(self):
        super().setUp()
        self.rig()
        login_via_browser(self.browser, self.live_server_url)
        self.addCleanup(self.phone, False)

    def test_stage_then_set_shows_sending_and_locks_the_control(self):
        self.open()
        self.click('.apc-ctl[data-control="mode"] .apc-seg [data-f="seg-mode-high_demand"]')
        set_btn = self.wait(EC.element_to_be_clickable((By.CSS_SELECTOR, '[data-f="set-mode"]')))
        self.assertEqual(set_btn.text, "Set to High demand")
        self.assertFalse(Command.objects.exists(), "a tap only stages")
        self.click('[data-f="cancel-mode"]')
        self.wait(lambda d: not d.find_elements(By.CSS_SELECTOR, '[data-f="set-mode"]'))
        self.click('.apc-seg [data-f="seg-mode-high_demand"]')
        self.click('[data-f="set-mode"]')
        self.wait(lambda d: "Sending" in self.ctl("mode").text)
        cmd = Command.objects.get()
        self.assertEqual((cmd.control, cmd.value, cmd.state, cmd.label), ("mode", "high_demand", ACCEPTED, "Stefan"))
        segs = self.ctl("mode").find_elements(By.CSS_SELECTOR, ".apc-seg button")
        self.assertTrue(all(not b.is_enabled() for b in segs), "the control is locked while Sending")
        self.assertTrue(self.ctl("setpoint").find_element(By.CSS_SELECTOR, '[data-f="up-setpoint"]').is_enabled())
        # A reload (or a second screen) shows the same thing.
        self.browser.refresh()
        self.wait(lambda d: "Sending" in self.ctl("mode").text)
        self.assertEqual(Command.objects.count(), 1)

    def test_after_set_the_highlighted_segment_is_the_value_just_set(self):
        """The real path (UX, E1-f): tap, Set, dispatch, the board reads it back, the page's own poll redraws.
        The mode then shows "Set" and the highlighted (reported) segment is the value just set."""
        from appliances import bindings, connector
        from appliances.control import observe
        from broker import tokens
        from broker.models import AppInstall

        from .test_control import StubTransport, heater_cmd

        def translate(appliance, install, control, value, snapshot, spec, image):
            row = AppInstall.objects.get(pk=install.pk)
            connector._record((row.admitted_image, tokens.fingerprint(tokens.token_for(row))))
            return [heater_cmd(control, value)]

        p = mock.patch.object(connector, "translate", side_effect=translate)
        p.start()
        self.addCleanup(p.stop)
        self.open()
        self.click('.apc-ctl[data-control="mode"] .apc-seg [data-f="seg-mode-high_demand"]')
        self.click('[data-f="set-mode"]')
        self.wait(lambda d: "Sending" in self.ctl("mode").text)
        cmd = Command.objects.get()
        pipeline.dispatch(cmd.pk, StubTransport())
        # What the worker's decode does for a fresh frame: the current value, then the readback match.
        self.values(mode="high_demand")
        observe.on_readings(bindings.ticket(self.heater), ap.Decoded(values={"mode_setting": "high_demand"}),
                            {"water_heater": (1, 11)}, None, baseline={})
        self.assertEqual(Command.objects.get().state, OBSERVED)
        self.wait(lambda d: "Set" in self.ctl("mode").find_element(By.CSS_SELECTOR, ".apc-res").text, timeout=40)

        def lit():
            return [b.get_attribute("data-f") for b in self.ctl("mode").find_elements(
                By.CSS_SELECTOR, '.apc-seg button.rep, .apc-seg button[aria-checked="true"]')]
        self.wait(lambda d: lit() == ["seg-mode-high_demand"], timeout=10)
        self.browser.refresh()
        self.wait(lambda d: "Set" in self.ctl("mode").text)
        self.assertEqual(lit(), ["seg-mode-high_demand"], "a reload shows the same segment")

    def test_fahrenheit_steps_through_the_whole_board_grid(self):
        self.imperial = True
        self.values(setpoint=GRID_C[0])
        self.open()
        want = [f"{round(c * 9 / 5 + 32)}°F" for c in GRID_C]
        self.assertEqual(want[:4] + want[-1:], ["110°F", "111°F", "113°F", "115°F", "140°F"])

        def shows(text):  # each tap re-renders the section: read only inside a wait
            return lambda d: self.ctl("setpoint").find_element(By.CSS_SELECTOR, ".apc-val").text == text

        def enabled(f):
            return lambda d: self.ctl("setpoint").find_element(By.CSS_SELECTOR, f'[data-f="{f}"]').is_enabled()

        self.wait(shows(want[0]))
        self.wait(lambda d: not enabled("down-setpoint")(d))
        self.wait(lambda d: "Lowest: 110°F" in self.ctl("setpoint").text)
        for expected in want[1:]:
            self.click('[data-f="up-setpoint"]')
            self.wait(shows(expected))
        self.wait(lambda d: not enabled("up-setpoint")(d))
        self.wait(lambda d: "Highest: 140°F" in self.ctl("setpoint").text)
        self.wait(lambda d: "Scald risk above 120°F" in self.ctl("setpoint").text)
        self.wait(lambda d: self.ctl("setpoint").find_element(By.CSS_SELECTOR, ".apc-val")
                  .get_attribute("aria-label") == "140 degrees Fahrenheit")
        self.wait(lambda d: self.ctl("setpoint").find_element(By.CSS_SELECTOR, '[data-f="set-setpoint"]').text
                  == "Set to 140°F")
        # And down again, one board step a tap, ending on the board's own minimum.
        for expected in reversed(want[:-1]):
            self.click('[data-f="down-setpoint"]')
            self.wait(shows(expected))
        self.wait(lambda d: not enabled("down-setpoint")(d))
        self.assertFalse(Command.objects.exists())

    def test_the_minimum_is_sent_as_the_board_value(self):
        self.values(setpoint=45.0)
        self.open()
        for want in ("44°C", "43°C"):  # each tap re-renders the section: wait for it before the next
            self.click('[data-f="down-setpoint"]')
            self.wait(lambda d: self.ctl("setpoint").find_element(By.CSS_SELECTOR, ".apc-val").text == want)
        self.click('[data-f="set-setpoint"]')
        self.wait(lambda d: Command.objects.exists())
        self.assertTrue(math.isclose(Command.objects.get().value, 43.33333, abs_tol=1e-6))

    def test_send_anyway_popover_then_sheet_focus_and_escape(self):
        self.budget = "mode"
        self.open()
        self.assertIn("The next normal change is at", self.ctl("mode").text)
        self.assertEqual(len(self.browser.find_elements(By.CSS_SELECTOR, ".apc-ctl .apc-note.info")), 1,
                         "the budget note shows only under the control that used its budget")
        self.click('.apc-seg [data-f="seg-mode-electric"]')
        self.assertEqual(self.browser.find_element(By.CSS_SELECTOR, '[data-f="force-mode"]').text, "Send anyway")
        self.click('[data-f="force-mode"]')  # opening the popover re-renders the section
        self.wait(lambda d: d.switch_to.active_element.get_attribute("data-f") == "pop-wait-mode")
        self.assertFalse(self.browser.find_element(By.CSS_SELECTOR, '[data-f="force-mode"]').is_enabled())
        pop = self.browser.find_element(By.CSS_SELECTOR, ".apc-pop")
        self.assertIn("The hub allows up to 20 an hour, even this way.", pop.text)
        for width in (1280, 1440):  # never clipped at these widths
            self.browser.set_window_size(width, 1000)
            r = self.js("const r = document.querySelector('.apc-pop').getBoundingClientRect();"
                        "return [r.left, r.right, innerWidth];")
            self.assertTrue(r[0] >= 0 and r[1] <= r[2], (width, r))
        self.browser.set_window_size(1920, 1080)
        self.browser.switch_to.active_element.send_keys(Keys.ESCAPE)
        self.wait(lambda d: not d.find_elements(By.CSS_SELECTOR, ".apc-pop"))
        self.wait(lambda d: d.switch_to.active_element.get_attribute("data-f") == "force-mode")
        self.assertFalse(Command.objects.exists(), "Esc means Wait")

        # Phone: a modal bottom sheet; Esc and a backdrop tap mean Wait; Send anyway sends one forced command.
        self.phone(True)
        self.browser.refresh()
        self.wait(EC.visibility_of_element_located((By.CSS_SELECTOR, ".apc-radio")))
        self.click('.apc-radio [data-f="rad-mode-electric"]')
        self.click('[data-f="force-mode"]')
        self.wait(lambda d: self.js("const s = document.querySelector('dialog.apc-sheet'); return !!(s && s.open)"))
        self.assertEqual(self.browser.switch_to.active_element.text, "Wait")
        self.assertFalse(self.browser.find_elements(By.CSS_SELECTOR, ".apc-pop"))
        self.browser.switch_to.active_element.send_keys(Keys.ESCAPE)
        self.wait(lambda d: not d.find_elements(By.CSS_SELECTOR, "dialog.apc-sheet"))
        self.click('[data-f="force-mode"]')
        self.wait(lambda d: self.js("const s = document.querySelector('dialog.apc-sheet'); return !!(s && s.open)"))
        self.js("document.querySelector('dialog.apc-sheet').dispatchEvent(new MouseEvent('click', {bubbles: true}))")
        self.wait(lambda d: not d.find_elements(By.CSS_SELECTOR, "dialog.apc-sheet"))
        self.assertFalse(Command.objects.exists(), "a backdrop tap means Wait")
        self.click('[data-f="force-mode"]')
        self.wait(lambda d: self.js("const s = document.querySelector('dialog.apc-sheet'); return !!(s && s.open)"))
        self.browser.find_elements(By.CSS_SELECTOR, "dialog.apc-sheet button")[0].click()
        self.wait(lambda d: Command.objects.exists())
        cmd = Command.objects.get()
        self.assertEqual((cmd.value, cmd.forced), ("electric", True))

    def test_hold_to_allow_control_in_connectors(self):
        policy.revoke(self.heater.pk, self.admin)
        self.open("appliances_connectors", ".ap-allow [data-bdh-hold]")
        btn = self.browser.find_element(By.CSS_SELECTOR, ".ap-allow [data-bdh-hold]")
        self.assertIn("Allow control of Water heater", btn.text)
        btn.click()  # a tap is not a hold
        time.sleep(0.3)
        self.assertIsNone(policy.live_approval(self.heater.pk))
        self.press_down(btn)
        try:
            self.wait(lambda d: policy.live_approval(self.heater.pk) is not None, timeout=6)
        finally:
            ActionChains(self.browser).release().perform()
        self.wait(EC.visibility_of_element_located((By.CSS_SELECTOR, ".ap-off")))
        self.assertIn("Control of Water heater is on.", self.browser.page_source)

    def test_the_guest_switch_saves_on_tap_at_both_widths(self):
        """M8a-1 (g): "Guests can see its appliances" saves on a plain tap (no confirm), the page comes back
        with the note and the new state, the whole row is the 48 px target, and nothing overflows the card."""
        from appliances.control import access

        def shared():
            return access.connector_shared(self.install, access.shared_list())

        css = f"#guests-{self.install.app_id}"
        for phone in (False, True):
            with self.subTest(phone=phone):
                self.phone(phone)
                want = not shared()
                self.open("appliances_connectors", css)
                row = self.browser.find_element(By.CSS_SELECTOR, f"{css} label.hst-row")
                self.assertGreaterEqual(row.size["height"], 48)
                fits = self.js("const f = document.querySelector(arguments[0]), c = f.closest('.hst-card');"
                               "return f.getBoundingClientRect().right <= c.getBoundingClientRect().right + 0.5"
                               " && f.scrollWidth <= f.clientWidth + 1", css)
                self.assertTrue(fits, "the switch row overflows its card")
                row.click()
                self.wait(lambda d: shared() is want)
                self.wait(EC.presence_of_element_located((By.CSS_SELECTOR, f"{css} input[role=switch]")))
                box = self.browser.find_element(By.CSS_SELECTOR, f"{css} input[role=switch]")
                self.assertEqual(box.is_selected(), want)
                note = "Guests can see" if want else "Guests no longer see"
                self.assertTrue(any(note in n.text for n in self.browser.find_elements(By.CSS_SELECTOR, ".hst-note")))


    def test_the_control_block_and_guest_rows_line_up_at_every_width(self):
        """UX (g r1): "Control is on: …", "Turn off control", the appliance's name and "Guests can see its
        appliances" start at one left edge at every width, the control text clears the divider above it by
        the rows' own padding, and on a phone a locked row's lock sits at that edge too."""
        edges = ("const L = s => { const e = document.querySelector(s); return e ? e.getBoundingClientRect() : null; };"
                 "const ctl = L('.ap-ctl'), can = L('.ap-ctl .can'), off = L('.ap-off .hst-btn'),"
                 " name = L('.hst-card .hst-row[id^=appliance-] .lbl b'), g = L('.ap-guests .lbl b'),"
                 " lock = L('.ap-guests .lock i');"
                 "return {can: can && can.left, off: off && off.left, name: name && name.left, g: g && g.left,"
                 " lock: lock && lock.left, gap: can && ctl && can.top - ctl.top};")
        for width in (1920, 1440, 1280, 390):
            for locked in (False, True):
                with self.subTest(width=width, locked=locked):
                    type(self.install).objects.filter(pk=self.install.pk).update(
                        publisher="" if locked else "blackdiamondhub")
                    if width == 390:
                        self.phone(True)
                    else:
                        self.phone(False)
                        self.browser.set_window_size(width, 1080)
                    self.open("appliances_connectors", ".ap-ctl")
                    got = self.js(edges)
                    for k in ("can", "off", "g"):
                        self.assertAlmostEqual(got[k], got["name"], delta=0.5, msg=(k, got))
                    self.assertGreaterEqual(got["gap"], 14, got)  # the rows' 16 px, not flush to the divider
                    if locked and width == 390:
                        self.assertAlmostEqual(got["lock"], got["name"], delta=0.5, msg=got)
        self.phone(False)

    def test_the_guest_note_lands_below_the_navbar_on_a_phone(self):
        """UX (g r2): a guests tap comes back to its note (#guests-note), and on a phone the note's first line
        is fully below the fixed navbar: the saved note (G2), the stale refusal (G5) and a replaced install (gone)."""
        css = f"#guests-{self.install.app_id} label.hst-row"
        where = ("const n = document.getElementById('guests-note'), b = document.querySelector('nav.navbar');"
                 "return n && {note: n.getBoundingClientRect().top, bar: b.getBoundingClientRect().bottom,"
                 " hash: location.hash, scrolled: scrollY};")

        def check(label):
            self.wait(EC.presence_of_element_located((By.ID, "guests-note")))
            self.wait(lambda d: self.js("return document.readyState") == "complete")
            got = self.js(where)
            self.assertEqual(got["hash"], "#guests-note", (label, got))
            self.assertGreaterEqual(got["note"], got["bar"], (label, got))
            self.assertLessEqual(got["note"] - got["bar"], 16, (label, got))  # landed on it, not left at the top
            return got

        self.phone(True)
        try:
            for i in range(4):  # a long page, so the anchor has to scroll: more connector cards below
                other_connector(f"other{i}")
            GuestShares.objects.filter(pk=1).update(appliance_connectors=[])
            self.open("appliances_connectors", css)
            self.click(css)
            check("G2")
            GuestShares.objects.filter(pk=1).update(appliance_connectors=[])
            publisher = self.install.publisher
            self.open("appliances_connectors", css)
            type(self.install).objects.filter(pk=self.install.pk).update(publisher="someone-else")
            self.click(css)
            check("G5")
            self.assertIn("changed while this page was open", self.browser.page_source)
            type(self.install).objects.filter(pk=self.install.pk).update(publisher=publisher)
            # A page drawn for an install that has since been replaced (a reinstall: a new pk): "gone".
            self.open("appliances_connectors", css)
            self.js("document.querySelector(arguments[0]).closest('form').querySelector('input[name=pk]').value"
                    " = arguments[1]", css, str(self.install.pk + 999))
            self.click(css)
            check("gone")
            self.assertIn("isn't installed any more. Nothing has changed.", self.browser.page_source)
        finally:
            self.phone(False)


# -- the screenshot sweep (§8.6, §7.10 item 9) -------------------------------------------------------------

WIDTHS = (1920, 1680, 1440, 1280, 390)
# Words each state must show before it is captured, so a mis-set state can't pass as the right one.
EXPECT = {"A3": "Sending", "A3b": "Checking", "A4": "Sent", "A5": "Set", "A6": "Not confirmed", "A7": "Not set",
          "A8": "Not changed: an admin hasn't allowed this control yet", "A9": "lost its link to the water heater",
          "A10b": "Allow it in Settings", "A10c": "no direct link", "A10f-noreading": "Waiting for its first reading",
          "A11-vacation": "On (not set yet)", "C1": "The next normal change is at", "C3": "Limit",
          "C4": "Not changed: the hourly limit was reached", "D1": "Changed at the heater",
          "E1": "Changed at the heater", "R1-reload-sending": "Sending", "F3": "Turn off control",
          "G1": "Off. Guests don't see these appliances.", "G2": "Guests can see",
          "G3": "Off since the connector changed", "G4": "can't be shown to guests",
          "G5": "changed while this page was open"}

# The tap boxes UX asked for (rule: 48 px or more), by what they say; measured on every shot.
TAP_BOXES = {"Changes and readings": ".ap-card details > summary", "Cancel": ".apc-txt", "Show more": ".apc-more",
             "Note link (Allow it in Settings ›)": ".apc-note a", "Details ›": ".ap-top .idl a",
             "Mapping": "a.ap-map, .ap-ctl a[href*='mapping'], a.hst-btn[href*='mapping']",
             "Guests can see its appliances": "form.ap-guests label.hst-row"}
PROBE = """
const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
const wrapped = [];
document.querySelectorAll('.apc-set, .apc-txt, .ap-btn, .apc-seg button, .hst-btn, .apc-more').forEach(b => {
    if (!vis(b)) return;
    const rg = document.createRange(); rg.selectNodeContents(b);
    const tops = new Set(Array.from(rg.getClientRects()).filter(r => r.width > 1).map(r => Math.round(r.top)));
    if (tops.size > 1) wrapped.push(b.textContent.trim());
});
const taps = {};
for (const [k, css] of Object.entries(arguments[0])) {
    const els = Array.from(document.querySelectorAll(css)).filter(vis);
    if (!els.length) continue;
    const rs = els.map(e => e.getBoundingClientRect());
    taps[k] = [Math.min(...rs.map(r => r.width)), Math.min(...rs.map(r => r.height))].map(v => Math.round(v * 10) / 10);
}
return [wrapped, taps];
"""


@tag("selenium")
@skipUnless(SHOTS, "the screenshot sweep runs only with BDH_SHOTS=<dir>")
class ControlsShotsTests(ControlsRig, SeleniumTestCase):
    arm_if_hold = home_ui.HomeEditUiTest.arm_if_hold
    wait_armed = home_ui.HomeEditUiTest.wait_armed
    press_down = home_ui.HomeEditUiTest.press_down

    def setUp(self):
        super().setUp()
        self.rig()
        login_via_browser(self.browser, self.live_server_url)
        self.out = Path(SHOTS)
        self.out.mkdir(parents=True, exist_ok=True)
        self._publisher = self.install.publisher
        self.tapboxes = {}
        self.addCleanup(lambda: (self.out / "tapboxes.json").write_text(json.dumps(self.tapboxes, indent=1)))

    def reset(self):
        for model in (CommandAttempt, CommandRequest, Intent, ControlOverride):
            model.objects.all().delete()
        Command.objects.all().delete()
        ControlApproval.objects.all().delete()
        self.approval = approve(self.heater, self.admin)
        type(self.install).objects.filter(pk=self.install.pk).update(enabled=True, publisher=self._publisher)
        GuestShares.objects.filter(pk=1).update(appliance_connectors=[])
        self.values(mode="eco", setpoint=55.0, vacation=False)
        self.link_state, self.imperial, self.stay, self.budget, self.cap, self.external = (
            ui.OK, False, None, False, False, [])

    def shoot(self, name, page="appliances", ready=".apc-sec", act=None, unit=""):
        for night in (False, True):
            for width in WIDTHS:
                if width == 390:
                    self.phone(True)
                else:
                    self.phone(False)
                    self.browser.set_window_size(width, 1080)
                self.open(page, ready)
                self._night = night
                self.js("document.body.classList.toggle('theme-night', arguments[0]);"
                        "if (arguments[1]) document.querySelectorAll('.ap-card details')"
                        ".forEach(function (d) { d.open = true; });", night, name.startswith("E"))
                release = act(width) if act else None
                want = EXPECT.get(name)
                if want:
                    self.assertIn(want, self.js("return document.body.innerText"), (name, width, night))
                time.sleep(0.25)  # transitions settle; nothing here is read back
                wrapped, taps = self.js(PROBE, TAP_BOXES)
                self.tapboxes.setdefault(f"{name}{('-' + unit) if unit else ''}", {}).setdefault(
                    "phone" if width == 390 else str(width), taps)
                self.assertEqual(wrapped, [], f"button labels on two lines: {name} {width}")
                small = {k: v for k, v in taps.items() if min(v) < 48}
                self.assertEqual(small, {}, f"tap boxes under 48 px: {name} {width}")
                h = self.js("return Math.ceil(Math.max(innerHeight, ...Array.from(document.querySelectorAll("
                            "'body *')).filter(function (e) { return e.getClientRects().length; })"
                            ".map(function (e) { return e.getBoundingClientRect().bottom + scrollY; })) + 24)")
                self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
                    "width": width, "height": h, "deviceScaleFactor": 2 if width == 390 else 1,
                    "mobile": width == 390})
                png = self.browser.execute_cdp_cmd("Page.captureScreenshot", {"format": "png"})["data"]
                if callable(release):
                    release()
                tag_ = f"{name}{('-' + unit) if unit else ''}-{'phone' if width == 390 else width}-" \
                       f"{'night' if night else 'day'}.png"
                (self.out / tag_).write_bytes(base64.b64decode(png))
                self.phone(False)

    def test_sweep(self):
        A = []
        A.append(("A1", None, None))
        A.append(("A2", None, lambda w: self.stage("mode", "high_demand", w)))
        A.append(("A3", lambda: self.submit("mode", "high_demand"), None))

        def checking():
            c = self.submit("mode", "high_demand")
            Command.objects.filter(pk=c.pk).update(send_by=timezone.now() - timedelta(seconds=5))
        A.append(("A3b", checking, None))
        A.append(("A4", lambda: self.settle(self.submit("mode", "high_demand"), "dispatched",
                                            dispatched_at=timezone.now()), None))

        def set_():
            self.settle(self.submit("mode", "high_demand"), OBSERVED, observed="high_demand")
            self.values(mode="high_demand")
        A.append(("A5", set_, None))
        A.append(("A6", lambda: self.settle(self.submit("mode", "high_demand"), "timed_out"), None))
        A.append(("A7", lambda: self.settle(self.submit("mode", "high_demand"), "failed", "not_applied",
                                            observed="eco"), None))
        A.append(("A8", lambda: self.settle(self.submit("mode", "high_demand"), "refused", "control_not_approved"),
                  None))
        A.append(("A9", lambda: self.settle(self.submit("mode", "high_demand"), "refused", "source_unavailable"),
                  None))
        A.append(("A10a", lambda: setattr(self, "_gate", ""), None))

        def not_allowed():
            policy.revoke(self.heater.pk, self.admin)
        A.append(("A10b", not_allowed, None))
        A.append(("A10c", lambda: setattr(self, "link_state", ui.NO_LINK), None))

        def renew():
            ControlApproval.objects.update(mapping_version=0)
        A.append(("A10d-renew", renew, None))
        A.append(("A10e-stopped", lambda: type(self.install).objects.filter(pk=self.install.pk).update(enabled=False),
                  None))
        A.append(("A10f-noreading", lambda: CurrentValue.objects.filter(appliance=self.heater).update(value=None),
                  None))

        def stay():
            now = timezone.localtime(timezone.now())
            self.stay = {"checkout": now + timedelta(days=(6 - now.weekday()) or 7)}
        A.append(("A11", stay, lambda w: self.stage("mode", "off", w)))
        A.append(("A11-vacation", stay, lambda w: self.click('[data-f="sw-vacation"]')))

        B = []
        B.append(("B1", lambda: self.values(setpoint=GRID_C[0]), None))
        B.append(("B2", lambda: self.values(setpoint=50.0), lambda w: self.taps("up-setpoint", 2)))
        B.append(("B3", lambda: self.values(setpoint=60.0), None))
        B.append(("B4", lambda: (setattr(self, "imperial", True), self.values(setpoint=GRID_C[0])), None))
        B.append(("B5", lambda: (setattr(self, "imperial", True), self.values(setpoint=49.0)),
                  lambda w: self.taps("up-setpoint", 1)))
        B.append(("B6", lambda: (setattr(self, "imperial", True), self.values(setpoint=60.0)), None))

        def b7():
            self.imperial = True
            self.settle(self.submit("setpoint", 49.0), OBSERVED, observed=48.89)
            self.values(setpoint=48.89)
        B.append(("B7", b7, None))

        def b7c():
            self.settle(self.submit("setpoint", 49.0), OBSERVED, observed=48.89)
            self.values(setpoint=48.89)
        B.append(("B7-celsius", b7c, None))

        C = []
        C.append(("C1", lambda: setattr(self, "budget", "mode"), lambda w: self.stage("mode", "electric", w)))
        C.append(("C2", lambda: setattr(self, "budget", "mode"),
                  lambda w: (self.stage("mode", "electric", w), self.click('[data-f="force-mode"]'))))
        C.append(("C3", lambda: setattr(self, "cap", True), lambda w: self.stage("mode", "electric", w)))
        C.append(("C4", lambda: self.settle(self.submit("mode", "electric"), "refused", "cap_reached"), None))

        def d1():
            self.settle(self.submit("mode", "high_demand"), OBSERVED, observed="high_demand", ago=30)
            ControlOverride.objects.create(appliance_id=self.heater.pk, control="mode", value_reported="electric",
                                           value_intended="high_demand", since=timezone.now())
            self.values(mode="electric")

        def e1():
            states = [(OBSERVED, "", "high_demand"), ("timed_out", "", None), ("failed", "not_applied", "eco"),
                      ("refused", "cap_reached", None), ("failed", "superseded", None)]
            # What each control read back when a change didn't take (A7, E1-f: "Vacation is still Off").
            back = {"mode": "eco", "setpoint": 55.0, "vacation": False}
            for i in range(24):
                control, value = [("mode", "high_demand"), ("setpoint", 52.0), ("vacation", True)][i % 3]
                c = self.submit(control, value, force=(i == 4))
                state, reason, obs = states[i % len(states)]
                if obs is not None:
                    obs = obs if control == "mode" else (back[control] if reason == "not_applied" else value)
                self.settle(c, state, reason, observed=obs)
                cls = {1: GUEST, 2: HUB}.get(i % 4, "admin")
                Command.objects.filter(pk=c.pk).update(issued_at=timezone.now() - timedelta(minutes=7 * i + 3),
                                                       principal_class=cls)
            self.external = [(timezone.now() - timedelta(minutes=1),
                              {"changes": [{"control": "mode", "from": "high_demand", "to": "electric"}]}),
                             (timezone.now() - timedelta(minutes=60),
                              {"changes": [{"control": "vacation", "from": True, "to": False}]})]

        F = []
        F.append(("F1", lambda: setattr(self, "_gate", ""), None))
        F.append(("F2", not_allowed, lambda w: self.hold_partway()))
        F.append(("F3", None, None))
        F.append(("F4", renew, None))

        plan = [(n, s, a, "appliances", ".apc-sec", "") for n, s, a in A + B + C]
        plan.append(("D1", d1, None, "appliances", ".apc-banner", ""))
        plan.append(("E1", e1, None, "appliances", ".apc-chg", "c"))
        plan.append(("E1", lambda: (e1(), setattr(self, "imperial", True)), None, "appliances", ".apc-chg", "f"))
        plan += [(n, s, a, "appliances_connectors", ".ap-ctl", "") for n, s, a in F]
        plan.append(("R1-reload-sending", None, "reload", "appliances", ".apc-sec", ""))

        # M8a-1 (g): "Guests can see its appliances" on the connector card: off, on (after a tap: with its
        # note), lapsed after a publisher change, locked when the hub can't vouch for the connector.
        def guests_on(w):
            self.click(f"#guests-{self.install.app_id} label.hst-row")
            self.wait(EC.presence_of_element_located((By.CSS_SELECTOR, ".hst-note.ok")))
            self.js("document.body.classList.toggle('theme-night', arguments[0])", self._night)  # a new page

        def lapsed():
            GuestShares.objects.update_or_create(pk=1, defaults={
                "appliance_connectors": [[self.install.pk, "someone-else"]]})

        guests = f"#guests-{self.install.app_id}"
        plan.append(("G1", None, None, "appliances_connectors", guests, ""))
        plan.append(("G2", None, "guests_on", "appliances_connectors", guests, ""))
        plan.append(("G3", lapsed, None, "appliances_connectors", guests, ""))
        plan.append(("G4", lambda: type(self.install).objects.filter(pk=self.install.pk).update(publisher=""),
                     None, "appliances_connectors", guests, ""))

        # G5 (r1 H2): the page was open, the connector's publisher changed, then the tap: refused, drawn again.
        def stale(w):
            GuestShares.objects.filter(pk=1).update(appliance_connectors=[])
            type(self.install).objects.filter(pk=self.install.pk).update(publisher=self._publisher)  # each width
            self.open("appliances_connectors", guests)
            type(self.install).objects.filter(pk=self.install.pk).update(publisher="someone-else")
            self.click(f"#guests-{self.install.app_id} label.hst-row")
            self.wait(EC.presence_of_element_located((By.CSS_SELECTOR, ".hst-note.info[role=status]")))
            self.js("document.body.classList.toggle('theme-night', arguments[0])", self._night)
        plan.append(("G5", None, stale, "appliances_connectors", guests, ""))

        only = os.environ.get("BDH_SHOTS_ONLY", "")
        for name, setup, act, page, ready, unit in plan:
            if only and not any(name.startswith(o) for o in only.split(",")):
                continue
            with self.subTest(name):
                self.reset()
                self._gate = FAKE
                with override_settings(BDH_DEVICE_WRITE_HOSTS=FAKE):  # accept() checks the gate
                    if setup:
                        setup()
                if act == "reload":
                    act = self.reload_sending
                elif act == "guests_on":
                    act = lambda w: (GuestShares.objects.filter(pk=1).update(appliance_connectors=[]),  # noqa: E731
                                     self.open("appliances_connectors", guests), guests_on(w))
                with override_settings(BDH_DEVICE_WRITE_HOSTS=self._gate):
                    self.shoot(name, page, ready, act, unit)

    # -- acts -------------------------------------------------------------------------------------------
    def stage(self, control, value, width):
        where = "rad" if width == 390 else "seg"
        self.click(f'[data-f="{where}-{control}-{value}"]')

    def taps(self, f, n):
        for _ in range(n):
            self.click(f'[data-f="{f}"]')

    def hold_partway(self):
        btn = self.browser.find_element(By.CSS_SELECTOR, ".ap-allow [data-bdh-hold]")
        self.press_down(btn)
        time.sleep(0.6)
        return lambda: ActionChains(self.browser).release().perform()

    def reload_sending(self, width):
        CommandRequest.objects.all().delete()
        Intent.objects.all().delete()
        Command.objects.all().delete()
        self.stage("mode", "high_demand", width)
        self.click('[data-f="set-mode"]')
        self.wait(lambda d: "Sending" in self.ctl("mode").text)
        self.browser.refresh()
        self.wait(lambda d: "Sending" in self.ctl("mode").text)
        self.js("document.body.classList.toggle('theme-night', arguments[0])", self._night)
