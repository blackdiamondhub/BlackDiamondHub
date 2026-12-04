from django.contrib.auth.models import User
from django.test import tag
from django.urls import reverse
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint

UNREVEALED = """
return [...document.querySelectorAll('input[type=password], input[data-reveal]')]
    .filter(i => !i.closest('[data-no-reveal]'))
    .filter(i => {
        const b = i.parentNode.querySelector(':scope > .hub-reveal-btn');
        if (!b) return true;
        const r = b.getBoundingClientRect();
        return r.width < 48 || r.height < 48;
    }).map(i => i.id || i.name);
"""


@tag("selenium")
class PasswordRevealTest(SeleniumTestCase):
    """base.html's eye button on every password field (hub/reveal.js)."""

    def assert_all_revealable(self, url):
        self.browser.get(url)
        wait_for_paint(self.browser)
        self.assertEqual(self.browser.execute_script(UNREVEALED), [], url)
        return self.browser.execute_script("return document.querySelectorAll('.hub-reveal-btn').length")

    def test_every_password_field_gets_a_48px_eye_button(self):
        self.assertEqual(self.assert_all_revealable(f"{self.live_server_url}/accounts/login/"), 1)
        User.objects.create_superuser("admin", "a@example.com", "pw-12345")
        login_via_browser(self.browser, self.live_server_url, "admin", "pw-12345")
        seen = 0
        for name in ("hub_settings_phone", "hub_settings_speech", "hub_settings_mcp"):
            with self.subTest(name):
                seen += self.assert_all_revealable(self.live_server_url + reverse(name))
        self.assertGreater(seen, 0)

    def test_button_toggles_and_follows_type_changes(self):
        b = self.browser
        b.get(f"{self.live_server_url}/accounts/login/")
        wait_for_paint(b)
        field = b.find_element(By.ID, "id_password")
        button = field.find_element(By.XPATH, "following-sibling::button[@class='hub-reveal-btn']")
        button.click()
        self.assertEqual(field.get_attribute("type"), "text")
        self.assertEqual(button.get_attribute("aria-pressed"), "true")
        button.click()
        self.assertEqual(field.get_attribute("type"), "password")
        # The on-screen keyboard flips the type itself; the icon must follow.
        b.execute_script("arguments[0].setAttribute('type', 'text')", field)
        WebDriverWait(b, 5).until(lambda d: button.get_attribute("aria-pressed") == "true")

    def test_fields_added_later_and_opt_out(self):
        b = self.browser
        b.get(f"{self.live_server_url}/accounts/login/")
        wait_for_paint(b)
        b.execute_script(
            "const f = document.createElement('div');"
            "f.innerHTML = '<input type=password id=late><div data-no-reveal><input type=password id=raw></div>';"
            "document.body.appendChild(f)")
        WebDriverWait(b, 5).until(lambda d: d.execute_script(
            "return !!document.querySelector('#late + .hub-reveal-btn')"))
        self.assertFalse(b.execute_script("return !!document.querySelector('#raw + .hub-reveal-btn')"))
