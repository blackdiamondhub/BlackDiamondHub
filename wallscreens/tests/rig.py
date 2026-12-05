"""Shared rig for the wall screen tests: an enrolled screen, its WebView (a
test client with the screen's credential), and its live page socket."""
import json
import secrets
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from hub import screens
from wallscreens import core
from wallscreens.models import ScreenLease, WallScreen

IP = "127.0.0.1"


def admin(username="stefan", first="Stefan", **kw):
    return get_user_model().objects.create_user(username, password="pw-" + username, first_name=first,
                                                is_staff=True, **kw)


def guest_user(username="pat"):
    return get_user_model().objects.create_user(username, password="pw-" + username, first_name="Pat")


class Wall:
    """One enrolled wall screen and its kiosk WebView."""

    _n = 0

    def __init__(self, name="Kitchen", ip=IP):
        Wall._n += 1
        self.secret = secrets.token_urlsafe(32)
        self.screen = WallScreen.objects.create(name=name, secret_hash=core._hash(self.secret), last_ip=ip)
        ScreenLease.objects.create(screen=self.screen)
        self.id = self.screen.public_id
        self.ip = ip
        self.channel = f"test.chan.{Wall._n}"
        self.client = self.webview()
        self.csrf = None

    def webview(self, **extra):
        return Client(enforce_csrf_checks=True, HTTP_AUTHORIZATION=f"BDH-Screen {self.id}:{self.secret}",
                      HTTP_USER_AGENT="Mozilla/5.0 BDHDisplay/1.18", REMOTE_ADDR=self.ip, **extra)

    @property
    def session_key(self):
        c = self.client.cookies.get("sessionid")
        return c.value if c else None

    def check_in(self, client=None):
        client = client or self.client
        r = client.post("/wall-screens/device/check-in/", data=json.dumps({"version": "1.18"}),
                        content_type="application/json")
        if r.status_code == 200:
            self.csrf = r.json()["csrf"]
        return r

    def connect(self, channel=None, session_key=None):
        """The page's alerts socket said hello."""
        screens.hello(channel or self.channel, self.ip, session_key or self.session_key, kiosk=True,
                      width=1920, height=1080, device=self.id)

    def boot(self):
        """Check in, then the page connects: ready for a grant."""
        assert self.check_in().status_code == 200
        self.connect()
        return self

    def redeem(self, grant, client=None, csrf=None, **extra):
        client = client or self.client
        return client.post("/wall-screens/device/redeem/", data=json.dumps({"grant": grant}),
                           content_type="application/json", HTTP_X_CSRFTOKEN=csrf or self.csrf, **extra)

    def user(self):
        return core.user_for_session(self.session_key)

    def lease(self):
        return ScreenLease.objects.get(screen=self.screen)


class Sent:
    """Captures ``hub.alerts.send_to``: what each page socket was sent."""

    def __init__(self, ok=True):
        self.messages = []
        self.ok = ok
        self._p = patch("hub.alerts.send_to", side_effect=self._send)

    def _send(self, channel, message):
        self.messages.append((channel, message))
        return self.ok

    def __enter__(self):
        self._p.start()
        return self

    def __exit__(self, *a):
        self._p.stop()

    def grants(self, channel=None):
        return [m["grant"] for c, m in self.messages
                if m.get("type") == "hub.wall_signin" and (channel is None or c == channel)]

    def last_grant(self):
        return self.grants()[-1]

    def signouts(self, channel=None):
        return [m for c, m in self.messages if m.get("type") == "hub.wall_signout" and (channel is None or c == channel)]


def stay(key="stay-1", hours=48, admin_stay=True, start=None):
    now = start or timezone.now()
    return (core.ADMIN if admin_stay else core.GUEST,
            {"key": key, "arrival": now - timedelta(hours=1), "checkout": now + timedelta(hours=hours), "guest": ""})


def stays_with_ids(on=True):
    """The Stays app's source setting: its own bookings (stable stay ids) or not."""
    from hub_settings.models import AppSetting

    AppSetting.objects.filter(app_id=core.STAYS_APP, key=core.STAYS_SOURCE_KEY).delete()
    AppSetting.objects.create(app_id=core.STAYS_APP, key=core.STAYS_SOURCE_KEY,
                              value=core.STAYS_SOURCE_WITH_IDS if on else "ha_sensor")


def last_stay(kind, st):
    """What reconcile last saw from Stays (a redemption checks a stay grant against it)."""
    core._save_setting(core.LAST_KEY, {"kind": kind, "key": st["key"] if st else "",
                                       "ends": st["checkout"].isoformat() if st else ""})
