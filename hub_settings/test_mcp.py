"""T11: Settings → MCP access."""
import re
import secrets

from django.contrib.auth import get_user_model
from django.test import TestCase, tag
from django.urls import reverse
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from hub_mcp import config, tokens
from hub_mcp.models import McpAuditEntry, McpClient
from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint


class SettingsPageTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.root = users.create_superuser("root", password="pw-root")
        self.staff = users.create_user("staff", password="pw", is_staff=True)
        self.url = reverse("hub_settings_mcp")
        self.client.force_login(self.root)

    def create(self, **post):
        data = {"action": "create", "name": "Stefan laptop", "preset": "read", "days": "180",
                "nonce": secrets.token_urlsafe(16)}
        data.update(post)
        return self.client.post(self.url, data)

    def test_token_is_shown_once_and_only_its_hash_is_stored(self):
        resp = self.create()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Cache-Control"], "no-store")
        token = re.search(r"bdhmcp_[0-9a-f]{8}_[\w-]{43}", resp.content.decode()).group(0)
        client = McpClient.objects.get()
        self.assertEqual(tokens.verify(token)[0], client)
        self.assertEqual(client.secret_hash, tokens.hash_secret(tokens.TOKEN_RE.match(token).group(2)))
        self.assertEqual(client.scopes, [tokens.SUPPORT_READ, tokens.LOGS_READ])
        page = resp.content.decode()
        self.assertIn('<div class="hst-modal on" id="mcp-token-modal" role="dialog"', page)
        self.assertIn("This token won't be shown again. Store it somewhere safe (e.g. a password manager).", page)
        self.assertIn('data-act="copy"', page)
        self.assertIn('data-act="done"', page)
        self.assertIn("execCommand('copy')", page)
        self.assertNotIn("copilot mcp add", page)
        self.assertNotIn("mcp add", page)
        again = self.client.get(self.url)
        self.assertEqual(again.status_code, 200)
        self.assertNotIn('id="mcp-token-modal"', again.content.decode())
        self.assertNotIn("no-store", again.get("Cache-Control", ""))
        self.assertNotIn(token, again.content.decode())
        self.assertNotIn(tokens.TOKEN_RE.match(token).group(2), again.content.decode())
        self.assertIn(client.public_id, again.content.decode())

    def test_a_resubmitted_create_mints_one_token(self):
        page = self.client.get(self.url).content.decode()
        nonce = re.search(r'name="nonce" value="([\w-]+)"', page).group(1)
        self.assertNotEqual(nonce, re.search(r'name="nonce" value="([\w-]+)"',
                                             self.client.get(self.url).content.decode()).group(1))
        first = self.create(nonce=nonce)
        self.assertIn('id="mcp-token-modal"', first.content.decode())
        again = self.create(nonce=nonce)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again["Cache-Control"], "no-store")
        self.assertIn("That token was already created; it can't be shown again", again.content.decode())
        self.assertNotIn('id="mcp-token-modal"', again.content.decode())
        self.assertIsNone(re.search(r"bdhmcp_[0-9a-f]{8}_", again.content.decode()))
        self.assertEqual(McpClient.objects.count(), 1)
        self.create()
        self.assertEqual(McpClient.objects.count(), 2)

    def test_create_needs_a_nonce_and_a_failed_create_keeps_it_usable(self):
        for bad in ("", "short", "x" * 40, "<script>alert(1)</script>"):
            self.assertEqual(self.create(nonce=bad).status_code, 400, bad)
        nonce = secrets.token_urlsafe(16)
        self.assertEqual(self.create(nonce=nonce, name="").status_code, 400)
        self.assertFalse(McpClient.objects.exists())
        self.assertEqual(self.create(nonce=nonce).status_code, 200)
        self.assertEqual(McpClient.objects.get().create_nonce, nonce)

    def test_expiry_default_and_choices(self):
        page = self.client.get(self.url).content.decode()
        self.assertEqual(re.findall(r'<option value="(\d+)"', page), ["30", "90", "180", "365"])
        self.assertIn('<option value="180" selected>', page)
        self.assertEqual(self.create(days="0").status_code, 400)
        self.assertEqual(self.create(days="never").status_code, 400)
        self.assertFalse(McpClient.objects.exists())

    def test_write_scopes_need_the_password_again(self):
        self.assertEqual(self.create(preset="admin").status_code, 400)
        self.assertEqual(self.create(preset="admin", password="wrong").status_code, 400)
        self.assertFalse(McpClient.objects.exists())
        resp = self.create(preset="admin", password="pw-root")
        self.assertEqual(resp.status_code, 200)
        self.assertIn('id="mcp-token-modal"', resp.content.decode())
        self.assertIn("Keep log reading and writes in separate tokens", self.create(
            preset="custom", password="pw-root", **{"scope_logs:read": "on", "scope_apps:write": "on"}).content.decode())
        custom = self.create(preset="custom", **{"scope_support:read": "on"})
        self.assertEqual(custom.status_code, 200)
        self.assertEqual(McpClient.objects.order_by("id").last().scopes, [tokens.SUPPORT_READ])
        self.assertEqual(self.create(preset="custom").status_code, 400)

    def test_staff_can_look_but_not_change(self):
        client, _token = tokens.mint("x", [tokens.SUPPORT_READ])
        McpAuditEntry.objects.create(client=client, outcome="ok", method="ping")
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertEqual(self.client.get(reverse("hub_settings_mcp_activity")).status_code, 200)
        for post in ({"action": "create", "name": "n", "preset": "read", "days": "180"},
                     {"action": "revoke", "client": client.public_id},
                     {"action": "settings", "enabled": "on"}):
            self.assertEqual(self.client.post(self.url, post).status_code, 403, post)
        self.assertEqual(McpClient.objects.count(), 1)
        self.assertIsNone(McpClient.objects.get().revoked_at)
        self.assertFalse(config.enabled())

    def test_guests_are_sent_away(self):
        self.client.logout()
        self.assertNotEqual(self.client.get(self.url).status_code, 200)

    def test_revoke_and_settings(self):
        client, token = tokens.mint("x", [tokens.SUPPORT_READ])
        resp = self.client.post(self.url, {"action": "revoke", "client": client.public_id})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(tokens.verify(token)[1], "revoked")
        self.client.post(self.url, {"action": "settings", "enabled": "on", "log_apps": ["voice", "hub", "frame"]})
        self.assertTrue(config.enabled())
        self.assertEqual(config.log_apps(), ["frame", "voice"])
        self.client.post(self.url, {"action": "settings"})
        self.assertFalse(config.enabled())
        self.assertEqual(config.log_apps(), [])

    def test_activity_pages(self):
        for _ in range(55):
            McpAuditEntry.objects.create(outcome="ok", method="ping")
        page = self.client.get(reverse("hub_settings_mcp_activity")).content.decode()
        match = re.search(r"\?before=(\d+)", page)
        self.assertIsNotNone(match)
        older = self.client.get(reverse("hub_settings_mcp_activity") + f"?before={match.group(1)}")
        self.assertEqual(older.status_code, 200)
        self.assertNotIn("?before=", older.content.decode())

    def test_nav_entry(self):
        self.assertIn(self.url, self.client.get(reverse("hub_settings_location")).content.decode())


