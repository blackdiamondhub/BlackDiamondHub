"""T1 auth matrix, T2 scope matrix, T3 cookies/Origin/no middleware, plus tokens."""
import itertools
import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from hub_mcp import asgi as mcp_asgi
from hub_mcp import protocol, registry, tokens, views
from hub_mcp.models import McpAuditEntry, McpClient

from .base import McpTestCase, rpc


class AuthMatrixTests(McpTestCase):
    def cases(self):
        good = self.read_token
        public_id = self.reader.public_id
        revoked, revoked_token = tokens.mint("gone", tokens.PRESETS["read"][1])
        McpClient.objects.filter(pk=revoked.pk).update(revoked_at=timezone.now())
        expired, expired_token = self.expired_client()
        return [
            ("", "no token", None),
            ("not-a-token", "malformed token", None),
            (f"bdhmcp_{public_id}_" + "A" * 43, "wrong secret", None),
            ("bdhmcp_ffffffff_" + tokens.TOKEN_RE.match(good).group(2), "unknown client", None),
            (revoked_token, "revoked", revoked),
            (expired_token, "expired", expired),
        ]

    def test_every_tool_and_method_answers_an_identical_401(self):
        messages = [rpc("initialize", {"protocolVersion": protocol.LATEST}), rpc("tools/list"), rpc("ping")]
        messages += [rpc("tools/call", {"name": t.name, "arguments": {}}) for t in registry.all()]
        self.assertGreaterEqual(len(messages), 9)
        bodies = set()
        with patch.object(views, "_dispatch") as dispatch:
            for token, reason, client in self.cases():
                for message in messages:
                    views.reset()
                    McpAuditEntry.objects.all().delete()
                    resp = self.call(message, token=token)
                    self.assertEqual(resp.status, 401, (reason, message))
                    self.assertEqual(resp.headers["www-authenticate"], 'Bearer realm="bdh-mcp"')
                    bodies.add(resp.body)
                    row = McpAuditEntry.objects.get()
                    self.assertEqual((row.outcome, row.detail, row.client), ("unauthenticated", reason, client))
        dispatch.assert_not_called()
        self.assertEqual(bodies, {b'{"error": "invalid_token"}'})

    def test_bearer_scheme_is_case_insensitive_and_others_are_ignored(self):
        self.assertEqual(self.call(rpc("ping"), headers={"authorization": f"bearer {self.read_token}"}).status, 200)
        self.assertEqual(self.call(rpc("ping"), headers={"authorization": f"Basic {self.read_token}"}).status, 401)

    def test_revoking_takes_effect_on_the_next_request(self):
        self.assertEqual(self.call(rpc("ping")).status, 200)
        McpClient.objects.filter(pk=self.reader.pk).update(revoked_at=timezone.now())
        self.assertEqual(self.call(rpc("ping")).status, 401)


class ScopeMatrixTests(McpTestCase):
    def test_tools_are_listed_iff_allowed_and_denied_otherwise(self):
        tools = registry.all()
        self.assertTrue({t.scope for t in tools} <= set(tokens.SCOPES))
        for n in range(1, len(tokens.SCOPES) + 1):
            for scopes in itertools.combinations(tokens.SCOPES, n):
                _client, token = tokens.mint("-".join(scopes), scopes)
                listed = self.call(rpc("tools/list"), token=token).json()["result"]["tools"]
                self.assertEqual({t["name"] for t in listed}, {t.name for t in tools if t.scope in scopes}, scopes)
                for tool in tools:
                    if tool.scope in scopes:
                        continue
                    with patch.object(registry, "validate") as validate:
                        body = self.call(rpc("tools/call", {"name": tool.name}), token=token).json()
                    validate.assert_not_called()
                    self.assertEqual(body["error"]["code"], protocol.SCOPE_DENIED, (scopes, tool.name))
                    self.assertEqual(McpAuditEntry.objects.order_by("-id").first().outcome, "denied")

    def test_presets(self):
        self.assertEqual(set(tokens.PRESETS["read"][1]), {tokens.SUPPORT_READ, tokens.LOGS_READ})
        # Logs (where injected text lands) never share a preset with writes.
        for _label, scopes in tokens.PRESETS.values():
            self.assertFalse(tokens.LOGS_READ in scopes and set(scopes) & tokens.WRITE_SCOPES)


