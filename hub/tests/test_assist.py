"""Assistant show/open on the screen being talked at (hub.assist, hub.screens)."""
import asyncio
import importlib
import json
import pathlib
import re
import time
import uuid
from unittest import mock

from asgiref.sync import async_to_sync
from bdh_sdk.tools import NEEDS_TOUCH, Tool, ToolResult
from channels.testing import WebsocketCommunicator
from django.conf import settings
from django.contrib.auth.models import User
from django.core import signing
from django.test import Client, TransactionTestCase, override_settings

from broker.tests.base import auth, make_install, manifest
from hub import alerts, assist, screens, tools
from hub.plugins import ALL_MODES, GUEST, ADMIN, ADMIN_ONLY, PluginSpec
from hub.tests.test_tools import PLUGINS, STATE, GatewayTestCase, Recorder, _tile
from hub_settings.models import AppSetting

HEADERS = [(b"origin", b"http://testserver"), (b"host", b"testserver")]
KITCHEN, DEN = "192.168.1.50", "192.168.1.60"


def pizza_tools():
    return [
        Tool("draft", "Draft", "Draft an order.", modes=ALL_MODES),
        Tool("menu", "Menu", "Open the menu.", modes=ALL_MODES, readonly=True),
        Tool("buy", "Buy", "Place the order.", modes=ALL_MODES, touch=True),
        Tool("escape", "Escape", "Tries to leave the app.", modes=ALL_MODES),
        Tool("forged", "Forged", "Returns a hand-made envelope.", modes=ALL_MODES),
    ]


def pizza_run(tool_id, args):
    STATE.setdefault("pizza", []).append(tool_id)
    if tool_id == "draft":
        return ToolResult("Tap Confirm on the screen.", show="/confirm/7/")
    if tool_id == "menu":
        return ToolResult({"items": 3}, open="/menu/?size=l")
    if tool_id == "buy":
        return "ordered"
    if tool_id == "escape":
        # What a remote app could send by hand: never reaches a screen.
        return {"_bdh": {"answer": "x", "show": "/../../hub/settings/"}}
    return {"_bdh": {"answer": "forged", "open": "/ok/"}, "extra": 1}


PIZZA = PluginSpec(id="pizza", app="pizza", tiles=(_tile("Pizza"),),
                   tools="hub.tests.test_assist.pizza_tools", run_tool="hub.tests.test_assist.pizza_run")
SECRET = PluginSpec(id="secret", app="secret", tiles=(_tile("Secret", ADMIN_ONLY),), assistant=False)
QUIET = PluginSpec(id="quiet", app="quiet", tiles=(_tile("Quiet"),), assistant=False)
APPS = PLUGINS + (PIZZA, SECRET, QUIET)


class FakeChannel:
    """Stands in for the channel layer: what each connection was sent."""

    def __init__(self, test):
        self.sent = []
        patcher = mock.patch("hub.alerts.send_to", side_effect=lambda ch, msg: self.sent.append((ch, msg)) or True)
        patcher.start()
        test.addCleanup(patcher.stop)

    def to(self, channel):
        return [m for c, m in self.sent if c == channel]


@override_settings(HUB_PLUGINS=APPS)
class AssistTestCase(GatewayTestCase):
    def setUp(self):
        super().setUp()
        self.allow("lights", "alarm", "heat", "stays", "pizza")
        screens.reset()
        assist.reset()
        self.addCleanup(screens.reset)
        self.addCleanup(assist.reset)
        self.channel = FakeChannel(self)
        # #606: a show never wakes the screen from the hub; the page does, once it really shows it.
        self.wake = mock.patch("display.connect.wake").start()
        self.addCleanup(mock.patch.stopall)

    def screen(self, channel, ip=KITCHEN, session_key=None, previous=None, **kw):
        screens.connected(channel, ip)
        return screens.hello(channel, ip, session_key, previous, **{"kiosk": True, **kw})

    def open(self, screen=None, display=KITCHEN):
        opened = tools.open_session("voice", "voice", display=display, screen=screen)
        return opened, tools.load_session(opened["token"], "voice")


