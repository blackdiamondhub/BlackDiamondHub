"""M5 H2 review screenshots (UX): the approval card's carry line and approved note, the Connectors "found"
line, the paused notice and the S14 sheet, at the review widths.

Not a check: runs only with ``BDH_SHOTS=<dir>`` set (``manage.py test appliances.tests.test_h2_shots
--tag=selenium``) and writes PNGs there. Each state asserts the copy it shows, so a shot is never of a
page that went wrong.
"""
import os
import unittest
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import tag
from django.urls import reverse
from django.utils import timezone
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from appliances import bindings, connector_ops, registry
from appliances.control import policy, quiesce
from appliances.models import Appliance
from broker import catalog, tokens
from broker.models import AppInstall
from broker.tests.base import make_install, manifest
from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint

from .test_m5_registry import DIGEST_A, DIGEST_B, FEEDER

OUT = os.environ.get("BDH_SHOTS", "")
SIZES = [(1920, 1080), (1680, 1050), (1440, 900), (1280, 800), (390, 844)]


@tag("selenium")
@unittest.skipUnless(OUT, "screenshots only: set BDH_SHOTS=<dir>")
class H2Shots(SeleniumTestCase):
    databases = {"default", "history"}

    def setUp(self):
        super().setUp()
        for target, kw in (("appliances.worker.nudge", {}), ("hub_settings.apps_views._catalog", {"return_value": None}),
                           ("hub_settings.apps_views._live_all", {"return_value": {}}),
                           ("hub_settings.apps_views.ha_config.instances", {"return_value": []}),
                           ("hub.events.sync_instances", {"return_value": None})):
            p = mock.patch(target, **kw)
            p.start()
            self.addCleanup(p.stop)
        self.admin = get_user_model().objects.create_user("testuser", password="testpassword", is_staff=True,
                                                          is_superuser=True)
        os.makedirs(OUT, exist_ok=True)
        login_via_browser(self.browser, self.live_server_url)
        self.addCleanup(self.browser.set_window_size, 1920, 1080)

    def shoot(self, name, path, text, scroll_to=None, before=None):
        b = self.browser
        for w, h in SIZES:
            b.set_window_size(w, h)
            if path is not None:
                b.get(self.live_server_url + path)
                wait_for_paint(b)
            if before:
                before()
            WebDriverWait(b, 10).until(lambda d: text in d.find_element(By.TAG_NAME, "body").text,
                                       f"{name}: {text!r} not shown")
            if scroll_to:
                el = b.find_element(By.CSS_SELECTOR, scroll_to)
                b.execute_script("arguments[0].scrollIntoView({block: 'center'})", el)
            over = b.execute_script("return document.documentElement.scrollWidth > window.innerWidth")
            self.assertFalse(over, f"{name} overflows at {w}")
            b.save_screenshot(os.path.join(OUT, f"{name}-{w}.png"))

    # -- the approval card: carry line, then the approved note -------------------------------------

    def test_approval_card_carry_line_and_approved_note(self):
        from hub_settings.test_types_approval import ctl, feeder_ext, m

        old = feeder_ext(minor=0)
        m_a = m(old)
        from .base import supervisor_runs_admitted

        supervisor_runs_admitted(self, answer_mapping=False)
        registry.record("petkit", DIGEST_A, m_a)
        install = make_install("petkit", manifest=m_a, runtime=AppInstall.CONTAINER,
                               manifest_fetched_at=timezone.now(), manifest_image=DIGEST_A,
                               publisher="blackdiamondhub", admitted_image=DIGEST_A, version="0.3.0b1")
        registry.approve("petkit", DIGEST_A, m_a, self.admin)
        for key, name in (("kitchen", "Kitchen feeder"), ("hall", "Hall feeder")):
            bindings.create_appliance(key, install, FEEDER, name, local_id=key)
            a = Appliance.objects.get(key=key)
            Appliance.objects.filter(pk=a.pk).update(approved_at=timezone.now())
            policy.approve(a.pk, self.admin)
        entry = catalog.Admitted({"version": "0.3.0", "image": DIGEST_B})
        entry.publisher = "blackdiamondhub"
        p = mock.patch.object(catalog, "by_image", return_value=entry)
        p.start()
        self.addCleanup(p.stop)
        wider = m(feeder_ext(petkit_extra=ctl(type="bool", kind="action", label="Extra")))
        AppInstall.objects.filter(pk=install.pk).update(manifest_image=DIGEST_B, manifest=wider)
        self.assertEqual(bindings.admit_running(AppInstall.objects.get(pk=install.pk)), bindings.HELD)
        path = reverse("hub_settings_app_manage", args=["petkit"])
        line = "Kitchen feeder and Hall feeder already have Allow control and keep it under the new rules."
        self.shoot("approval-carry", path, line, scroll_to="#ap-types-carry")
        self.browser.set_window_size(1920, 1080)
        self.browser.get(self.live_server_url + path)
        self.browser.find_element(By.CSS_SELECTOR, "#ap-types-approve").submit()
        note = "Kitchen feeder and Hall feeder keep Allow control."
        WebDriverWait(self.browser, 10).until(lambda d: note in d.find_element(By.TAG_NAME, "body").text)
        # The note is a one-time message: every width is the same page, resized.
        for w, h in SIZES:
            self.browser.set_window_size(w, h)
            el = self.browser.find_element(By.XPATH, f"//*[contains(., '{note}')][not(*[contains(., '{note}')])]")
            self.browser.execute_script("arguments[0].scrollIntoView({block: 'center'})", el)
            self.browser.save_screenshot(os.path.join(OUT, f"approval-approved-{w}.png"))

    # -- the Connectors "found" line ------------------------------------------------------------------

    def connectors_fixture(self):
        def mf(app_id, name, types):
            return manifest(id=app_id, name=name, capabilities=["connector", "ui"], kind="connector",
                            appliance_types=types, tiles=[], hooks=[], settings=[], settings_pages=[],
                            permissions=["appliances.report", "appliances.register"], extensions=[])

        perms = {"appliances.report", "appliances.register"}
        petkit = make_install("petkit", manifest=mf("petkit", "PetKit", [FEEDER]))
        gem = make_install("gemstone", manifest=mf("gemstone", "Gemstone Lights", ["lights/1"]))
        for inst in (petkit, gem):
            registry.record(inst.app_id, "", inst.manifest)
            inst.auth = (inst.generation, tokens.fingerprint(
                tokens.app_token(tokens.settings.SECRET_KEY, inst.app_id, inst.generation)))
        for inst, lid, typ, name in ((petkit, "kitchen", FEEDER, "Kitchen feeder"),
                                     (gem, "c1", "lights/1", "Eaves lights"),
                                     (gem, "c2", "lights/1", "Deck lights")):
            connector_ops.register(inst, perms, {"local_id": lid, "type": typ, "name": name})

    def test_connectors_found_line(self):
        self.connectors_fixture()
        self.shoot("connectors-found", reverse("appliances_connectors"),
                   "PetKit found a pet feeder: Kitchen feeder.")

    # -- paused -------------------------------------------------------------------------------------

    def test_paused_notice(self):
        self.connectors_fixture()
        quiesce.pause("test")
        self.addCleanup(quiesce.resume)
        self.shoot("paused-connectors", reverse("appliances_connectors"), "Appliance control is paused")
        self.shoot("paused-appliances", reverse("appliances"), "Appliance control is paused")

    # -- the S14 sheet --------------------------------------------------------------------------------

    def sheet_box(self):
        return self.browser.execute_script("""
            var s = document.getElementById('bdh-confirm'), r = function (q) {
                var e = s.querySelector(q); return e ? e.getBoundingClientRect() : null; };
            return {hold: r('.bdh-cf-hold').height, card: r('.bdh-cf-card').width, cancel: r('.bdh-cf-cancel').height,
                    eyebrow: s.querySelector('.bdh-cf-eyebrow').hidden ? '' : s.querySelector('.bdh-cf-eyebrow').textContent,
                    line: s.querySelector('.bdh-cf-line').hidden, text: s.innerText};""")

    def test_s14_sheet(self):
        """UX rule 11: eyebrow PetKit (· From voice), heading the feeder, the amount on the hold button (96 px
        on the wall, 76 px on a phone), a ~560 px panel on the wall, Cancel a 48 px text button; day and night."""
        from . import h2_rig

        _install, _feeder, path = h2_rig.s14_stage(self, self.admin)
        b = self.browser
        for night in (False, True):
            for (w, h), via in (((1920, 1080), ""), ((390, 844), ""), ((1920, 1080), "voice")):
                b.set_window_size(w, h)
                b.get(self.live_server_url + path)
                wait_for_paint(b)
                b.execute_script("document.body.classList.toggle('theme-night', arguments[0])", night)
                h2_rig.open_sheet(self, value=2 if via else 1, via=via)
                box = self.sheet_box()
                self.assertEqual(box["eyebrow"], "PetKit · From voice" if via else "PetKit")
                self.assertIn("Kitchen feeder", box["text"])
                self.assertIn("Feed 2 portions" if via else "Feed 1 portion", box["text"])
                self.assertNotIn("Feed:", box["text"])
                self.assertTrue(box["line"], "no second line without a known equivalent")
                self.assertGreaterEqual(box["hold"], 96 if w > 600 else 76, box)
                self.assertGreaterEqual(box["cancel"], 48, box)
                if w > 600:
                    self.assertLessEqual(box["card"], 560, box)
                    self.assertGreaterEqual(box["card"], 480, box)
                over = b.execute_script("return document.documentElement.scrollWidth > window.innerWidth")
                self.assertFalse(over, (w, night))
                tag_ = f"{'-voice' if via else ''}-{'night' if night else 'day'}"
                b.save_screenshot(os.path.join(OUT, f"s14-sheet{tag_}-{w}.png"))

    # -- paused: the cards and the app page ---------------------------------------------------------

    def test_paused_admin_cards(self):
        """The admin's Appliances page while paused: the notice, the card's controls dimmed with their labels
        kept, the amber line "Control is paused for maintenance."."""
        from appliances.control import ui

        from . import h2_rig

        h2_rig.s14_stage(self, self.admin)
        quiesce.pause("test")
        self.addCleanup(quiesce.resume)
        self.shoot("paused-cards-admin", reverse("appliances"), ui.PAUSED_ADMIN, scroll_to=".apc-ro-paused")
        self.assertIn("Appliance control is paused", self.browser.find_element(By.TAG_NAME, "body").text)
        # A plain amber line with the pause icon ABOVE the dimmed controls: no box, no warning triangle.
        got = self.browser.execute_script("""
            var s = document.querySelector('.apc-ro-paused'), line = s.querySelector('.apc-paused-line'),
                ctl = s.querySelector('.apc-ctl'), cs = getComputedStyle(line);
            return {icon: !!line.querySelector('i.fa-circle-pause'), text: line.textContent.trim(),
                    above: !!(line.compareDocumentPosition(ctl) & Node.DOCUMENT_POSITION_FOLLOWING),
                    bg: cs.backgroundColor, color: cs.color, boxes: s.querySelectorAll('.apc-note').length,
                    triangle: !!s.querySelector('use[href="#apc-i-amber"]')};""")
        self.assertEqual((got["icon"], got["text"], got["above"]), (True, ui.PAUSED_ADMIN, True), got)
        self.assertIn(got["bg"], ("rgba(0, 0, 0, 0)", "transparent"), got)
        self.assertEqual(got["color"], "rgb(251, 146, 60)", got)  # --amber-t
        self.assertEqual((got["boxes"], got["triangle"]), (0, False), got)

    # -- §13.6 Confirmed: the card, the approval row, the Connectors note -----------------------------

    def test_confirmed_card_next_to_observed(self):
        """(a) A confirmed schedule edit ("Done", "Confirmed by PetKit · <time>", outlined check) next to an
        observed feed (the solid check), on the real PetKit contract."""
        import uuid
        from datetime import timedelta

        from appliances.control import common, epoch, results

        from . import h2_rig
        from .test_h2_structured import PETKIT, SCHEDULE, SCHEDULE_EDITS

        _install, feeder, _path = h2_rig.s14_stage(self, self.admin, extension=PETKIT)
        now = timezone.now()
        gen, ep = epoch.current(feeder.pk)
        base = dict(appliance_id=feeder.pk, binding_id=gen, principal_class=common.ADMIN, via="screen", origin="ui",
                    binding_gen=gen, auth_epoch=ep, transport=common.EXECUTE, authority=h2_rig.authority(feeder),
                    user_id=self.admin.pk, label="Stefan", send_by=now)
        from appliances.models import Command

        Command.objects.create(command_id=uuid.uuid4(), correlation_id=uuid.uuid4(), contract="pet_feeder/1",
                               control="feed", value=1, value_observed=1, kind="action", state=common.OBSERVED,
                               issued_at=now - timedelta(minutes=3), observed_at=now - timedelta(minutes=2),
                               settled_at=now - timedelta(minutes=2), settle_class="B", **base)
        conf = Command.objects.create(command_id=uuid.uuid4(), correlation_id=uuid.uuid4(), contract=PETKIT.id,
                                      control=SCHEDULE, value=SCHEDULE_EDITS["remove"], kind="action",
                                      state=common.CONFIRMED, issued_at=now - timedelta(minutes=1),
                                      settled_at=now - timedelta(seconds=30), settle_class="C", **base)
        when = results.clock(conf.settled_at)
        self.shoot("confirmed-card", reverse("appliances"), "Confirmed by PetKit", scroll_to=".apc-res.m-outline")
        got = self.browser.execute_script("""
            return Array.from(document.querySelectorAll('.apc-res')).map(function (r) {
                return {text: r.innerText, outline: r.classList.contains('m-outline'),
                        bg: getComputedStyle(r).backgroundColor}; });""")
        conf_row = [r for r in got if r["outline"]]
        solid = [r for r in got if not r["outline"]]
        self.assertEqual(len(conf_row), 1, got)
        self.assertTrue(conf_row[0]["text"].startswith("Done"), got)
        self.assertIn("Confirmed by PetKit", conf_row[0]["text"])  # the phone (last size) drops the time
        self.assertIn(conf_row[0]["bg"], ("rgba(0, 0, 0, 0)", "transparent"), got)
        self.assertEqual([r["bg"] for r in solid], ["rgb(21, 128, 61)"], got)  # the observed feed: solid
        self.browser.set_window_size(1920, 1080)
        self.assertIn(f"Confirmed by PetKit · {when}", self.browser.find_element(By.CSS_SELECTOR, ".m-outline").text)
        # "Change it from PetKit." links with "›" (a link, not a Settings path) in the hub link blue, day and
        # night alike (never the amber night accent).
        for night in (False, True):
            link = self.browser.execute_script("""
                document.body.classList.toggle('theme-night', arguments[0]);
                var a = document.querySelector('.apc-note a[href="/apps/petkit/"]');
                return [a.textContent, getComputedStyle(a).color];""", night)
            self.assertEqual(link, ["Open PetKit\u00a0›", "rgb(91, 164, 230)"], (night, link))

    def test_approval_card_settle_row(self):
        """(b) A held build that also stops the hub checking a control: "Result confirmed by the app (was
        checked by the hub)" on its row."""
        from bdh_sdk.appliance_contracts import ControlDef, Extension, SensorDef

        from hub_settings.test_types_approval import m

        from .base import supervisor_runs_admitted
        from .test_m5_registry import EXT_ID, FEEDER

        sensors = {"petkit_desiccant_days": SensorDef("num"), "petkit_light": SensorDef("bool")}
        checked = ControlDef(type="bool", kind="state", label="Light", confirm="screen",
                             observe={"sensor": "petkit_light", "equals": "value", "within": 30})
        app_only = ControlDef(type="bool", kind="state", label="Light", confirm="screen", observe=None)
        old = Extension(EXT_ID, "PetKit feeder", extends=FEEDER, owner="petkit", minor=0, sensors=sensors,
                        controls={"petkit_light": checked})
        new = Extension(EXT_ID, "PetKit feeder", extends=FEEDER, owner="petkit", minor=1, sensors=sensors,
                        controls={"petkit_light": app_only,
                                  "petkit_extra": ControlDef(type="bool", kind="action", label="Extra", observe=None)})
        m_a = m(old)
        supervisor_runs_admitted(self, answer_mapping=False)
        registry.record("petkit", DIGEST_A, m_a)
        install = make_install("petkit", manifest=m_a, runtime=AppInstall.CONTAINER,
                               manifest_fetched_at=timezone.now(), manifest_image=DIGEST_A,
                               publisher="blackdiamondhub", admitted_image=DIGEST_A, version="0.3.0b1")
        registry.approve("petkit", DIGEST_A, m_a, self.admin)
        bindings.create_appliance("kitchen", install, FEEDER, "Kitchen feeder", local_id="kitchen")
        entry = catalog.Admitted({"version": "0.3.0", "image": DIGEST_B})
        entry.publisher = "blackdiamondhub"
        p = mock.patch.object(catalog, "by_image", return_value=entry)
        p.start()
        self.addCleanup(p.stop)
        AppInstall.objects.filter(pk=install.pk).update(manifest_image=DIGEST_B, manifest=m(new))
        self.assertEqual(bindings.admit_running(AppInstall.objects.get(pk=install.pk)), bindings.HELD)
        line = "Result confirmed by the app (was checked by the hub)"
        self.shoot("approval-settle-row", reverse("hub_settings_app_manage", args=["petkit"]), line,
                   scroll_to="#ap-types-approve")

    def test_connectors_settle_note(self):
        """(c) An auto-admitted Gemstone build that moved Power and Brightness to the app's word: the muted
        note under Gemstone Lights, its ✕ a 48 px target."""
        from appliances.control import settle_notes
        from appliances.models import SettleNote

        self.connectors_fixture()
        gem = AppInstall.objects.get(app_id="gemstone")
        SettleNote.objects.create(install_id=gem.pk, image="", version="0.67.0b1", created=timezone.now(),
                                  changes=[{"control": "power", "label": "Power", "kind": settle_notes.TO_APP},
                                           {"control": "brightness_pct", "label": "Brightness",
                                            "kind": settle_notes.TO_APP}])
        text = ("Updated to v0.67.0b1. Power and Brightness: results are now confirmed by the app instead of "
                "checked by the hub.")
        self.shoot("connectors-settle-note", reverse("appliances_connectors"), text, scroll_to=".ap-settle-note")
        x = self.browser.execute_script("""
            var b = document.querySelector('.ap-settle-note .ap-x').getBoundingClientRect();
            return [b.width, b.height];""")
        self.assertGreaterEqual(min(x), 48, x)
        for w, h in ((390, 844), (1920, 1080)):
            self.browser.set_window_size(w, h)
            g = self.browser.execute_script("""
                var n = document.querySelector('.ap-settle-note'), t = n.querySelector('.txt'),
                    i = n.querySelector(':scope > i').getBoundingClientRect(),
                    h3 = n.closest('section').querySelector('h3').getBoundingClientRect(),
                    nx = n.nextElementSibling.getBoundingClientRect(), r = document.createRange();
                r.selectNodeContents(t);
                var lines = Array.from(r.getClientRects()), tb = t.getBoundingClientRect(),
                    nb = n.getBoundingClientRect(), row = document.querySelector('.hst-row').getBoundingClientRect();
                return {top: lines[0].top - h3.bottom, bottom: nb.bottom - tb.bottom,
                        icon: Math.abs((i.top + i.bottom) / 2 - (lines[0].top + lines[0].bottom) / 2),
                        lefts: lines.map(function (l) { return Math.round(l.left); }), iconRight: i.right,
                        next: nx.top - nb.bottom, nlines: lines.length};""")
            # 16 px to the section divider and below the text, like a row; nothing extra before the next row.
            self.assertGreaterEqual(g["top"], 15, (w, g))
            self.assertLessEqual(g["top"], 20, (w, g))
            self.assertLessEqual(g["bottom"], 18, (w, g))
            self.assertLessEqual(abs(g["next"]), 1, (w, g))
            # The icon on the first line; every line indented past it.
            self.assertLessEqual(g["icon"], 2, (w, g))
            self.assertEqual(len(set(g["lefts"])), 1, (w, g))
            self.assertGreater(g["lefts"][0], g["iconRight"], (w, g))
            if w == 390:
                self.assertGreater(g["nlines"], 1, g)  # the wrapped case is the one being checked

    def paused_app_page(self, name, user):
        """The PetKit stand-in page while paused: pressing Feed opens no sheet and the page shows the refusal
        inline (red circle-xmark, "Not sent", the guest-safe line), never a toast, never the hub's words."""
        from appliances.control import results

        from . import h2_rig

        _install, _feeder, path = h2_rig.s14_stage(self, self.admin)
        quiesce.pause("test")
        self.addCleanup(quiesce.resume)
        if user is None:
            self.browser.delete_all_cookies()
            p = mock.patch("hub.guest_access.allowed", return_value=True)  # PetKit shared with guests
            p.start()
            self.addCleanup(p.stop)
        b = self.browser
        for w, h in ((1920, 1080), (390, 844)):
            b.set_window_size(w, h)
            b.get(self.live_server_url + path)
            wait_for_paint(b)
            h2_rig.ask(self, rid=f"paused-{w}")
            WebDriverWait(b, 10).until(lambda d: any(r.get("request_id") == f"paused-{w}"
                                                     for r in h2_rig.frame_replies(self) or []))
            self.assertTrue(b.execute_script("var s = document.getElementById('bdh-confirm'); return !s || s.hidden"),
                            "the sheet opened while paused")
            reply = [r for r in h2_rig.frame_replies(self) if r.get("request_id") == f"paused-{w}"][0]
            self.assertEqual((reply["ok"], reply["error"], reply["message"]), (False, "paused", results.PAUSED_GUEST))
            b.switch_to.frame(b.find_element(By.ID, "bdh-app-frame"))
            try:
                text = b.find_element(By.ID, "res").text
            finally:
                b.switch_to.default_content()
            self.assertEqual(text.splitlines(), ["Not sent", "Control is paused for now. Try again later."])
            whole = b.find_element(By.TAG_NAME, "body").text
            for word in ("maintenance", "hub tools", "Appliance control is paused"):
                self.assertNotIn(word, whole)
            self.assertFalse(b.execute_script("return !!document.querySelector('.toast.show, .bdh-toast')"))
            b.save_screenshot(os.path.join(OUT, f"{name}-{w}.png"))

    def test_paused_app_page_admin(self):
        self.paused_app_page("paused-feed-refused-admin", self.admin)

    def test_paused_app_page_guest(self):
        self.paused_app_page("paused-feed-refused-guest", None)
