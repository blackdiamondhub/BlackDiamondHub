"""Settings -> Apps and Manage in a browser for a new build of an app's running
version (#505, UI rule 22): the offers are visible, are touch targets and fit,
on the 1920x1080 wall screen and a 390x844 phone.

Set BDH_SHOTS to a directory to save a screenshot of each state (for review).
"""
import os
import threading
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings, tag
from django.urls import reverse
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from broker import jobs, services
from broker.models import AppInstall
from broker.tests.test_rebuilds import IMG_A, IMG_B, IMG_C, RebuildMixin
from broker.tests.test_supervisor import SUPERVISOR, CatalogTestCase, version
from tests.selenium_helpers import SeleniumTestCase, login_via_browser

SIZES = ((1920, 1080), (390, 844))
TOUCH_PX = 48

BOX = """
const e = document.querySelector(arguments[0]);
if (!e) return null;
const r = e.getBoundingClientRect(), cs = getComputedStyle(e);
return {w: Math.round(r.width), h: Math.round(r.height), left: r.left, right: r.right,
        visible: cs.display !== 'none' && cs.visibility !== 'hidden' && r.width > 0,
        text: e.innerText.trim(), label: e.getAttribute('aria-label'), vw: innerWidth,
        overflow: document.documentElement.scrollWidth > innerWidth};
"""