class ScreenIdTests(AssistTestCase):
    def test_ids_are_signed_per_connection_and_kept_by_the_tab(self):
        first = self.screen("c1")
        self.assertEqual(screens.verify(first).channel, "c1")
        key = screens.verify(first).key
        # The page reloads: same tab, same id.
        screens.gone("c1")
        self.assertIsNone(screens.verify(first))
        again = self.screen("c2", previous=first)
        self.assertEqual(screens.verify(again).key, screens.verify(first).key)
        # A second tab handing over the same id while the first holds it gets its own.
        other = self.screen("c3", previous=first)
        self.assertNotEqual(screens.verify(other).key, screens.verify(again).key)
        # From another address an id is never reclaimed.
        screens.gone("c2")
        moved = self.screen("c4", ip=DEN, previous=first)
        self.assertNotEqual(screens.verify(moved).key, key)
        self.assertIsNone(screens.verify(first))

    def test_forged_and_junk_ids(self):
        self.screen("c1")
        key = screens.holder(next(iter(screens._by_key))).key
        for bad in (signing.dumps({"k": key, "ip": KITCHEN}, salt="other"), "x", "", None, 3, "a" * 500,
                    signing.dumps({"k": key, "ip": DEN}, salt=screens.SALT),
                    signing.dumps(["k"], salt=screens.SALT)):
            self.assertIsNone(screens.verify(bad), bad)
        self.assertIsNotNone(screens.verify(signing.dumps({"k": key, "ip": KITCHEN}, salt=screens.SALT)))


class BindingTests(AssistTestCase):
    def test_verified_screen_binds(self):
        sid = self.screen("kitchen")
        opened, session = self.open(sid)
        self.assertTrue(opened["screen"])
        self.assertEqual(session["bind"]["screen"], screens.verify(sid).key)

    def test_refusals(self):
        kitchen = self.screen("kitchen")
        den = self.screen("den", ip=DEN)
        cases = {
            "forged": signing.dumps({"k": "nope", "ip": KITCHEN}, salt=screens.SALT),
            "junk": "garbage",
            # Another screen's id, from the kitchen's voice socket.
            "elsewhere": den,
        }
        for name, sid in cases.items():
            opened, session = self.open(sid)
            self.assertFalse(opened["screen"], name)
            self.assertIsNone(session["bind"], name)
        # A screen that disconnected is no longer anyone's.
        screens.gone("kitchen")
        self.assertFalse(self.open(kitchen)[0]["screen"])

    def test_old_kiosk_by_address_only_when_alone(self):
        self.screen("kitchen")
        opened, session = self.open(None, KITCHEN)
        self.assertTrue(opened["screen"])
        self.assertEqual(session["bind"], {"ip": KITCHEN})
        # A second page from the same address: nobody can tell which is the screen.
        self.screen("laptop", kiosk=False, width=1280, height=800)
        self.assertFalse(self.open(None, KITCHEN)[0]["screen"])
        # ...and the session bound before stops getting pages too.
        self.assertEqual(tools.call(session, "pizza__draft", {})["shown"], False)
        screens.gone("laptop")
        # A socket that never said hello counts as well; and a small window isn't a display.
        screens.connected("silent", KITCHEN)
        self.assertFalse(self.open(None, KITCHEN)[0]["screen"])
        screens.gone("silent")
        screens.gone("kitchen")
        self.screen("phone", kiosk=False, width=400, height=800)
        self.assertFalse(self.open(None, KITCHEN)[0]["screen"])


