"""Pop-up alerts: the hub end of ``bdh_sdk.alerts``.

Every hub page opens ``ws/hub/alerts/`` and joins :data:`GROUP`. Apps call
``bdh_sdk.alerts.push``, which lands in :func:`send`, from any thread, and
``bdh_sdk.alerts.dismiss``, which lands in :func:`dismiss`.

``InMemoryChannelLayer`` queues belong to the server's event loop, so a
``group_send`` from another loop (an app's worker thread) can sit unnoticed
until the server loop next wakes. :func:`send` always hands the send to the
loop the consumers run on, which it learns when a screen connects. With no
screen connected there is nobody to show the alert to, so it is dropped.

An ``admins_only`` alert only goes to screens signed in as an admin right
now: the session is re-read for each one, so a screen that signed out (or
whose session expired) since connecting is treated as a guest.

The same socket gives each page its screen id (``hub.screens``): the page
says ``{"type": "hello", "screen": <its previous id or null>, "kiosk",
"w", "h"}`` and gets ``{"type": "screen", "id"}``. The assistant's
``show``/``open`` (``hub.assist``) and the end of a conversation go to that
one connection only (:func:`send_to`), never the group.
"""
import asyncio
import logging
from importlib import import_module
from types import SimpleNamespace

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from channels.layers import get_channel_layer

from . import screens

log = logging.getLogger(__name__)

GROUP = "hub.alerts"

_loop = None


class AlertConsumer(AsyncJsonWebsocketConsumer):
    async def connect(self):
        global _loop
        _loop = asyncio.get_running_loop()
        if self.channel_layer is None:
            await self.close()
            return
        await self.channel_layer.group_add(GROUP, self.channel_name)
        await self.accept()
        screens.connected(self.channel_name, self._ip())

    async def disconnect(self, code):
        screens.gone(self.channel_name)
        if self.channel_layer is not None:
            await self.channel_layer.group_discard(GROUP, self.channel_name)

    def _ip(self):
        client = self.scope.get("client")
        return str(client[0]) if client else ""

    @classmethod
    async def decode_json(cls, text_data):
        try:
            return await super().decode_json(text_data)
        except ValueError:
            return None

    async def receive_json(self, content, **kwargs):
        if not isinstance(content, dict) or content.get("type") != "hello":
            return
        key = getattr(self.scope.get("session"), "session_key", None)
        screen_id = screens.hello(self.channel_name, self._ip(), key, content.get("screen"),
                                  content.get("kiosk") is True, content.get("w"), content.get("h"))
        await self.send_json({"type": "screen", "id": screen_id})

    async def hub_assist(self, event):
        await self.send_json({k: v for k, v in event.items() if k != "type"} | {"type": "assist"})

    async def hub_assist_end(self, event):
        await self.send_json({"type": "assist_end", "sid": event.get("sid", "")})

    async def hub_alert(self, event):
        alert = event["alert"]
        if alert.get("admins_only") and not await self._signed_in_admin():
            return
        await self.send_json({"type": "alert", **alert})

    @database_sync_to_async
    def _signed_in_admin(self):
        from django.conf import settings
        from django.contrib.auth import get_user

        key = getattr(self.scope.get("session"), "session_key", None)
        if not key:
            return False
        session = import_module(settings.SESSION_ENGINE).SessionStore(session_key=key)
        user = get_user(SimpleNamespace(session=session))
        return bool(user.is_authenticated and user.is_active and user.is_staff)

    async def hub_dismiss(self, event):
        await self.send_json({"type": "dismiss", "app": event["app"], "key": event["key"]})


def send(alert):
    """``bdh_sdk.alerts`` sender: thread-safe and never blocks."""
    _group_send({"type": "hub.alert", "alert": alert.as_dict()}, alert.key)


def dismiss(app, key):
    """``bdh_sdk.alerts`` dismisser: closes ``key`` on every screen."""
    _group_send({"type": "hub.dismiss", "app": app, "key": key}, key)


def _group_send(message, key):
    loop, layer = _loop, get_channel_layer()
    if loop is None or loop.is_closed() or layer is None:
        log.debug("no screens connected; dropping %s for %s", message["type"], key)
        return
    future = asyncio.run_coroutine_threadsafe(layer.group_send(GROUP, message), loop)
    future.add_done_callback(_log_failure)


def _log_failure(future):
    if not future.cancelled() and future.exception() is not None:
        log.warning("alert push failed", exc_info=future.exception())


def send_to(channel, message):
    """Send ``message`` to one page's socket; False if it can't go (no loop)."""
    loop, layer = _loop, get_channel_layer()
    if loop is None or loop.is_closed() or layer is None or not channel:
        return False
    future = asyncio.run_coroutine_threadsafe(layer.send(channel, message), loop)
    future.add_done_callback(_log_failure)
    return True
