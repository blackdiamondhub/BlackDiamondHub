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

**Who may see an alert (#469).** Every alert gets an id when it is sent, and
a registry (:data:`_registry`) keeps its audience: the app, the key, whether
it is ``admins_only`` and whether its app is in
``guest_access.ALERT_PASSTHROUGH``. A screen gets the alert only if its viewer
may see it now (:meth:`AlertConsumer._may_see`), and each connection keeps
the ids it delivered. Pages then ask again: ``{"type": "sync", "ids": [...]}``
every 20 s, on reconnect and when they come back to the foreground; the reply
``{"type": "clear", "ids": [...]}`` names those to close: an id this
connection never delivered (another socket's, or from before a restart), one
that expired, or one its viewer may no longer see. The reply is sent even when
empty: the page counts it as the last successful sync, and closes restricted
pop-ups 60 s after that (all of them at 90 s) if no reply comes. A share
change (``guest_access``) and a sign-out re-check open pop-ups at once
(``hub.reaudit``). A dismiss only reaches the connections that showed that alert.
"""
import asyncio
import collections
import hashlib
import logging
import threading
import time
import uuid

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from channels.layers import get_channel_layer

from . import screen_speakers, screens

log = logging.getLogger(__name__)

GROUP = "hub.alerts"
KEEP_EXTRA = 660            # an alert kept open may outlive its ttl by KEEP_MAX_S (alerts.js) + a minute
MAX_REGISTRY = 2000
MAX_DELIVERED = 64
MAX_SYNC_IDS = 16

_loop = None
_lock = threading.Lock()
_registry = collections.OrderedDict()   # id -> {"app", "key", "admins_only", "passthrough", "expires"}


def session_group(session_key):
    """The group of every screen signed in with ``session_key`` (sign-out re-checks it)."""
    return "alerts.s." + hashlib.sha256(session_key.encode()).hexdigest()[:16]


def register(app, key, admins_only=False, ttl=60):
    """Record a new alert's audience; returns its id."""
    from .guest_access import ALERT_PASSTHROUGH

    alert_id = uuid.uuid4().hex
    now = time.monotonic()
    try:
        ttl = max(0, min(int(ttl or 60), 3600))
    except (TypeError, ValueError):
        ttl = 60
    meta = {"app": str(app or ""), "key": str(key or ""), "admins_only": bool(admins_only),
            "passthrough": str(app or "") in ALERT_PASSTHROUGH, "expires": now + ttl + KEEP_EXTRA}
    with _lock:
        while _registry and (len(_registry) >= MAX_REGISTRY or next(iter(_registry.values()))["expires"] < now):
            _registry.popitem(last=False)
        _registry[alert_id] = meta
    return alert_id


def lookup(alert_id):
    """The audience of a live alert, or None (unknown or expired)."""
    with _lock:
        meta = _registry.get(alert_id) if isinstance(alert_id, str) else None
    if meta is None or meta["expires"] < time.monotonic():
        return None
    return meta


def guest_ok(meta):
    """Whether any viewer may keep this pop-up while the page can't sync."""
    return bool(meta["passthrough"] and not meta["admins_only"])


def audience_allows(meta, admin):
    if admin:
        return True
    if meta["admins_only"]:
        return False
    if meta["passthrough"]:
        return True
    from .guest_access import allowed

    return allowed(meta["app"], False)


class AlertConsumer(AsyncJsonWebsocketConsumer):
    async def connect(self):
        global _loop
        _loop = asyncio.get_running_loop()
        if self.channel_layer is None:
            await self.close()
            return
        self.delivered = collections.OrderedDict()   # id -> (app, key)
        self.session_group = None
        key = self._session_key()
        await self.channel_layer.group_add(GROUP, self.channel_name)
        if key:
            self.session_group = session_group(key)
            await self.channel_layer.group_add(self.session_group, self.channel_name)
        await self.accept()
        screens.connected(self.channel_name, self._ip())

    async def disconnect(self, code):
        conn = screens.channel_screen(self.channel_name)
        screens.gone(self.channel_name)
        screen_speakers.channel_gone(self.channel_name)
        if conn is not None and conn.device:
            await database_sync_to_async(_wall_seen)(conn.device)
        if self.channel_layer is not None:
            await self.channel_layer.group_discard(GROUP, self.channel_name)
            if getattr(self, "session_group", None):
                await self.channel_layer.group_discard(self.session_group, self.channel_name)

    def _session_key(self):
        return getattr(self.scope.get("session"), "session_key", None) or ""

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
        if isinstance(content, dict) and content.get("type") == "sync":
            await self._resync(content.get("ids"), content.get("seq"))
            return
        if isinstance(content, dict) and content.get("type") == "speaker":
            await self._speaker(content)
            return
        if isinstance(content, dict) and content.get("type") == "spoke":
            await screen_speakers.reply(self.channel_name, content.get("id"), content.get("result"))
            return
        if not isinstance(content, dict) or content.get("type") != "hello":
            return
        key = getattr(self.scope.get("session"), "session_key", None)
        kiosk = content.get("kiosk") is True
        # A wall screen is known from its session, which only its kiosk app can
        # tie to it (wallscreens.core.check_in); nothing the page says counts.
        device = await database_sync_to_async(_device_of)(key) if kiosk and key else None
        screen_id = screens.hello(self.channel_name, self._ip(), key, content.get("screen"),
                                  kiosk, content.get("w"), content.get("h"), device)
        await self.send_json({"type": "screen", "id": screen_id})
        if device:
            await database_sync_to_async(_wall_connected)(device)

    async def hub_wall_signin(self, event):
        """A one-use sign-in for this page only (wallscreens.core.sign_in)."""
        grant = event.get("grant")
        if isinstance(grant, str):
            await self.send_json({"type": "wall_signin", "grant": grant})

    def _header(self, name):
        for key, value in self.scope.get("headers") or ():
            if key == name:
                return value.decode("latin-1")
        return ""

    async def _speaker(self, content):
        """The page's speaker ticket (hub.screen_speakers): this socket plays its screen's announcements
        only if the ticket holds. A page that can't play audio (no ``audio``) never claims one."""
        value = content.get("ticket")
        if content.get("audio") != 1 or not isinstance(value, str):
            screen_speakers.unmark(self.channel_name)
            await self.send_json({"type": "speaker", "ok": False})
            return
        device = await screen_speakers.claim(self.channel_name, self._session_key(), value,
                                             self._header(b"origin"), self._header(b"host"))
        log.info("screen speaker: socket %s for %s", "eligible" if device else "refused",
                 device[:8] if device else "-")
        await self.send_json({"type": "speaker", "ok": device is not None})

    async def hub_speak(self, event):
        """Play an announcement (screen_speakers.screen_speak, already checked for this socket)."""
        if isinstance(event.get("speak"), dict):
            await self.send_json({**event["speak"], "type": "speak"})

    async def hub_speak_cancel(self, event):
        await self.send_json({"type": "speak_cancel", "id": str(event.get("id") or "")})

    async def hub_wall_signout(self, event):
        await self.send_json({"type": "wall_signout", "why": str(event.get("why") or "")})

    async def hub_assist(self, event):
        message = {k: v for k, v in event.items() if k != "type"} | {"type": "assist"}
        if event.get("action") == "show":
            # The assistant's pop-up is an alert too: the same audience checks apply.
            alert_id = register(event.get("app"), "assist:" + str(event.get("sid") or ""), ttl=event.get("ttl") or 120)
            meta = lookup(alert_id)
            if not await self._may_see(meta):
                return
            self._delivered(alert_id, meta)
            message.update(id=alert_id, guest_ok=guest_ok(meta))
        elif not await self._may_use(event.get("app")):
            # "open" (or anything else) is checked again at delivery too (R-6):
            # it was queued for this screen before the app was hidden or the
            # viewer signed out, and it would navigate to the app's page.
            return
        await self.send_json(message)

    @database_sync_to_async
    def _may_use(self, app_id):
        from .guest_access import allowed

        return bool(app_id) and allowed(str(app_id), self._signed_in_admin_now())

    async def hub_assist_end(self, event):
        await self.send_json({"type": "assist_end", "sid": event.get("sid", "")})

    async def hub_alert(self, event):
        alert = event["alert"]
        alert_id = event.get("id")
        meta = lookup(alert_id)
        if meta is None or not await self._may_see(meta):
            return
        self._delivered(alert_id, meta)
        await self.send_json({"type": "alert", **alert, "id": alert_id, "guest_ok": guest_ok(meta)})

    def _delivered(self, alert_id, meta):
        self.delivered[alert_id] = (meta["app"], meta["key"])
        while len(self.delivered) > MAX_DELIVERED:
            self.delivered.popitem(last=False)

    async def _may_see(self, meta, signed_out=False):
        if meta is None:
            return False
        return await self._check(meta, signed_out)

    @database_sync_to_async
    def _check(self, meta, signed_out=False):
        """``meta``'s audience against who this screen is now (the session re-read)."""
        return audience_allows(meta, False if signed_out else self._signed_in_admin_now())

    def _signed_in_admin_now(self):
        from .guest_access import is_admin

        from wallscreens.core import user_for_session

        key = self._session_key()
        if not key:
            return False
        # Re-read, and held to a wall screen's lease: an expired or revoked sign-in is a guest.
        return is_admin(user_for_session(key))

    async def _signed_in_admin(self):
        return await database_sync_to_async(self._signed_in_admin_now)()

    async def _stale(self, ids, signed_out=False):
        """The ids in ``ids`` this screen must close (see the module docstring)."""
        out = []
        admin = None
        for alert_id in ids:
            # Membership first: nothing is looked up for an id this socket wasn't sent.
            if alert_id not in self.delivered:
                out.append(alert_id)
                continue
            meta = lookup(alert_id)
            if meta is not None:
                if admin is None:
                    admin = False if signed_out else await self._signed_in_admin()
                if await database_sync_to_async(audience_allows)(meta, admin):
                    continue
            out.append(alert_id)
            self.delivered.pop(alert_id, None)
        return out

    async def _resync(self, ids, seq=None):
        if not isinstance(ids, list):
            ids = []
        ids = [i for i in ids if isinstance(i, str) and 0 < len(i) <= 64][:MAX_SYNC_IDS]
        # "reply": only this answer to a sync counts as one (alerts.js); an
        # unsolicited clear (hub_reaudit) doesn't push the page's deadline back.
        reply = {"type": "clear", "ids": await self._stale(ids), "reply": True}
        # "seq": the page's check of a queued pop-up before it shows it, answered by number (alerts.js drain).
        if isinstance(seq, int) and not isinstance(seq, bool) and 0 < seq < 2 ** 31:
            reply["seq"] = seq
        await self.send_json(reply)

    async def hub_reaudit(self, event):
        """A share changed or this session signed out: close what may no longer show."""
        stale = await self._stale(list(self.delivered), signed_out=bool(event.get("signed_out")))
        if stale:
            await self.send_json({"type": "clear", "ids": stale})

    async def hub_dismiss(self, event):
        if (event["app"], event["key"]) not in self.delivered.values():
            return
        await self.send_json({"type": "dismiss", "app": event["app"], "key": event["key"]})


def _device_of(session_key):
    from wallscreens.core import device_of_session

    return device_of_session(session_key)


def _wall_connected(device):
    from wallscreens.core import connected

    connected(device)


def _wall_seen(device):
    from wallscreens.core import seen

    seen(device)


def send(alert):
    """``bdh_sdk.alerts`` sender: thread-safe and never blocks."""
    data = alert.as_dict()
    alert_id = register(data.get("app"), data.get("key"), data.get("admins_only"), data.get("ttl"))
    _group_send({"type": "hub.alert", "alert": data, "id": alert_id}, alert.key)


def reaudit_all():
    """Every screen re-checks its open pop-ups now (the guest list changed)."""
    _group_send({"type": "hub.reaudit"}, "reaudit")


def signed_out(session_key):
    """The screens signed in with ``session_key`` close what only that sign-in showed."""
    if session_key:
        _group_send({"type": "hub.reaudit", "signed_out": True}, "sign-out", group=session_group(session_key))


def dismiss(app, key):
    """``bdh_sdk.alerts`` dismisser: closes ``key`` on every screen."""
    _group_send({"type": "hub.dismiss", "app": app, "key": key}, key)


def _group_send(message, key, group=GROUP):
    loop, layer = _loop, get_channel_layer()
    if loop is None or loop.is_closed() or layer is None:
        log.debug("no screens connected; dropping %s for %s", message["type"], key)
        return
    future = asyncio.run_coroutine_threadsafe(layer.group_send(group, message), loop)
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
