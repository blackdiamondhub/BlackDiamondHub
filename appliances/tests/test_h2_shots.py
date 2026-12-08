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