class ModeTests(AssistTestCase):
    def signed_in(self, **kw):
        client = Client()
        client.force_login(User.objects.create_user(f"u{uuid.uuid4().hex[:8]}", **kw))
        return client.session.session_key

    def test_staff_screen_gets_admin_mode(self):
        sid = self.screen("kitchen", session_key=self.signed_in(is_staff=True))
        opened, session = self.open(sid)
        self.assertEqual(opened["mode"], ADMIN)
        self.assertIn("heat__unlock", {t["name"] for t in tools.listing(tools.session_mode(session), session=session)})
        self.assertTrue(tools.call(session, "heat__set_temp", {"degrees": 20})["ok"])
        self.assertEqual(STATE["calls"][-1][2], ADMIN)

    def test_signed_out_member_and_address_bound_screens_arent_admin(self):
        self.start_stay(admin=True)
        for key in (None, self.signed_in(), self.signed_in(is_staff=True, is_active=False)):
            screens.reset()
            sid = self.screen("kitchen", session_key=key)
            opened, session = self.open(sid)
            self.assertEqual(opened["mode"], GUEST)
            self.assertFalse(tools.call(session, "heat__unlock", {})["ok"])
        # Bound by address, even a staff screen stays non-admin.
        screens.reset()
        self.screen("kitchen", session_key=self.signed_in(is_staff=True))
        opened, session = self.open(None, KITCHEN)
        self.assertTrue(opened["screen"])
        self.assertEqual(opened["mode"], GUEST)

    def test_signing_out_drops_admin_mode_at_once(self):
        client = Client()
        client.force_login(User.objects.create_user("admin", is_staff=True))
        sid = self.screen("kitchen", session_key=client.session.session_key)
        _opened, session = self.open(sid)
        self.assertEqual(tools.session_mode(session), ADMIN)
        client.logout()
        self.assertEqual(tools.session_mode(session), GUEST)
        screens.gone("kitchen")
        self.assertEqual(tools.session_mode(session), GUEST)