@tag("selenium")
class TokenModalTest(SeleniumTestCase):
    """The new token pops up in a modal whose Copy works without the Clipboard API (plain http)."""

    def setUp(self):
        super().setUp()
        get_user_model().objects.create_superuser("testuser", password="testpassword")

    def test_modal_shows_the_token_and_copy_works(self):
        b = self.browser
        login_via_browser(b, self.live_server_url)
        b.get(self.live_server_url + reverse("hub_settings_mcp"))
        wait_for_paint(b)
        b.find_element(By.ID, "mcp-name").send_keys("laptop")
        b.find_element(By.CSS_SELECTOR, "#mcp-create button[type=submit]").click()
        modal = WebDriverWait(b, 20).until(EC.visibility_of_element_located((By.ID, "mcp-token-modal")))
        token = modal.find_element(By.CSS_SELECTOR, "[data-token]").text.strip()
        self.assertRegex(token, tokens.TOKEN_RE)
        self.assertIn("won't be shown again", modal.text)
        # As over plain http: no Clipboard API, so the textarea + execCommand fallback copies.
        b.execute_script("""
            Object.defineProperty(navigator, 'clipboard', {value: undefined, configurable: true});
            window.__copied = null;
            document.execCommand = function (cmd) {
                var el = document.activeElement;
                window.__copied = cmd === 'copy' && el && el.tagName === 'TEXTAREA' ? el.value : null;
                return true;
            };""")
        copy = modal.find_element(By.CSS_SELECTOR, '[data-act="copy"]')
        copy.click()
        WebDriverWait(b, 10).until(lambda d: copy.text == "Copied \u2713")
        self.assertEqual(b.execute_script("return window.__copied"), token)
        modal.find_element(By.CSS_SELECTOR, '[data-act="done"]').click()
        WebDriverWait(b, 10).until(lambda d: not d.find_elements(By.ID, "mcp-token-modal"))
        self.assertNotIn(token, b.page_source)
        # replaceState turned the POST answer into a plain GET: a reload doesn't resubmit.
        b.refresh()
        wait_for_paint(b)
        self.assertFalse(b.find_elements(By.ID, "mcp-token-modal"))
        self.assertFalse(b.find_elements(By.ID, "mcp-already"))
        self.assertEqual(McpClient.objects.count(), 1)
