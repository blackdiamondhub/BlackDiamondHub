"""T9 protocol and T12 audit completeness."""
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from hub_mcp import protocol, tokens, views
from hub_mcp.models import McpAuditEntry
from hub_mcp.ratelimit import limiter

from .base import McpTestCase, rpc


class ProtocolTests(McpTestCase):
    def test_initialize_negotiates_the_version(self):
        for asked, got in (("2025-06-18", "2025-06-18"), ("2025-11-25", "2025-11-25"), ("2099-01-01", protocol.LATEST),
                           (None, protocol.LATEST)):
            params = {"protocolVersion": asked, "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}
            result = self.call(rpc("initialize", params)).json()["result"]
            self.assertEqual(result["protocolVersion"], got)
        self.assertEqual(result["capabilities"], {"tools": {"listChanged": False}})
        self.assertEqual(result["serverInfo"]["name"], "blackdiamondhub")
        self.assertRegex(result["serverInfo"]["version"], r"^1\+")
        self.assertIn("untrusted_text", result["instructions"])

    def test_protocol_version_header(self):
        ok = self.call(rpc("tools/list"), headers={"mcp-protocol-version": "2025-06-18"})
        self.assertEqual(ok.status, 200)
        bad = self.call(rpc("tools/list"), headers={"mcp-protocol-version": "1999-01-01"})
        self.assertEqual(bad.status, 400)
        self.assertEqual(bad.json()["error"]["code"], protocol.INVALID_REQUEST)
        # initialize carries its version in the body
        self.assertEqual(self.call(rpc("initialize", {}), headers={"mcp-protocol-version": "x"}).status, 200)

    def test_only_post(self):
        for method in ("GET", "DELETE", "PUT"):
            resp = self.call(None, method=method)
            self.assertEqual((resp.status, resp.headers.get("allow")), (405, "POST"), method)

    def test_message_shapes(self):
        cases = [
            (b"{not json", 400, protocol.PARSE_ERROR),
            ([rpc("ping")], 400, protocol.INVALID_REQUEST),
            ({"id": 1, "method": "ping"}, 400, protocol.INVALID_REQUEST),
            ({"jsonrpc": "2.0", "id": True, "method": "ping"}, 400, protocol.INVALID_REQUEST),
            ({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": [1]}, 200, protocol.INVALID_PARAMS),
            (rpc("resources/list"), 200, protocol.METHOD_NOT_FOUND),
            (rpc("tools/call", {"name": "nope"}), 200, protocol.METHOD_NOT_FOUND),
        ]
        for body, status, code in cases:
            resp = self.call(body)
            self.assertEqual(resp.status, status, body)
            self.assertEqual(resp.json()["error"]["code"], code, body)

    def test_notifications_and_responses_are_accepted(self):
        for body in ({"jsonrpc": "2.0", "method": "notifications/initialized"},
                     {"jsonrpc": "2.0", "id": 7, "result": {}}):
            resp = self.call(body)
            self.assertEqual((resp.status, resp.body), (202, b""))

    def test_accept_and_size(self):
        self.assertEqual(self.call(rpc("ping"), headers={"accept": "text/event-stream"}).status, 406)
        self.assertEqual(self.call(rpc("ping"), headers={"accept": "*/*"}).status, 200)
        big = rpc("ping", {"pad": "x" * (256 * 1024)})
        self.assertEqual(self.call(big).status, 413)

    def test_stateless_and_no_structured_output(self):
        resp = self.call(rpc("initialize", {}), headers={"mcp-session-id": "abc"})
        self.assertNotIn("mcp-session-id", resp.headers)
        self.assertEqual(resp.headers["content-type"], "application/json")
        tools = self.call(rpc("tools/list"), headers={"mcp-session-id": "abc"}).json()["result"]["tools"]
        self.assertTrue(tools)
        for tool in tools:
            self.assertNotIn("outputSchema", tool)
            self.assertTrue(tool["annotations"]["readOnlyHint"])
            self.assertFalse(tool["annotations"]["openWorldHint"])
        result = self.call(rpc("tools/call", {"name": "audit_list"})).json()["result"]
        self.assertNotIn("structuredContent", result)
        self.assertEqual(result["content"][0]["type"], "text")

    def test_bad_arguments_are_a_tool_error(self):
        result = self.call(rpc("tools/call", {"name": "audit_list", "arguments": {"limit": 0}})).json()["result"]
        self.assertTrue(result["isError"])
        self.assertIn("at least 1", result["content"][0]["text"])

    def test_results_are_trimmed_to_fit(self):
        text = views._fit({"rows": list(range(50000)), "small": [1]}, 1024)
        self.assertLessEqual(len(text.encode()), 1024)
        self.assertIn('"truncated":true', text)

    def test_rate_limited(self):
        with patch.object(limiter, "allow_client", return_value=False):
            resp = self.call(rpc("ping"))
        self.assertEqual((resp.status, resp.headers["retry-after"]), (429, "1"))
        self.assertEqual(resp.json()["error"]["code"], protocol.RATE_LIMITED)


class AuditTests(McpTestCase):
    def test_every_path_writes_exactly_one_row(self):
        paths = [
            ("network", dict(ip="10.213.3.2"), "refused_network"),
            ("method", dict(method="GET"), "error"),
            ("accept", dict(headers={"accept": "text/html"}), "error"),
            ("size", dict(body=rpc("ping", {"pad": "x" * 300000})), "error"),
            ("auth", dict(token="bad"), "unauthenticated"),
            ("parse", dict(body=b"{"), "error"),
            ("notification", dict(body={"jsonrpc": "2.0", "method": "notifications/initialized"}), "ok"),
            ("ping", dict(body=rpc("ping")), "ok"),
            ("tool", dict(body=rpc("tools/call", {"name": "audit_list"})), "ok"),
            ("denied", dict(body=rpc("tools/call", {"name": "app_logs", "arguments": {"app": "hub"}}),
                            token="admin"), "denied"),
            ("unknown", dict(body=rpc("tools/call", {"name": "nope"})), "error"),
        ]
        for label, kw, outcome in paths:
            McpAuditEntry.objects.all().delete()
            views.reset()
            body = kw.pop("body", rpc("ping"))
            token = kw.pop("token", None)
            token = self.admin_token if token == "admin" else token
            self.call(body, token=token, **kw)
            self.assertEqual(McpAuditEntry.objects.count(), 1, label)
            self.assertEqual(McpAuditEntry.objects.get().outcome, outcome, label)
        row = McpAuditEntry.objects.get()
        self.assertEqual((row.client, row.tool, row.ip), (self.reader, "nope", "192.168.1.50"))

    def test_denied_by_scope(self):
        _client, token = tokens.mint("logs", [tokens.LOGS_READ])
        self.call(rpc("tools/call", {"name": "hub_status"}), token=token)
        row = McpAuditEntry.objects.get()
        self.assertEqual((row.outcome, row.detail), ("denied", "scope support:read"))

    def test_unauthenticated_and_refused_are_throttled_per_peer(self):
        for _ in range(5):
            self.call(rpc("ping"), token="bad")
            self.call(rpc("ping"), ip="10.213.3.2")
        self.call(rpc("ping"), token="bad", ip="192.168.1.51")
        self.assertEqual(sorted(McpAuditEntry.objects.values_list("outcome", "ip")),
                         [("refused_network", "10.213.3.2"), ("unauthenticated", "192.168.1.50"),
                          ("unauthenticated", "192.168.1.51")])
        for _ in range(3):
            self.call(rpc("ping"))
        self.assertEqual(McpAuditEntry.objects.filter(outcome="ok").count(), 3)

    def test_throttle_expires(self):
        self.assertFalse(views._throttled(("x",), now=100.0))
        self.assertTrue(views._throttled(("x",), now=159.0))
        self.assertFalse(views._throttled(("x",), now=161.0))


class TrimTests(TestCase):
    def test_trim_keeps_the_newest_and_drops_old(self):
        rows = [McpAuditEntry.objects.create(outcome="ok", method="ping") for _ in range(6)]
        McpAuditEntry.objects.filter(pk=rows[5].pk).update(created=timezone.now() - timedelta(days=91))
        McpAuditEntry.trim(keep=3)
        self.assertEqual(sorted(McpAuditEntry.objects.values_list("pk", flat=True)), [r.pk for r in rows[2:5]])
