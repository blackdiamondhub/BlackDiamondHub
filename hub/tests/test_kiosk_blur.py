"""No live blur on the BDH Display kiosk (#473).

Every ``backdrop-filter`` halves the kiosk's frame rate (glass tiles idled at
~25 fps), so pages for the kiosk carry ``<html class="bdh-kiosk">`` from the
server (the kiosk's user agent says ``BDHDisplay/<version>``) and base.html
turns every backdrop-filter off under it. These tests walk the hub's frosted
surfaces in a real browser, in every home theme, and fail if any element or
pseudo-element still has one. Phones and browsers keep the blur.
"""
from django.contrib.auth.models import User
from django.test import TestCase, tag
from django.urls import reverse
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from hub_settings.models import AppSetting
from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint

KIOSK_UA = ("Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/134.0.0.0 Safari/537.36 BDHDisplay/1.17")
THEMES = ("solid", "crystal", "clear", "frosted", "dark")

# Every element and ::before/::after with a backdrop-filter, as "tag.class::pseudo filter".
BLURRED = """
    const out = [];
    for (const el of document.querySelectorAll('*')) {
        for (const pseudo of [null, '::before', '::after']) {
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

# Surfaces that only exist in some states: the feedback modal needs the
# feedback app, so its markup is added as base.html renders it.
FEEDBACK_MODAL = """
    const m = document.createElement('div');
    m.className = 'modal feedback-modal show'; m.style.display = 'block';
    m.innerHTML = '<div class="modal-dialog"><div class="modal-content"><p>Feedback</p></div></div>';
    document.body.appendChild(m);
"""


def set_theme(tiles):
    AppSetting.objects.update_or_create(app_id="display", key="home_bg", defaults={"value": "art"})
    AppSetting.objects.update_or_create(app_id="display", key="home_tiles", defaults={"value": tiles})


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
        expect = {"crystal": "rgba(12, 18, 30, 0.42)", "clear": "rgba(12, 18, 30, 0.42)",
                  "frosted": "rgba(12, 18, 30, 0.42)", "dark": "rgba(16, 24, 38, 0.72)"}
        for tiles, tint in expect.items():
            set_theme(tiles)
            self.open("/")
            bg, shadow = self.browser.execute_script(
                "const s = getComputedStyle(document.querySelector('.hub-cell:not(.hub-lodge), .hub-card, .hub-quick-btn, .hub-nav'));"
                "return [s.backgroundImage + ' ' + s.backgroundColor, s.boxShadow];")
            self.assertIn(tint, bg, tiles)
            self.assertIn("rgba(0, 0, 0, 0.25) 0px 8px 24px", shadow, tiles)

    def test_signed_in_menu_feedback_and_settings(self):
        login_via_browser(self.browser, self.live_server_url, "stefan")
        set_theme("frosted")
        self.open("/")
        self.browser.find_element(By.ID, "user-menu-button").click()
        WebDriverWait(self.browser, 5).until(EC.visibility_of_element_located((By.CSS_SELECTOR, ".hub-menu")))
        self.browser.execute_script(FEEDBACK_MODAL)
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
