"""No live blur on the BDH Display kiosk (#473).

Every ``backdrop-filter`` halves the kiosk's frame rate (glass tiles idled at
~25 fps), so pages for the kiosk carry ``<html class="bdh-kiosk">`` from the
server (the kiosk's user agent says ``BDHDisplay/<version>``) and base.html
turns every backdrop-filter off under it, including the ``::backdrop`` of open
dialogs. These tests walk the hub's frosted surfaces in a real browser, in
every home theme, and fail if any element or pseudo-element still has one.
Error and other standalone pages don't extend base.html, so they get no
marker; they are scanned as the kiosk sees them instead. Phones and browsers
keep the blur.
"""
import logging
from unittest import mock

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, SuspiciousOperation
from django.test import TestCase, override_settings, tag
from django.urls import path, reverse
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from BlackDiamondHub.urls import urlpatterns as hub_urlpatterns
from display.views import kiosk_tint
from hub import feedback as hub_feedback
from hub_settings import store
from hub_settings.models import AppSetting
from tests.selenium_helpers import SeleniumTestCase, click_until, login_via_browser, wait_for_paint

KIOSK_UA = ("Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/134.0.0.0 Safari/537.36 BDHDisplay/1.17")
THEMES = ("solid", "crystal", "clear", "frosted", "dark")

# Every element, ::before/::after, and the ::backdrop of anything in the top
# layer (an open modal dialog, a fullscreen element, an open popover) with a
# backdrop-filter, as "tag#id.class::pseudo filter".
BLURRED = """
    const topLayer = el => { try { return el.matches(':modal, :fullscreen, :popover-open'); }
                             catch (e) { return el.matches('dialog[open]'); } };
    const out = [];
    for (const el of document.querySelectorAll('*')) {
        const pseudos = [null, '::before', '::after'];
        if (topLayer(el)) pseudos.push('::backdrop');
        for (const pseudo of pseudos) {
            const s = getComputedStyle(el, pseudo);
            for (const v of [s.backdropFilter, s.webkitBackdropFilter]) {
                if (v && v !== 'none') {
                    out.push(el.tagName.toLowerCase() + (el.id ? '#' + el.id : '')
                             + (typeof el.className === 'string' && el.className
                                ? '.' + el.className.trim().split(/\\s+/).join('.') : '')
                             + (pseudo || '') + ' ' + v);
                    break;
                }
            }
        }
    }
    return out;
"""

# A modal dialog whose ::backdrop blurs, as a page could add one.
BLURRED_DIALOG = """
    const s = document.createElement('style');
    s.textContent = '#blurry-dialog::backdrop { backdrop-filter: blur(4px); }';
    document.head.appendChild(s);
    const d = document.createElement('dialog');
    d.id = 'blurry-dialog'; d.textContent = 'Blurred backdrop';
    document.body.appendChild(d);
    d.showModal();
    return d.open;
"""


def raise_error(request, code):
    raise {400: SuspiciousOperation, 403: PermissionDenied}.get(code, RuntimeError)("kiosk blur test")


# The hub's URLs plus views that fail with each error status.
urlpatterns = [path("kiosk-blur-error/<int:code>/", raise_error)] + hub_urlpatterns


def set_theme(tiles, dim=None):
    AppSetting.objects.update_or_create(app_id="display", key="home_bg", defaults={"value": "art"})
    AppSetting.objects.update_or_create(app_id="display", key="home_tiles", defaults={"value": tiles})
    if dim is not None:
        AppSetting.objects.update_or_create(app_id="display", key="home_dim", defaults={"value": dim})