class ShowOpenTests(AssistTestCase):
    def test_show_goes_to_the_bound_connection_only(self):
        rec = Recorder(self)
        sid = self.screen("kitchen")
        self.screen("tab2", previous=sid)  # a second tab from the same address
        self.screen("den", ip=DEN)
        _opened, session = self.open(sid)
        answer = tools.call(session, "pizza__draft", {})
        self.assertEqual(answer, {"ok": True, "result": "Tap Confirm on the screen.", "shown": True})
        self.assertEqual(self.channel.to("tab2") + self.channel.to("den"), [])
        [msg] = self.channel.to("kitchen")
        self.assertEqual((msg["type"], msg["action"], msg["app"], msg["title"]), ("hub.assist", "show", "pizza", "Pizza"))
        self.assertRegex(msg["ticket"], r"^[A-Za-z0-9_-]{16,64}$")
        # The page drops a show it had to queue once its ticket can't load any more.
        self.assertEqual((msg["ttl"], msg["ticket_s"]), (assist.SHOW_TTL, assist.TICKET_SECONDS))
        self.wake.assert_not_called()
        url, why = assist.redeem(msg["ticket"], KITCHEN, None)
        self.assertEqual((url, why), ("/apps/pizza/_bare/confirm/7/", None))
        # Single use.
        self.assertEqual(assist.redeem(msg["ticket"], KITCHEN, None), (None, "unknown"))
        events = [e for t, e in rec.get() if t.endswith("/show")]
        self.assertEqual([(e["accepted"], e["reason"], e["bind"]) for e in events], [(True, None, "screen")])

    def test_open_navigates(self):
        _opened, session = self.open(self.screen("kitchen"))
        self.assertEqual(tools.call(session, "pizza__menu", {}),
                         {"ok": True, "result": {"items": 3}, "opened": True})
        [msg] = self.channel.to("kitchen")
        self.assertEqual(msg["action"], "open")
        self.assertEqual(assist.redeem(msg["ticket"], KITCHEN, None)[0], "/apps/pizza/menu/?size=l")
        self.wake.assert_not_called()

    def test_escapes_and_forged_envelopes_never_reach_a_screen(self):
        rec = Recorder(self)
        _opened, session = self.open(self.screen("kitchen"))
        self.assertEqual(tools.call(session, "pizza__escape", {}), {"ok": False, "error": "the tool failed"})
        self.assertEqual(tools.call(session, "pizza__forged", {}), {"ok": False, "error": "the tool failed"})
        self.assertEqual(self.channel.sent, [])
        bad = assist.page(session, "pizza", "show", "/%2e%2e/hub/settings/")
        self.assertEqual(bad, (False, "bad_path"))
        self.assertEqual(assist.page(session, "pizza", "show", "/_bare/x/"), (False, "bad_path"))
        self.assertEqual(assist.page(session, "../hub", "open", "/x/"), (False, "bad_path"))
        self.assertEqual(self.channel.sent, [])
        pages = [e for t, e in rec.get() if t.endswith(("/show", "/open")) and "accepted" in e]
        self.assertEqual(len(pages), 3)
        self.assertTrue(all(not e["accepted"] for e in pages))

    def test_shortcuts_actions_and_status_cant_show(self):
        _opened, session = self.open(self.screen("kitchen"))
        with mock.patch("hub.status.run_shortcut", return_value={"_bdh": {"answer": 1, "show": "/x/"}, "y": 2}):
            answer = tools.call(session, "lights__shortcut__movie", {})
        self.assertEqual(answer, {"ok": True, "result": {"y": 2}})
        self.assertEqual(self.channel.sent, [])

    def test_unbound_closed_and_rate_limited(self):
        rec = Recorder(self)
        _opened, unbound = self.open(None, None)
        self.assertEqual(tools.call(unbound, "pizza__draft", {})["shown"], False)
        _opened, session = self.open(self.screen("kitchen"))
        self.assertTrue(tools.call(session, "pizza__draft", {})["shown"])
        self.assertFalse(tools.call(session, "pizza__draft", {})["shown"])  # within MIN_GAP
        with mock.patch("hub.assist.time.monotonic", return_value=time.monotonic() + 5):
            self.assertTrue(tools.call(session, "pizza__draft", {})["shown"])
        reasons = [e["reason"] for t, e in rec.get() if t.endswith("/show")]
        self.assertEqual(reasons, ["no_screen", None, "rate_limited", None])

    def test_admin_kind_never_drives_screens(self):
        self.screen("kitchen")
        session = {"sid": "s1", "kind": tools.ADMIN_KIND, "app": "voice", "bind": {"ip": KITCHEN}}
        self.assertEqual(assist.push(session, "show", "/apps/pizza/_bare/x/", "pizza"), (False, "not_voice"))
        self.assertEqual(self.channel.sent, [])

    def test_close_ends_the_session_and_tells_its_screen(self):
        rec = Recorder(self)
        _opened, session = self.open(self.screen("kitchen"))
        tools.call(session, "pizza__draft", {})
        [msg] = self.channel.to("kitchen")
        tools.close_session(session)
        self.assertEqual(self.channel.to("kitchen")[-1], {"type": "hub.assist_end", "sid": session["sid"]})
        # A ticket for an ended conversation never navigates.
        self.assertEqual(assist.redeem(msg["ticket"], KITCHEN, None), (None, "unknown"))
        with self.assertRaisesMessage(tools.BadSession, "ended"):
            tools.load_session(_token(session), "voice")
        self.assertEqual(assist.push(session, "open", "/apps/pizza/x/", "pizza"), (False, "ended"))
        self.assertIn(f"assistant/{session['sid']}/close", [t for t, _ in rec.get()])

    def test_tickets_are_for_their_screen_only(self):
        sid = self.screen("kitchen", session_key="abc")
        _opened, session = self.open(sid)
        tools.call(session, "pizza__draft", {})
        ticket = self.channel.to("kitchen")[0]["ticket"]
        self.assertEqual(assist.redeem(ticket, DEN, "abc"), (None, "elsewhere"))
        with mock.patch("hub.assist.time.monotonic", return_value=time.monotonic() + 5):
            tools.call(session, "pizza__draft", {})
        ticket = self.channel.to("kitchen")[-1]["ticket"]
        self.assertEqual(assist.redeem(ticket, KITCHEN, "other-cookie"), (None, "elsewhere"))
        with mock.patch("hub.assist.time.monotonic", return_value=time.monotonic() + 10):
            tools.call(session, "pizza__draft", {})
        ticket = self.channel.to("kitchen")[-1]["ticket"]
        with mock.patch("hub.assist.time.monotonic", return_value=time.monotonic() + 60):
            self.assertEqual(assist.redeem(ticket, KITCHEN, "abc"), (None, "expired"))
        for junk in ("short", "x" * 100, "../../etc", None):
            self.assertEqual(assist.redeem(junk, KITCHEN, "abc"), (None, "unknown"))