@tag("selenium")
@override_settings(**SUPERVISOR)
class AppsRebuildBrowserTests(RebuildMixin, CatalogTestCase, SeleniumTestCase):
    def setUp(self):
        super().setUp()
        jobs.inline = True
        self.addCleanup(setattr, jobs, "inline", False)
        jobs.clear()
        self.addCleanup(jobs.clear)
        get_user_model().objects.create_user("testuser", password="testpassword", is_staff=True)
        patcher = patch("hub_settings.apps_views.ha_config.instances",
                        return_value=[{"id": "ha", "name": "Home Assistant", "site": "", "default": True}])
        patcher.start()
        self.addCleanup(patcher.stop)
        login_via_browser(self.browser, self.live_server_url)
        self.addCleanup(self.browser.execute_cdp_cmd, "Emulation.clearDeviceMetricsOverride", {})

    def offered(self, *versions, **kw):
        self.publish(*(versions or (version("1.0.0", image=IMG_B),)))
        record = self.make(**kw)
        self.sup.offer()
        return record

    def resize(self, size):
        # The viewport itself at this size (a window size includes the browser's frame).
        self.browser.set_window_size(*size)
        self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
            "width": size[0], "height": size[1], "deviceScaleFactor": 1, "mobile": size[0] < 600})

    def open(self, name, *args, wait=".hst-card", size=(1920, 1080)):
        self.resize(size)
        self.browser.get(self.live_server_url + reverse(name, args=args))
        WebDriverWait(self.browser, 15).until(EC.visibility_of_element_located((By.CSS_SELECTOR, wait)))

    def shot(self, name, size, at=None):
        folder = os.environ.get("BDH_SHOTS")
        if folder:
            if at:
                self.browser.execute_script(
                    "document.querySelector(arguments[0]).scrollIntoView({block: 'center'})", at)
            os.makedirs(folder, exist_ok=True)
            self.browser.save_screenshot(os.path.join(folder, f"{name}-{size[0]}x{size[1]}.png"))

    def box(self, selector):
        got = self.browser.execute_script(BOX, selector)
        self.assertIsNotNone(got, selector)
        return got

    def assert_target(self, selector, text=None, label=None):
        got = self.box(selector)
        self.assertTrue(got["visible"], got)
        self.assertGreaterEqual(min(got["w"], got["h"]), TOUCH_PX, got)
        self.assertLessEqual(got["right"], got["vw"], got)
        self.assertFalse(got["overflow"], got)
        if text is not None:
            self.assertEqual(got["text"], text, got)
        if label is not None:
            self.assertEqual(got["label"], label, got)

    def test_apps_row_offers_update_as_a_touch_target(self):
        self.offered()
        for size in SIZES:
            with self.subTest(size=size):
                self.open("hub_settings_apps", wait=".ap-build", size=size)
                self.assert_target(".ap-build", "Update", "Update Hello to the latest build")
                self.shot("apps-build-offer", size, at=".ap-build")

    def test_manage_header_offers_the_build_when_there_is_no_newer_version(self):
        self.offered()
        for size in SIZES:
            with self.subTest(size=size):
                self.open("hub_settings_app_manage", "hello", wait="#ap-build", size=size)
                self.assert_target("#ap-build", "Update", "Update Hello to the latest build")
                self.assertIsNone(self.browser.execute_script(BOX, "#ap-build-row"))
                self.shot("manage-build-only", size)

    def test_manage_with_a_version_update_has_the_build_row(self):
        self.offered(version("1.1.0", image=IMG_C), version("1.0.0", image=IMG_B))
        for size in SIZES:
            with self.subTest(size=size):
                self.open("hub_settings_app_manage", "hello", wait="#ap-build-row", size=size)
                header = self.browser.find_element(By.CSS_SELECTOR, ".ap-mhead .act button.hst-btn:not(.ap-restart)")
                self.assertEqual(header.text.strip(), "Update to v1.1.0")
                row = self.browser.find_element(By.ID, "ap-build-row")
                self.assertIn("Latest build of v1.0.0", row.text)
                self.assertIn("Stays on v1.0.0", row.text)
                self.assert_target("#ap-build-row button", "Update", "Update v1.0.0 to its latest build")
                self.shot("manage-version-and-build-row", size, at="#ap-build-row")

    def test_updating_shows_progress(self):
        self.offered()
        release = threading.Event()
        jobs.inline = False
        self.addCleanup(release.set)
        jobs.start("hello", "Updating", release.wait, 20, info={"version": "1.0.0", "kind": services.NEW_BUILD})
        for size in SIZES:
            with self.subTest(size=size):
                self.open("hub_settings_app_manage", "hello", wait="#updating", size=size)
                self.assertEqual(self.box("#ap-build")["text"], "Updating…")  # Manage keeps its disabled button
                self.assertIn("UPDATING…", self.browser.find_element(By.ID, "updating").text.upper())
                self.shot("manage-updating", size)
                # UX 4: the Apps row shows the status only (no button), and Update all hides.
                self.open("hub_settings_apps", wait=".ap-st", size=size)
                self.assertIsNone(self.browser.execute_script(BOX, ".ap-item form"))
                self.assertIsNone(self.browser.execute_script(BOX, ".ap-head form, form[action$='update-all/']"))
                self.assertEqual(self.box(".ap-st .t")["text"], "Updating…")
                self.assertFalse(self.box(".ap-st")["overflow"])
                self.shot("apps-updating", size, at=".ap-st")

    def test_update_then_done_note(self):
        self.offered()
        self.open("hub_settings_app_manage", "hello", wait="#ap-build")
        self.browser.find_element(By.ID, "ap-build").click()
        WebDriverWait(self.browser, 15).until(EC.text_to_be_present_in_element(
            (By.ID, "updated"), "Updated to the latest build of v1.0.0."))
        self.assertEqual(self.sup.state["hello"]["image"], IMG_B)
        for size in SIZES:
            with self.subTest(size=size):
                self.resize(size)
                self.shot("manage-build-done", size)

    def test_a_failed_update_offers_retry(self):
        self.offered()
        self.sup.outcome = "download"
        self.open("hub_settings_app_manage", "hello", wait="#ap-build")
        self.browser.find_element(By.ID, "ap-build").click()
        WebDriverWait(self.browser, 15).until(EC.text_to_be_present_in_element(
            (By.CSS_SELECTOR, ".hst-note.bad"), "Update failed: the download didn't finish."))
        for size in SIZES:  # the note shows once: the same page at both sizes
            with self.subTest(size=size):
                self.resize(size)
                self.assert_target("#ap-build", "Retry", "Retry the update for Hello")
                self.shot("manage-build-failed", size)
        for size in SIZES:
            with self.subTest(size=size):
                self.open("hub_settings_apps", wait=".ap-build", size=size)
                self.assert_target(".ap-build", "Retry", "Retry the update for Hello")
                self.assertEqual(self.box(".ap-upfail")["text"], "Update failed")
                self.shot("apps-build-failed", size, at=".ap-build")

    def test_pinned_after_a_rollback_shows_the_live_version(self):
        # UX 2: the header compares with the live v1.0.0; the build row is in Details;
        # the Apps list has no button for it.
        self.publish(version("1.1.0", image=IMG_C), version("1.0.0", image=IMG_B))
        self.make("1.1.0", live="1.0.0")
        self.sup.state["hello"]["pinned"] = True
        self.sup.offer()
        for size in SIZES:
            with self.subTest(size=size):
                self.open("hub_settings_app_manage", "hello", wait="#ap-build-row", size=size)
                head = self.browser.find_element(By.CSS_SELECTOR, ".ap-mhead").text
                self.assertIn("v1.0.0", head)
                self.assertIn("Update to v1.1.0", head)
                self.assertIsNone(self.browser.execute_script(BOX, "#ap-build"))
                self.assertIn("Latest build of v1.0.0", self.box("#ap-build-row")["text"])
                self.assert_target("#ap-build-row button", "Update")
                self.assertEqual(AppInstall.objects.get().version, "1.1.0")
                self.shot("manage-pinned", size)
                self.open("hub_settings_apps", wait=".ap-st", size=size)
                self.assertIsNone(self.browser.execute_script(BOX, ".ap-item form"))
                self.shot("apps-pinned", size, at=".ap-item")

    def two_apps(self):
        """Hello with a new build of v1.0.0; Other with a newer version."""
        from broker import catalog
        from broker.tests.base import make_install, manifest
        from broker.tests.test_supervisor import catalog_data

        self.publish(version("1.0.0", image=IMG_B))
        self.served["apps"]["other"] = catalog_data(
            version("2.1.0", permissions=["alerts"]), version("2.0.0", permissions=["alerts"]),
            app_id="other")["apps"]["other"]
        self.served["apps"]["other"]["name"] = "Other"
        catalog.refresh(force=True)
        self.make()
        self.sup.offer()
        other = make_install("other", upstream="http://127.0.0.1:9202", runtime=AppInstall.CONTAINER, version="2.0.0", approved_network="none",
                             manifest=manifest(id="other", name="Other", version="2.0.0"), requested=["alerts"],
                             grants=["alerts"])
        self.sup.seed("other", version="2.0.0", slot=other.slot)

    def test_apps_list_with_a_version_update_next_to_a_build(self):
        self.two_apps()
        for size in SIZES:
            with self.subTest(size=size):
                self.open("hub_settings_apps", wait=".ap-build", size=size)
                self.assert_target(".ap-build", "Update", "Update Hello to the latest build")
                self.assert_target(".ap-upd:not(.ap-build)", "Update to v2.1.0")  # UX 5: 48 px too
                self.assertIn("Update all (2)", self.browser.find_element(By.TAG_NAME, "main").text)
                self.shot("apps-version-and-build", size, at=".ap-build")

    def test_a_crash_looping_row_still_offers_update(self):
        self.offered()
        self.sup.state["hello"].update(running=False, failures=4)
        for size in SIZES:
            with self.subTest(size=size):
                self.open("hub_settings_apps", wait=".ap-build", size=size)
                WebDriverWait(self.browser, 15).until(EC.text_to_be_present_in_element(
                    (By.CSS_SELECTOR, ".ap-st .t"), "Crashed · retrying"))
                self.assert_target(".ap-build", "Update")
                self.shot("apps-crash-looping", size, at=".ap-build")

    def ended(self, outcome, text, **info):
        from . import apps_views

        jobs.start("hello", "Updating", apps_views._build_outcome, "hello", outcome, text,
                   info={"version": "1.0.0", "kind": services.NEW_BUILD, **info})

    def test_manage_notes(self):
        from . import apps_views

        self.offered()
        notes = (
            ("too-old", "refused", apps_views.BUILD_TOO_OLD.format(app="Hello"), "", {}),
            ("unreachable", "refused", apps_views.BUILD_UNREACHABLE.format(app="Hello"), "", {}),
            ("unconfirmed", "unknown", apps_views.BUILD_UNCONFIRMED.format(app="Hello"), "warn", {"image": IMG_B}),
        )
        for name, outcome, text, cls, info in notes:
            for size in SIZES:
                with self.subTest(note=name, size=size):
                    jobs.clear()
                    self.ended(outcome, text, **info)
                    self.open("hub_settings_app_manage", "hello", wait="#ap-note", size=size)
                    got = self.box("#ap-note")
                    self.assertEqual(got["text"], text)
                    self.assertFalse(got["overflow"], got)
                    classes = self.browser.find_element(By.ID, "ap-note").get_attribute("class").split()
                    self.assertEqual("warn" in classes, cls == "warn")
                    self.assertIsNotNone(self.browser.execute_script(BOX, "#ap-build"))  # the offer stays
                    self.shot(f"manage-note-{name}", size)

    def tap_build(self, size, note):
        self.open("hub_settings_app_manage", "hello", wait="#ap-build", size=size)
        self.browser.find_element(By.ID, "ap-build").click()
        WebDriverWait(self.browser, 15).until(EC.text_to_be_present_in_element((By.ID, "ap-note"), note))

    def test_a_build_that_asks_for_more_access_loses_its_offer(self):
        # ux round 2, item 1 (rule 22): an offer the admin can't approve disappears.
        from . import apps_views

        note = apps_views.BUILD_ASKS_MORE.format(app="Hello")
        for size in SIZES:
            with self.subTest(size=size):
                AppInstall.objects.all().delete()
                jobs.clear()
                from django.core.cache import cache

                cache.clear()
                self.offered()
                self.sup.refuse = (409, "needs_approval")
                self.tap_build(size, note)
                self.assertEqual(self.box("#ap-note")["text"], note)
                self.assertIsNone(self.browser.execute_script(BOX, "#ap-build"))
                self.assertFalse(self.box("#ap-note")["overflow"])
                self.shot("manage-note-asks-more", size)

    def test_a_newer_build_since_the_page_was_drawn_then_the_reload(self):
        # Ruling item 3 with ux's words; the reloaded page offers the newer build.
        from broker.tests.test_supervisor import catalog_data

        note = "Not updated: a newer build of Hello just came out. Hello is unchanged. Reload this page to update to it."
        for size in SIZES:
            with self.subTest(size=size):
                AppInstall.objects.all().delete()
                jobs.clear()
                self.offered()

                def published():
                    self.served = catalog_data(version("1.0.0", image=IMG_C))
                    self.sup.offer(image=IMG_C)

                self.sup.during_put = published
                self.tap_build(size, note)
                self.assertEqual(self.sup.state["hello"]["image"], IMG_A)
                self.shot("manage-note-newer-build", size)
                self.sup.during_put = None
                self.browser.refresh()
                WebDriverWait(self.browser, 15).until(EC.visibility_of_element_located((By.ID, "ap-build")))
                self.assert_target("#ap-build", "Update", "Update Hello to the latest build")
                self.shot("manage-newer-build-reloaded", size)
                self.browser.find_element(By.ID, "ap-build").click()
                WebDriverWait(self.browser, 15).until(EC.text_to_be_present_in_element(
                    (By.ID, "updated"), "Updated to the latest build of v1.0.0."))
                self.assertEqual(self.sup.state["hello"]["image"], IMG_C)

    def test_a_refused_switch_says_its_state(self):
        # ux round 2, item 2: the note says the stored state, and the switch shows it.
        from broker import leases

        self.offered()
        for size in SIZES:
            with self.subTest(size=size):
                self.open("hub_settings_app_manage", "hello", wait="#ap-build", size=size)
                box = self.browser.find_element(By.CSS_SELECTOR, "input[name=auto_update]")
                self.assertTrue(box.is_selected())
                lease = leases.acquire("hello", "update")
                try:
                    self.browser.execute_script("arguments[0].click()", box)
                    WebDriverWait(self.browser, 15).until(EC.text_to_be_present_in_element(
                        (By.TAG_NAME, "body"), "Not changed: Hello is updating. Update automatically is still on."))
                finally:
                    lease.release()
                self.assertTrue(self.browser.find_element(By.CSS_SELECTOR, "input[name=auto_update]").is_selected())
                self.assertTrue(AppInstall.objects.get().auto_update)
                self.shot("manage-switch-refused", size)