class CookieOriginTests(McpTestCase):
    def test_a_superuser_session_cookie_is_not_a_credential(self):
        from django.test import Client

        admin = get_user_model().objects.create_superuser("root", password="pw")
        browser = Client()
        browser.force_login(admin)
        cookie = f"sessionid={browser.cookies['sessionid'].value}"
        resp = self.call(rpc("tools/list"), token="", headers={"cookie": cookie})
        self.assertEqual(resp.status, 401)

    def test_any_origin_is_refused(self):
        for origin in ("http://192.168.10.216:8000", "https://evil.example", "null"):
            self.assertEqual(self.call(rpc("ping"), headers={"origin": origin}).status, 403, origin)
        with self.settings(MCP_ALLOWED_ORIGINS=["http://tool.local"]):
            self.assertEqual(self.call(rpc("ping"), headers={"origin": "http://tool.local"}).status, 200)

    def test_no_middleware_runs(self):
        seen = {}
        real = views._serve

        def spy(request, call):
            seen.update(user=hasattr(request, "user"), session=hasattr(request, "session"),
                        urlconf=getattr(request, "urlconf", None))
            return real(request, call)

        with patch.object(views, "_serve", spy):
            self.assertEqual(self.call(rpc("ping")).status, 200)
        self.assertEqual(seen, {"user": False, "session": False, "urlconf": "hub_mcp.urls"})
        self.assertEqual(mcp_asgi.django_app._view_middleware, [])


class TokenTests(TestCase):
    def test_only_the_hash_is_stored_and_tokens_verify(self):
        client, token = tokens.mint("laptop", [tokens.LOGS_READ, tokens.SUPPORT_READ])
        self.assertRegex(token, tokens.TOKEN_RE)
        secret = tokens.TOKEN_RE.match(token).group(2)
        stored = McpClient.objects.get()
        self.assertNotIn(secret, json.dumps([stored.secret_hash, stored.name, stored.public_id]))
        self.assertEqual(stored.scopes, [tokens.SUPPORT_READ, tokens.LOGS_READ])
        self.assertEqual(tokens.verify(token)[0], client)
        self.assertAlmostEqual((client.expires_at - timezone.now()).days, 179, delta=1)

    def test_scopes_and_expiry_are_checked(self):
        with self.assertRaises(ValueError):
            tokens.mint("x", ["root"])
        with self.assertRaises(ValueError):
            tokens.mint("x", [tokens.SUPPORT_READ], days=0)

    def test_touch_writes_at_most_once_a_minute(self):
        client, _token = tokens.mint("x", [tokens.SUPPORT_READ])
        now = timezone.now()
        tokens.touch(client, "192.168.1.5", now=now)
        McpClient.objects.filter(pk=client.pk).update(last_used_at=None)
        tokens.touch(client, "192.168.1.5", now=now + timedelta(seconds=30))
        self.assertIsNone(McpClient.objects.get().last_used_at)
        tokens.touch(client, "192.168.1.6", now=now + timedelta(seconds=31))
        self.assertEqual(McpClient.objects.get().last_ip, "192.168.1.6")

    def test_management_command_lists_and_revokes(self):
        from io import StringIO

        from django.core.management import call_command

        client, token = tokens.mint("laptop", [tokens.SUPPORT_READ])
        out = StringIO()
        call_command("mcp_client", "list", stdout=out)
        self.assertIn(client.public_id, out.getvalue())
        self.assertNotIn(token, out.getvalue())
        call_command("mcp_client", "revoke", client.public_id, stdout=StringIO())
        self.assertIsNotNone(McpClient.objects.get().revoked_at)