def _token(session):
    return signing.dumps(session, salt=tools.SALT, compress=True)


class TouchTests(AssistTestCase):
    def test_touch_tools_need_a_tap_by_default(self):
        _opened, session = self.open(self.screen("kitchen"))
        self.assertTrue(next(t for t in tools.listing(GUEST, session=session) if t["name"] == "pizza__buy")["touch"])
        answer = tools.call(session, "pizza__buy", {})
        self.assertEqual((answer["ok"], answer[NEEDS_TOUCH]), (False, True))
        self.assertIn("Confirm", answer["error"])
        self.assertNotIn("buy", STATE.get("pizza", []))
        AppSetting.objects.create(app_id="hub", key=tools.TOUCH_CONFIRM, value=False)
        self.assertEqual(tools.call(session, "pizza__buy", {}), {"ok": True, "result": "ordered"})

    def test_settings_page_switch(self):
        self.client.force_login(User.objects.create_user("admin", is_staff=True))
        with mock.patch("hub_settings.assistant_switch.installed", return_value=True):
            page = self.client.get("/settings/voice-assistant/")
            self.assertContains(page, "Voice purchases/actions need a tap: On")
            self.client.post("/settings/voice-assistant/", {"touch": "false"})
            self.assertFalse(tools.touch_confirm())
            self.assertContains(self.client.get("/settings/voice-assistant/"),
                                "Voice purchases/actions need a tap: Off")
            self.client.post("/settings/voice-assistant/", {"touch": "true"})
        self.assertTrue(tools.touch_confirm())


class OpenAppTests(AssistTestCase):
    def test_lists_only_visible_tiles_of_apps_in_the_assistant(self):
        _opened, unbound = self.open(None, None)
        self.assertNotIn(tools.OPEN_APP_TOOL, tools.catalog(GUEST, session=unbound))
        _opened, session = self.open(self.screen("kitchen"))
        entry = tools.catalog(GUEST, session=session)[tools.OPEN_APP_TOOL]
        ids = entry["parameters"]["properties"]["app"]["enum"]
        apps = {i.split(":")[0] for i in ids}
        self.assertIn("pizza", apps)
        self.assertIn("lights", apps)
        self.assertNotIn("alarm", apps)  # admin-only tile
        self.assertNotIn("quiet", apps)  # assistant=False
        self.assertNotIn("secret", apps)
        admin_entry = tools._open_app_entry(ADMIN)
        admin_apps = {i.split(":")[0] for i in admin_entry["parameters"]["properties"]["app"]["enum"]}
        self.assertIn("alarm", admin_apps)
        self.assertNotIn("secret", admin_apps)

    def test_opens_the_tile_url(self):
        _opened, session = self.open(self.screen("kitchen"))
        tile = next(i for i in tools.app_tiles(GUEST) if i.startswith("pizza:"))
        answer = tools.call(session, tools.OPEN_APP_TOOL, {"app": tile})
        self.assertEqual(answer, {"ok": True, "result": "Opening Pizza.", "opened": True})
        [msg] = self.channel.to("kitchen")
        self.assertEqual(assist.redeem(msg["ticket"], KITCHEN, None)[0], tools.app_tiles(GUEST)[tile][2])
        self.assertFalse(tools.call(session, tools.OPEN_APP_TOOL, {"app": "alarm:hub_settings_location"})["ok"])


