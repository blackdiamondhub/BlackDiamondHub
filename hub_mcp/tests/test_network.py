"""T4: the network edge (daphne-mcp's ASGI app and netguard)."""
import os
import subprocess
import sys
from unittest.mock import AsyncMock, patch

from django.conf import settings
from django.test import SimpleTestCase

from hub_mcp import asgi as mcp_asgi
from hub_mcp import config, netguard
from hub_mcp.models import McpAuditEntry
from hub_mcp.netguard import own_addresses as real_own_addresses

from .base import HUB_IP, LAN_PEER, McpTestCase, asgi, rpc

FIB_TRIE = """Main:
  +-- 0.0.0.0/0 3 0 5
     |-- 0.0.0.0
        /0 universe UNICAST
     +-- 192.168.10.0/24 2 0 2
        |-- 192.168.10.0
           /24 link UNICAST
        |-- 192.168.10.216
           /32 host LOCAL
        |-- 192.168.10.255
           /32 link BROADCAST
Local:
  +-- 127.0.0.0/8 2 0 2
     |-- 127.0.0.1
        /32 host LOCAL
"""
IF_INET6 = "fe80000000000000021132fffe445566 02 40 20 80     eth0\n00000000000000000000000000000001 01 80 10 80       lo\n"


class AsgiTests(McpTestCase):
    def test_forwarding_headers_are_refused_before_django(self):
        for header in ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Forwarded-Port",
                       "X-Real-IP", "Forwarded"):
            with patch.object(mcp_asgi, "django_app", new=AsyncMock()) as django_app:
                resp = self.call(rpc("ping"), headers={header: LAN_PEER})
            self.assertEqual(resp.status, 400, header)
            django_app.assert_not_awaited()

    def test_only_the_mcp_path_is_served(self):
        for path in ("/mcp/", "/", "/admin/", "/settings/mcp/", "/mcpx"):
            self.assertEqual(asgi(path=path).status, 404, path)
        sent = asgi(kind="websocket")
        self.assertEqual(sent[-1], {"type": "websocket.close", "code": 1008})

    def test_oversized_content_length_is_refused_before_django(self):
        with patch.object(mcp_asgi, "django_app", new=AsyncMock()) as django_app:
            resp = self.call(rpc("ping"), headers={"content-length": str(256 * 1024 + 1)})
        self.assertEqual(resp.status, 413)
        django_app.assert_not_awaited()

    def test_lifespan_is_acknowledged(self):
        from asgiref.sync import async_to_sync

        messages = iter([{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])
        sent = []

        async def receive():
            return next(messages)

        async def send(message):
            sent.append(message["type"])

        async_to_sync(mcp_asgi.application)({"type": "lifespan"}, receive, send)
        self.assertEqual(sent, ["lifespan.startup.complete", "lifespan.shutdown.complete"])


class PeerTests(McpTestCase):
    def test_only_lan_peers_other_than_the_hub(self):
        for ip in ("127.0.0.1", "::1", "10.213.3.2", "172.17.0.1", HUB_IP, "8.8.8.8", "192.168.2.5", "0.0.0.0"):
            resp = self.call(rpc("ping"), ip=ip)
            self.assertEqual(resp.status, 403, ip)
        for ip in (LAN_PEER, "192.168.10.30", f"::ffff:{LAN_PEER}"):
            self.assertEqual(self.call(rpc("ping"), ip=ip).status, 200, ip)

    def test_a_token_doesnt_get_past_the_network_check(self):
        resp = self.call(rpc("ping"), ip="10.213.3.2", token=self.admin_token)
        self.assertEqual((resp.status, resp.body), (403, b"Forbidden"))
        row = McpAuditEntry.objects.get()
        self.assertEqual((row.outcome, row.detail, row.client), ("refused_network", "peer not in MCP_ALLOWED_NETS",
                                                                 None))

    def test_host_header_must_be_allowed(self):
        self.assertEqual(self.call(rpc("ping"), headers={"host": "evil.example"}).status, 403)

    def test_deny_own_can_be_turned_off_for_tests(self):
        with self.settings(MCP_DENY_OWN=False, MCP_ALLOWED_NETS=["127.0.0.1/32"]):
            self.assertEqual(self.call(rpc("ping"), ip="127.0.0.1").status, 200)

    def test_disabled_is_a_plain_404_without_audit(self):
        config.set_enabled(False)
        resp = self.call(rpc("ping"))
        self.assertEqual(resp.status, 404)
        self.assertFalse(McpAuditEntry.objects.exists())


class OwnAddressTests(McpTestCase):
    def test_parses_proc(self):
        self.assertEqual({str(a) for a in netguard.parse_fib_trie(FIB_TRIE)}, {HUB_IP, "127.0.0.1"})
        self.assertEqual({str(a) for a in netguard.parse_if_inet6(IF_INET6)}, {"fe80::211:32ff:fe44:5566", "::1"})

    def test_own_addresses_read_proc_and_are_cached(self):
        reads = []

        def read(path):
            reads.append(path)
            return FIB_TRIE if path == netguard.FIB_TRIE else IF_INET6

        netguard.reset()
        with patch.object(netguard, "own_addresses", real_own_addresses), \
                patch.object(netguard, "_read", side_effect=read):
            self.assertIn(netguard.ipaddress.ip_address(HUB_IP), netguard.own_addresses(now=1000.0))
            netguard.own_addresses(now=1030.0)
            self.assertEqual(len(reads), 2)
            netguard.own_addresses(now=1061.0)
            self.assertEqual(len(reads), 4)
            self.assertEqual(self.call(rpc("ping"), ip=HUB_IP).status, 403)


class ProductionSettingsTests(SimpleTestCase):
    def test_the_own_address_block_cant_be_turned_off(self):
        env = dict(os.environ, MCP_DENY_OWN="0", DJANGO_SECRET_KEY="x", DJANGO_SETTINGS_MODULE="BlackDiamondHub.settings")
        run = subprocess.run([sys.executable, "-c", "from BlackDiamondHub import settings; print(settings.MCP_DENY_OWN)"],
                             cwd=settings.BASE_DIR, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(run.stdout.strip(), "True", run.stderr[-2000:])
