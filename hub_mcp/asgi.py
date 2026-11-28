"""ASGI entry point of daphne-mcp: ``daphne hub_mcp.asgi:application``.

Its own process (docker/entrypoint.sh), started without ``--proxy-headers`` so
``REMOTE_ADDR`` is the real TCP peer. Only ``POST /mcp`` reaches Django, through
a handler with no middleware (no sessions, no auth, no CSRF) and the
``hub_mcp.urls`` URL conf. Requests carrying forwarding headers are refused
before Django runs.
"""
import logging
import os
import threading
import time

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "BlackDiamondHub.settings")
django.setup(set_prefix=False)

from django.core.handlers.asgi import ASGIHandler  # noqa: E402
from django.core.handlers.exception import convert_exception_to_response  # noqa: E402
from django.db import close_old_connections, connections  # noqa: E402

from . import config, logfiles  # noqa: E402
from .views import MAX_BODY  # noqa: E402

log = logging.getLogger(__name__)

URLCONF = "hub_mcp.urls"
PATH = "/mcp"
FORWARD_HEADERS = frozenset({b"x-forwarded-for", b"x-forwarded-host", b"x-forwarded-proto", b"x-forwarded-port",
                             b"x-real-ip", b"forwarded"})


class McpHandler(ASGIHandler):
    """Django without middleware, routed by ``hub_mcp.urls``."""

    def load_middleware(self, is_async=False):
        self._view_middleware = []
        self._template_response_middleware = []
        self._exception_middleware = []
        self._middleware_chain = convert_exception_to_response(self._get_response_async)

    def create_request(self, scope, body_file):
        request, error = super().create_request(scope, body_file)
        if request is not None:
            request.urlconf = URLCONF
        return request, error


django_app = McpHandler()


async def _plain(send, status, body=b""):
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"text/plain; charset=utf-8"),
                            (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


async def _lifespan(receive, send):
    while True:
        message = await receive()
        if message["type"] == "lifespan.startup":
            await send({"type": "lifespan.startup.complete"})
        elif message["type"] == "lifespan.shutdown":
            await send({"type": "lifespan.shutdown.complete"})
            return


async def application(scope, receive, send):
    if scope["type"] == "lifespan":
        return await _lifespan(receive, send)
    if scope["type"] == "websocket":
        await receive()
        return await send({"type": "websocket.close", "code": 1008})
    if scope["type"] != "http":
        return None
    if scope.get("path") != PATH:
        return await _plain(send, 404, b"Not Found")
    headers = scope.get("headers") or ()
    if any(name.lower() in FORWARD_HEADERS for name, _value in headers):
        return await _plain(send, 400, b"forwarding headers not accepted")
    for name, value in headers:
        if name.lower() == b"content-length":
            try:
                too_big = int(value) > MAX_BODY
            except ValueError:
                too_big = False
            if too_big:
                return await _plain(send, 413, b"Request Entity Too Large")
    return await django_app(scope, receive, send)


def _heartbeat():
    """Tells Settings the listener is up (``config.listener_running``)."""
    while True:
        try:
            close_old_connections()
            config.beat()
        except Exception:  # noqa: BLE001 - try again next time
            log.warning("MCP heartbeat failed", exc_info=True)
        finally:
            connections.close_all()
        time.sleep(config.HEARTBEAT_EVERY)


if logfiles.process() == "mcp":
    threading.Thread(target=_heartbeat, name="mcp-heartbeat", daemon=True).start()