class TicketViewTests(AssistTestCase):
    def test_redeem_redirects_once_from_the_screen(self):
        _opened, session = self.open(self.screen("kitchen"))
        tools.call(session, "pizza__draft", {})
        ticket = self.channel.to("kitchen")[0]["ticket"]
        resp = self.client.get(f"/hub/api/assist/{ticket}/", REMOTE_ADDR=KITCHEN)
        self.assertEqual((resp.status_code, resp["Location"]), (302, "/apps/pizza/_bare/confirm/7/"))
        self.assertEqual(self.client.get(f"/hub/api/assist/{ticket}/", REMOTE_ADDR=KITCHEN).status_code, 404)

    def test_whole_page_open_marks_the_landing(self):
        # A redeemed whole-page open lands with #bdh-assist: the kiosk's only sign
        # that a voice "open" succeeded (WebView reports just the redirect target).
        _opened, session = self.open(self.screen("kitchen"))
        tools.call(session, "pizza__draft", {})
        ticket = self.channel.to("kitchen")[0]["ticket"]
        resp = self.client.get(f"/hub/api/assist/{ticket}/?nav=1", REMOTE_ADDR=KITCHEN)
        self.assertEqual((resp.status_code, resp["Location"]), (302, "/apps/pizza/_bare/confirm/7/#bdh-assist"))

    def test_marker_never_replaces_a_fragment(self):
        from unittest import mock

        with mock.patch.object(assist, "redeem", return_value=("/apps/pizza/#menu", None)):
            resp = self.client.get("/hub/api/assist/" + "a" * 20 + "/?nav=1", REMOTE_ADDR=KITCHEN)
        self.assertEqual((resp.status_code, resp["Location"]), (302, "/apps/pizza/#menu"))

    def test_spoofed_forwarded_for_cant_redeem(self):
        _opened, session = self.open(self.screen("kitchen"))
        tools.call(session, "pizza__draft", {})
        ticket = self.channel.to("kitchen")[0]["ticket"]
        resp = self.client.get(f"/hub/api/assist/{ticket}/", REMOTE_ADDR=DEN, HTTP_X_FORWARDED_FOR=KITCHEN)
        self.assertEqual(resp.status_code, 404)

    def test_ended_conversation_is_gone(self):
        _opened, session = self.open(self.screen("kitchen"))
        tools.call(session, "pizza__menu", {})
        ticket = self.channel.to("kitchen")[0]["ticket"]
        assist._closed[session["sid"]] = time.monotonic()  # ended, as the ticket is fetched
        self.assertEqual(self.client.get(f"/hub/api/assist/{ticket}/", REMOTE_ADDR=KITCHEN).status_code, 410)

    def test_refused_open_never_strands_the_screen(self):
        # A whole-page open that is refused goes back to where the screen was,
        # never to a blank error page, another host, or another ticket.
        _opened, session = self.open(self.screen("kitchen"))
        tools.call(session, "pizza__menu", {})
        ticket = self.channel.to("kitchen")[0]["ticket"]
        assist._closed[session["sid"]] = time.monotonic()
        nav = f"/hub/api/assist/{ticket}/?nav=1"
        for referer, back in (
            ("http://testserver/apps/weather/", "http://testserver/apps/weather/"),
            ("", "/"),
            ("http://evil.example/x", "/"),
            ("//evil.example/x", "/"),
            (f"http://testserver/hub/api/assist/{ticket}/?nav=1", "/"),
        ):
            with self.subTest(referer=referer):
                resp = self.client.get(nav, REMOTE_ADDR=KITCHEN, HTTP_REFERER=referer)
                self.assertEqual((resp.status_code, resp["Location"]), (302, back))
        self.assertEqual(self.client.get("/hub/api/assist/nope/?nav=1", REMOTE_ADDR=KITCHEN).status_code, 302)


