"""T11: Settings → MCP access."""
import re

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from hub_mcp import config, tokens
from hub_mcp.models import McpAuditEntry, McpClient


class SettingsPageTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.root = users.create_superuser("root", password="pw-root")
        self.staff = users.create_user("staff", password="pw", is_staff=True)
        self.url = reverse("hub_settings_mcp")
        self.client.force_login(self.root)

    def create(self, **post):
        data = {"action": "create", "name": "Stefan laptop", "preset": "read", "days": "180"}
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
        self.assertIn("copilot mcp add --transport http", resp.content.decode())
        self.assertIn(" bdh-read http://testserver:8097/mcp", resp.content.decode())
        again = self.client.get(self.url)
        self.assertEqual(again.status_code, 200)
        self.assertNotIn(token, again.content.decode())
        self.assertNotIn(tokens.TOKEN_RE.match(token).group(2), again.content.decode())
        self.assertIn(client.public_id, again.content.decode())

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
        self.assertIn(" bdh-admin http://", resp.content.decode())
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