def srgb_luminance(rgb):
    lin = [(c / 255) / 12.92 if c / 255 <= 0.04045 else ((c / 255 + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


class KioskTintTest(TestCase):
    """The kiosk tint keeps tile text readable over the brightest possible picture."""

    TEXT = (0xc3, 0xd0, 0xe0)  # --mut, the lightest-weight text on glass tiles

    def contrast_over_white(self, dim, alpha, tint=(12, 18, 30)):
        # A pure white picture under the home dim, then the tint layer, blended in sRGB as browsers do.
        under = 255 * (1 - dim / 100)
        bg = [under * (1 - alpha) + c * alpha for c in tint]
        return (srgb_luminance(self.TEXT) + 0.05) / (srgb_luminance(bg) + 0.05)

    def test_every_dim_reaches_4_5_to_1_over_white(self):
        for dim in range(0, 81):
            k = kiosk_tint(dim)
            light, dark, dark_tiles, nav = (float(k[x]) for x in ("light", "dark", "dark_tiles", "nav"))
            a = max(0.48, 1 - 0.286 / (1 - dim / 100))
            self.assertGreaterEqual(light, a - 1e-9, dim)          # rounded up, never down
            self.assertLess(light - a, 0.01 + 1e-9, dim)
            self.assertAlmostEqual(dark, min(light + 0.06, 0.80), places=6, msg=dim)
            self.assertAlmostEqual(dark_tiles, max(0.72, light), places=6, msg=dim)
            self.assertAlmostEqual(nav, max(0.72, light), places=6, msg=dim)
            self.assertGreaterEqual(self.contrast_over_white(dim, light), 4.5, dim)
            self.assertGreaterEqual(self.contrast_over_white(dim, dark_tiles, (16, 24, 38)), 4.5, dim)
            self.assertGreaterEqual(self.contrast_over_white(dim, nav, (13, 20, 32)), 4.5, dim)

    def test_known_points_and_bad_input(self):
        self.assertEqual(kiosk_tint(0), {"light": "0.72", "dark": "0.78", "dark_tiles": "0.72", "nav": "0.72"})
        self.assertEqual(kiosk_tint(45), {"light": "0.48", "dark": "0.54", "dark_tiles": "0.72", "nav": "0.72"})
        self.assertEqual(kiosk_tint(80)["light"], "0.48")
        self.assertEqual(kiosk_tint("x"), kiosk_tint(45))
        self.assertEqual(kiosk_tint(None), kiosk_tint(45))
        self.assertEqual(kiosk_tint(200), kiosk_tint(80))

    def test_home_renders_the_tint_for_its_dim(self):
        # On the server, so the kiosk's first paint already has it.
        set_theme("clear", dim=20)
        with mock.patch.object(store, "TTL", 0):
            page = self.client.get("/", HTTP_USER_AGENT=KIOSK_UA)
        self.assertContains(page, "rgba(12, 18, 30, 0.71), rgba(12, 18, 30, 0.65)")
        self.assertContains(page, "rgba(13, 20, 32, 0.72) !important")


class KioskMarkerTest(TestCase):
    """The marker is in the HTML itself, so the first painted frame is already flat."""

    def setUp(self):
        self.staff = User.objects.create_user("stefan", password="pw", is_staff=True, is_superuser=True)

    def pages(self):
        yield "/"
        yield reverse("login")
        self.client.force_login(self.staff)
        yield reverse("display_settings")

    def test_kiosk_pages_are_marked(self):
        for path in self.pages():
            page = self.client.get(path, HTTP_USER_AGENT=KIOSK_UA)
            self.assertContains(page, '<html lang="en" class="bdh-kiosk">', msg_prefix=path)

    def test_other_browsers_are_not(self):
        for path in self.pages():
            page = self.client.get(path, HTTP_USER_AGENT=KIOSK_UA.replace(" BDHDisplay/1.17", ""))
            self.assertContains(page, '<html lang="en">', msg_prefix=path)

    def test_settings_explains_the_tint(self):
        self.client.force_login(self.staff)
        page = self.client.get(reverse("display_settings"))
        self.assertContains(page, "On the wall display, tiles are tinted instead of blurred")


@tag("selenium")
class KioskNoBlurTest(SeleniumTestCase):
    """The kiosk (by its user agent): no element on any page has a backdrop-filter."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.browser.execute_cdp_cmd("Emulation.setUserAgentOverride", {"userAgent": KIOSK_UA})

    def setUp(self):
        super().setUp()
        User.objects.create_user("stefan", password="testpassword", is_staff=True, is_superuser=True)

    def blurred(self):
        return self.browser.execute_script(BLURRED)

    def open(self, path):
        self.browser.get(self.live_server_url + path)
        wait_for_paint(self.browser)
        self.assertTrue(self.browser.execute_script(
            "return document.documentElement.classList.contains('bdh-kiosk')"), path)

    def test_home_in_every_theme(self):
        for tiles in THEMES:
            set_theme(tiles)
            self.open("/")
            self.assertTrue(self.browser.find_elements(By.CSS_SELECTOR, f"body.tiles-{tiles}"), tiles)
            self.assertEqual(self.blurred(), [], tiles)

    def test_home_tiles_are_tinted_and_keep_their_shadows(self):
        for dim in (0, 45):
            k = kiosk_tint(dim)
            glass = f"rgba(12, 18, 30, {float(k['dark'])})"
            expect = {"crystal": glass, "clear": glass, "frosted": glass,
                      "dark": f"rgba(16, 24, 38, {float(k['dark_tiles'])})"}
            for tiles, tint in expect.items():
                set_theme(tiles, dim)
                self.open("/")
                for sel in (".hub-cell:not(.hub-lodge)", ".hub-quick-btn", ".hub-nav"):
                    found = self.browser.execute_script(
                        "const e = document.querySelector(arguments[0]); if (!e) return null;"
                        "const s = getComputedStyle(e); return [s.backgroundImage + ' ' + s.backgroundColor, s.boxShadow];",
                        sel)
                    if found is None:
                        continue
                    bg, shadow = found
                    self.assertIn(tint, bg, (dim, tiles, sel))
                    self.assertIn("rgba(0, 0, 0, 0.25) 0px 8px 24px", shadow, (dim, tiles, sel))
                navbar = self.browser.execute_script(
                    "return getComputedStyle(document.querySelector('.navbar.bg-dark')).backgroundColor")
                want = "0.85" if tiles == "dark" else str(float(k["nav"]))
                self.assertEqual(navbar, f"rgba(13, 20, 32, {want})", (dim, tiles))

    def test_signed_in_menu_and_settings(self):
        login_via_browser(self.browser, self.live_server_url, "stefan")
        set_theme("frosted")
        self.open("/")
        self.browser.find_element(By.ID, "user-menu-button").click()
        WebDriverWait(self.browser, 5).until(EC.visibility_of_element_located((By.CSS_SELECTOR, ".hub-menu")))
        self.assertEqual(self.blurred(), [])

        self.open(reverse("display_settings"))
        self.assertEqual(self.blurred(), [])
        # The Tiles preview follows the picker: check it in every theme.
        for tiles in THEMES:
            self.browser.execute_script(
                "const r = document.querySelector('input[name=\"home_tiles\"][value=\"' + arguments[0] + '\"]');"
                "r.checked = true; r.dispatchEvent(new Event('change', {bubbles: true}));", tiles)
            self.assertIn(f"tiles-{tiles}", self.browser.find_element(By.ID, "dsp-mini").get_attribute("class"))
            self.assertEqual(self.blurred(), [], tiles)
        # ... and the dim slider, with the server's formula.
        for dim in (0, 20, 35, 45, 80):
            self.browser.execute_script(
                "const r = document.querySelector('input[name=\"home_tiles\"][value=\"clear\"]');"
                "r.checked = true; r.dispatchEvent(new Event('change', {bubbles: true}));"
                "const d = document.getElementById('dsp-dim'); d.value = arguments[0];"
                "d.dispatchEvent(new Event('input', {bubbles: true}));", dim)
            k = kiosk_tint(dim)
            glass = self.browser.execute_script(
                "return getComputedStyle(document.querySelector('#dsp-mini .grid i')).backgroundImage"
                " + ' ' + getComputedStyle(document.querySelector('#dsp-mini .bar')).backgroundColor")
            self.assertIn(f"rgba(12, 18, 30, {float(k['dark'])}), rgba(12, 18, 30, {float(k['light'])})", glass, dim)
            self.assertIn(f"rgba(13, 20, 32, {float(k['nav'])})", glass, dim)

    def test_feedback_modal(self):
        # The feedback app is "installed", so base.html renders the real modal.
        patcher = mock.patch.object(hub_feedback, "container_enabled", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        login_via_browser(self.browser, self.live_server_url, "stefan")
        self.open("/")
        self.browser.execute_script(
            "window.__fbShown = false; document.getElementById('feedback-modal')"
            ".addEventListener('shown.bs.modal', () => { window.__fbShown = true; });")
        click_until(self.browser, (By.ID, "feedback-button"),
                    lambda d: d.execute_script("return window.__fbShown"))
        self.assertTrue(self.browser.find_element(By.ID, "feedback-modal").is_displayed())
        self.assertEqual(self.blurred(), [])

    def test_dialog_backdrop(self):
        self.open("/")
        self.assertTrue(self.browser.execute_script(BLURRED_DIALOG))
        self.assertEqual(self.blurred(), [])

    def test_login_with_the_on_screen_keyboard(self):
        self.open(reverse("login"))
        self.browser.execute_script("localStorage.setItem('hub-kb', 'on')")
        self.addCleanup(self.browser.execute_script, "localStorage.removeItem('hub-kb')")
        self.open(reverse("login"))
        self.browser.find_element(By.CSS_SELECTOR, "input[name='username']").click()
        WebDriverWait(self.browser, 5).until(EC.visibility_of_element_located((By.CSS_SELECTOR, ".hub-kb")))
        self.assertEqual(self.blurred(), [])


@tag("selenium")
class BrowserKeepsBlurTest(SeleniumTestCase):
    """Phones and browsers keep the glass; kiosks too old to send the user
    agent marker are caught by their JS bridge before the first paint."""

    def test_glass_tiles_blur_in_a_browser(self):
        set_theme("clear")
        self.browser.get(self.live_server_url + "/")
        wait_for_paint(self.browser)
        self.assertFalse(self.browser.execute_script(
            "return document.documentElement.classList.contains('bdh-kiosk')"))
        blurred = self.browser.execute_script(BLURRED)
        self.assertTrue(any("hub-nav" in b for b in blurred), blurred)
        self.assertTrue(any("navbar" in b for b in blurred), blurred)

    def test_kiosk_bridge_without_the_user_agent(self):
        set_theme("clear")
        script = self.browser.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
            "source": "window.BDHDisplay = {};"
                      "document.addEventListener('DOMContentLoaded', () => { window.__kioskAtDcl ="
                      " document.documentElement.classList.contains('bdh-kiosk'); });"})
        self.addCleanup(self.browser.execute_cdp_cmd, "Page.removeScriptToEvaluateOnNewDocument",
                        {"identifier": script["identifier"]})
        self.browser.get(self.live_server_url + "/")
        wait_for_paint(self.browser)
        self.assertTrue(self.browser.execute_script("return window.__kioskAtDcl"))
        self.assertEqual(self.browser.execute_script(BLURRED), [])

    def test_scan_catches_a_blurred_dialog_backdrop(self):
        """Negative control: the scan sees a ::backdrop blur when nothing turns it off."""
        self.browser.get(self.live_server_url + "/")
        wait_for_paint(self.browser)
        self.assertTrue(self.browser.execute_script(BLURRED_DIALOG))
        self.assertIn("dialog#blurry-dialog::backdrop blur(4px)", self.browser.execute_script(BLURRED))


@tag("selenium")
@override_settings(DEBUG=False, ROOT_URLCONF=__name__)
class KioskStandalonePagesTest(SeleniumTestCase):
    """Pages outside base.html, as the kiosk (by its user agent) sees them: no live blur."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.browser.execute_cdp_cmd("Emulation.setUserAgentOverride", {"userAgent": KIOSK_UA})

    def setUp(self):
        super().setUp()
        # The error views log each failure; the test provokes them on purpose.
        for name in ("django.request", "django.security"):
            logger = logging.getLogger(name)
            self.addCleanup(logger.setLevel, logger.level)
            logger.setLevel(logging.CRITICAL)

    def scan(self, path, text):
        self.browser.get(self.live_server_url + path)
        wait_for_paint(self.browser)
        self.assertIn(text, self.browser.find_element(By.TAG_NAME, "body").text, path)
        self.assertEqual(self.browser.execute_script(BLURRED), [], path)

    def test_error_pages(self):
        self.scan("/kiosk-blur-error/400/", "Bad Request (400)")
        self.scan("/kiosk-blur-error/403/", "403 Forbidden")
        self.scan("/no-such-page/", "Not Found")
        self.scan("/kiosk-blur-error/500/", "Server Error (500)")

    def test_csrf_failure(self):
        self.browser.get(self.live_server_url + reverse("login"))
        wait_for_paint(self.browser)
        self.browser.execute_script(
            "const f = document.createElement('form'); f.method = 'post'; f.action = location.pathname;"
            "document.body.appendChild(f); f.submit();")
        WebDriverWait(self.browser, 10).until(
            lambda d: "CSRF verification failed" in d.find_element(By.TAG_NAME, "body").text)
        self.assertEqual(self.browser.execute_script(BLURRED), [])

    def test_admin_login(self):
        self.scan(reverse("admin:login"), "Username")

    def test_photo_upload_error(self):
        self.scan(reverse("display_upload", args=["no-such-link"]), "This upload link isn't valid")