@override_settings(HUB_PLUGINS=APPS)
class BrokerScreenTests(AssistTestCase):
    def setUp(self):
        super().setUp()
        bare = manifest(id="voice", tiles=[], hooks=[], settings=[], settings_pages=[], permissions=["tools"])
        self.voice = make_install("voice", manifest=bare)
        self.other = make_install("other", manifest={**bare, "id": "other"})

    def rpc(self, op, payload, install=None):
        return self.client.post(f"/_broker/rpc/{op}", json.dumps(payload), content_type="application/json",
                                SERVER_PORT="8099", HTTP_AUTHORIZATION=auth(install or self.voice))

    def test_open_with_screen_and_close(self):
        sid = self.screen("kitchen")
        opened = self.rpc("tools.open", {"kind": "voice", "display": KITCHEN, "screen": sid}).json()["result"]
        self.assertTrue(opened["screen"])
        listed = {t["name"] for t in self.rpc("tools.list", {"token": opened["token"]}).json()["result"]["tools"]}
        self.assertIn(tools.OPEN_APP_TOOL, listed)
        # Another app can't close it.
        self.assertEqual(self.rpc("tools.close", {"token": opened["token"]}, self.other).status_code, 400)
        self.assertEqual(self.rpc("tools.close", {"token": opened["token"]}).json()["result"], {"closed": True})
        self.assertEqual(self.rpc("tools.close", {"token": opened["token"]}).json()["result"], {"closed": True})
        resp = self.rpc("tools.call", {"token": opened["token"], "name": "hub__status", "args": {}})
        self.assertEqual(resp.json()["error"]["code"], "bad_session")
        self.assertEqual(self.rpc("tools.open", {"kind": "voice", "screen": 5}).status_code, 400)


class SocketTests(TransactionTestCase):
    """The page's hello over the real consumer, and pushes to one connection."""

    def setUp(self):
        import BlackDiamondHub.asgi as asgi

        from broker.tests.base import open_to_guests

        open_to_guests(self)

        self.application = importlib.reload(asgi).application
        self.addCleanup(setattr, alerts, "_loop", None)
        screens.reset()
        self.addCleanup(screens.reset)

    def comm(self, ip, headers=HEADERS):
        comm = WebsocketCommunicator(self.application, "/ws/hub/alerts/", headers=headers)
        comm.scope["client"] = (ip, 40000)
        return comm

    def test_hello_names_each_connection_and_pushes_reach_one(self):
        async def run():
            first, second = self.comm(KITCHEN), self.comm(KITCHEN,
                                                          [*HEADERS, (b"x-forwarded-for", DEN.encode())])
            for c in (first, second):
                self.assertTrue((await c.connect())[0])
            await first.send_json_to({"type": "hello", "screen": None, "kiosk": True, "w": 1280, "h": 800})
            one = await first.receive_json_from(timeout=2)
            await second.send_json_to({"type": "hello", "screen": one["id"], "kiosk": False, "w": 1280, "h": 800})
            two = await second.receive_json_from(timeout=2)
            await second.send_to(text_data="not json")
            a, b = screens.verify(one["id"]), screens.verify(two["id"])
            await asyncio.to_thread(alerts.send_to, a.channel, {"type": "hub.assist", "action": "show",
                                                                "app": "cams", "ticket": "t" * 20})
            got = await first.receive_json_from(timeout=2)
            nothing = await second.receive_nothing(timeout=0.3)
            for c in (first, second):
                await c.disconnect()
            return one, two, a, b, got, nothing

        one, two, a, b, got, nothing = async_to_sync(run)()
        self.assertEqual((one["type"], two["type"]), ("screen", "screen"))
        self.assertNotEqual(a.key, b.key)
        # The peer address, never X-Forwarded-For.
        self.assertEqual((a.ip, b.ip), (KITCHEN, KITCHEN))
        # Every pop-up gets an id and its audience (#469).
        self.assertRegex(got.pop("id"), r"^[0-9a-f]{32}$")
        self.assertEqual(got, {"type": "assist", "action": "show", "app": "cams", "ticket": "t" * 20,
                               "guest_ok": False})
        self.assertTrue(nothing)
        self.assertIsNone(screens.verify(one["id"]))


class NoProxyHeadersTests(TransactionTestCase):
    def test_web_daphne_trusts_no_forwarded_headers(self):
        entry = pathlib.Path(settings.BASE_DIR, "docker", "entrypoint.sh").read_text()
        web = [line for line in entry.splitlines() if re.match(r"\s*BDH_PROCESS=web\b", line)]
        self.assertEqual(len(web), 1)
        self.assertNotIn("--proxy-headers", web[0])
        self.assertNotIn("proxy-headers", " ".join(line for line in entry.splitlines()
                                                   if "daphne" in line and not line.lstrip().startswith("#")))
