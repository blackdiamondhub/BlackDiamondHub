"""Shared fixtures: requests through daphne-mcp's ASGI app, clients per preset."""
import asyncio
import ipaddress
import json
from datetime import timedelta
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.core import signals
from django.db import close_old_connections
from django.test import TestCase, override_settings
from django.utils import timezone

from hub_mcp import config, netguard, redact, tokens, views
from hub_mcp.asgi import application
from hub_mcp.ratelimit import limiter

LAN_PEER = "192.168.1.50"
HUB_IP = "192.168.10.216"
ACCEPT = "application/json, text/event-stream"


class Response:
    def __init__(self, sent):
        start = sent[0]
        self.status = start["status"]
        self.headers = {k.decode().lower(): v.decode() for k, v in start.get("headers", ())}
        self.body = b"".join(m.get("body", b"") for m in sent[1:] if m["type"] == "http.response.body")

    def json(self):
        return json.loads(self.body)


def asgi(path="/mcp", method="POST", body=b"", headers=None, ip=LAN_PEER, kind="http"):
    """One request through ``hub_mcp.asgi.application``; the raw sent messages for websockets."""
    if isinstance(body, (dict, list)):
        body = json.dumps(body).encode()
    hdrs = {"host": "testserver"}
    hdrs.update({k.lower(): v for k, v in (headers or {}).items() if v is not None})
    scope = {"type": kind, "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
             "scheme": "http" if kind == "http" else "ws", "path": path, "raw_path": path.encode(),
             "query_string": b"", "root_path": "",
             "headers": [(k.encode(), str(v).encode()) for k, v in hdrs.items()],
             "client": (ip, 50123), "server": (HUB_IP, 8097)}
    sent = []

    async def go():
        first = True

        async def receive():
            nonlocal first
            if first:
                first = False
                if kind == "websocket":
                    return {"type": "websocket.connect"}
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.Future()  # no disconnect; cancelled when the response is done

        async def send(message):
            sent.append(message)

        await application(scope, receive, send)

    async_to_sync(go)()
    return sent if kind == "websocket" else Response(sent)


def rpc(method, params=None, msg_id=1):
    message = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


@override_settings(MCP_THREAD_SENSITIVE=True, MCP_ALLOWED_NETS=["192.168.1.0/24", "192.168.10.0/24"],
                   MCP_ALLOWED_ORIGINS=[], MCP_DENY_OWN=True)
class McpTestCase(TestCase):
    """Requests run on the test thread (``MCP_THREAD_SENSITIVE``) so they see the test's transaction."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Like django.test.Client: a request mustn't close the test's connection.
        signals.request_started.disconnect(close_old_connections)
        signals.request_finished.disconnect(close_old_connections)

    @classmethod
    def tearDownClass(cls):
        signals.request_started.connect(close_old_connections)
        signals.request_finished.connect(close_old_connections)
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        for reset in (netguard.reset, redact.reset, views.reset, limiter.reset):
            reset()
            self.addCleanup(reset)
        own = patch.object(netguard, "own_addresses", return_value=frozenset({ipaddress.ip_address(HUB_IP)}))
        own.start()
        self.addCleanup(own.stop)
        config.set_enabled(True)
        self.reader, self.read_token = tokens.mint("reader", tokens.PRESETS["read"][1])
        self.admin, self.admin_token = tokens.mint("admin", tokens.PRESETS["admin"][1])

    def call(self, message, token=None, ip=LAN_PEER, headers=None, method="POST"):
        token = self.read_token if token is None else token
        hdrs = {"content-type": "application/json", "accept": ACCEPT,
                "authorization": f"Bearer {token}" if token else None}
        hdrs.update(headers or {})
        return asgi(method=method, body=message if message is not None else b"", headers=hdrs, ip=ip)

    def tool(self, name, arguments=None, token=None):
        """``(payload, is_error)`` of a tools/call that must reach the tool."""
        resp = self.call(rpc("tools/call", {"name": name, "arguments": arguments or {}}), token=token)
        self.assertEqual(resp.status, 200, resp.body)
        result = resp.json()["result"]
        return json.loads(result["content"][0]["text"]), result["isError"]

    def expired_client(self):
        client, token = tokens.mint("old", tokens.PRESETS["read"][1])
        type(client).objects.filter(pk=client.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        return client, token
