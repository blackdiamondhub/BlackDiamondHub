"""Household preferences through the assistant (hub_settings.prefs + hub.tools).

The rule under test: preferences reach only an ADMIN-mode voice session at a
screen (an admin signed in there), only while switched on; never guests
(with or without a stay), MCP or sessionless callers, never an app without ``prefs.read``
or outside the assistant's apps, never the audit stream.
"""
import json
import uuid
from unittest import mock

from django.contrib.auth.models import User
from django.test import Client, override_settings

from broker.tests.base import auth, make_install, manifest
from hub import screens, tools
from hub.plugins import ALL_MODES, GUEST, ADMIN, PluginSpec
from hub.tests.test_assist import APPS, KITCHEN, AssistTestCase
from hub.tests.test_tools import STATE, Recorder, _tile
from hub_settings import prefs
from hub_settings.models import Preference
from broker.tests.base import save_all

PREF_TOOLS = set(prefs.TOOLS)
NUTS = "Nut allergy (Stefan)"


def menu_tools():
    from bdh_sdk.tools import Tool

    return [Tool("suggest", "Suggest", "Suggest a pizza.", modes=ALL_MODES, readonly=True)]


def menu_run(tool_id, args, mode=None, prefs=None):
    STATE.setdefault("menu", []).append(prefs)
    return {"pizza": "margherita", "because": [p["text"] for p in prefs or ()]}


def old_run(tool_id, args, mode=None):
    STATE.setdefault("old", []).append(tool_id)
    return "ok"


MENU = PluginSpec(id="menu", app="menu", tiles=(_tile("Menu"),),
                  tools="hub.tests.test_prefs.menu_tools", run_tool="hub.tests.test_prefs.menu_run")
OLD = PluginSpec(id="old", app="old", tiles=(_tile("Old"),),
                 tools="hub.tests.test_prefs.menu_tools", run_tool="hub.tests.test_prefs.old_run")
PREF_APPS = APPS + (MENU, OLD)


@override_settings(HUB_PLUGINS=PREF_APPS)
class PrefsTestCase(AssistTestCase):
    def setUp(self):
        super().setUp()
        prefs.reset()
        self.addCleanup(prefs.reset)
        self.allow("lights", "heat", "stays", "pizza", "menu", "old")
        # The apps' grants live on their installs, as for a container app.
        self.menu = make_install("menu", manifest={**manifest(id="menu"), "permissions": ["prefs.read"]})
        make_install("old", manifest={**manifest(id="old"), "permissions": ["prefs.read"]})
        prefs.set_enabled(True)
        self.nuts = prefs.add(NUTS, "diet", "settings:stefan")
        prefs.add("No olives on pizza", "likes", "settings:stefan")
        self.client_admin = None

    def signed_in(self, is_staff=True, **kw):
        client = Client()
        client.force_login(User.objects.create_user(f"u{uuid.uuid4().hex[:8]}", is_staff=is_staff, **kw))
        self.client_admin = client
        return client.session.session_key

    def admin_session(self):
        _opened, session = self.open(self.screen("kitchen", session_key=self.signed_in()))
        self.assertEqual(tools.session_mode(session), ADMIN)
        return session

    def names(self, session):
        return {t["name"] for t in tools.listing(tools.session_mode(session), session=session)}

    def events_text(self, rec):
        return json.dumps([d for _t, d in rec.get()], default=str)


class GateTests(PrefsTestCase):
    def test_admin_voice_session_at_a_screen_gets_the_tools(self):
        session = self.admin_session()
        self.assertTrue(PREF_TOOLS <= self.names(session))
        answer = tools.call(session, prefs.READ_TOOL, {})
        self.assertTrue(answer["ok"], answer)
        got = answer["result"]
        self.assertEqual(got["preferences_note"], prefs.NOTE)
        self.assertEqual([p["text"] for p in got["household_preferences"]], [NUTS, "No olives on pizza"])
        self.assertEqual(got["household_preferences"][0]["id"], self.nuts.pk)

    def test_guest_and_unbound_sessions_get_nothing(self):
        cases = {
            # (a stay on?, the screen's login, bind by the screen's id?)
            "guest": (True, None, True),
            "guest, member signed in": (True, "member", True),
            "guest between stays": (False, None, True),
            "inactive staff": (False, "inactive", True),
            "staff screen bound by address": (False, "staff", False),
            "no screen": (False, None, None),
        }
        for name, (stay, login, by_id) in cases.items():
            screens.reset()
            self.start_stay() if stay else self.end_stay()
            key = {None: None, "member": lambda: self.signed_in(is_staff=False),
                   "inactive": lambda: self.signed_in(is_active=False), "staff": self.signed_in}[login]
            key = key() if key else None
            sid = self.screen("kitchen", session_key=key) if by_id is not None else None
            session = self.open(sid if by_id else None, KITCHEN if by_id is not None else "10.9.9.9")[1]
            mode = tools.session_mode(session)
            self.assertNotEqual(mode, ADMIN, name)
            self.assertFalse(PREF_TOOLS & self.names(session), name)
            for tool in prefs.TOOLS:
                self.assertFalse(tools.call(session, tool, {"text": "x", "kind": "diet", "id": 1})["ok"], name)
            self.assertTrue(tools.call(session, "menu__suggest", {})["ok"], name)
            self.assertIsNone(prefs.for_app(session, mode, "menu"), name)
        self.assertEqual(STATE["menu"], [None] * len(cases))
        self.assertEqual(Preference.objects.count(), 2)

    def test_mcp_admin_kind_and_sessionless_listing_get_nothing(self):
        session = {"sid": "mcp1", "kind": tools.ADMIN_KIND, "app": "mcp", "bind": None}
        self.assertEqual(tools.session_mode(session), ADMIN)
        self.assertFalse(PREF_TOOLS & set(tools.catalog(ADMIN, session=session)))
        self.assertFalse(PREF_TOOLS & set(tools.catalog(ADMIN)))
        self.assertIsNone(prefs.for_app(session, ADMIN, "menu"))
        tools.call(session, "menu__suggest", {})
        self.assertEqual(STATE["menu"], [None])
        # The staff tool listing page has no session either.
        self.client.force_login(User.objects.create_user("admin", is_staff=True))
        listed = {t["name"] for t in self.client.get("/hub/api/tools/").json()["tools"]}
        self.assertIn("menu__suggest", listed)
        self.assertFalse(PREF_TOOLS & listed)

    def test_switched_off(self):
        prefs.set_enabled(False)
        session = self.admin_session()
        self.assertFalse(PREF_TOOLS & self.names(session))
        self.assertFalse(tools.call(session, prefs.READ_TOOL, {})["ok"])
        tools.call(session, "menu__suggest", {})
        self.assertEqual(STATE["menu"], [None])
        # Entries are kept, but nothing new can be added while off.
        self.assertEqual(prefs.count(), 2)
        with self.assertRaises(prefs.Invalid):
            prefs.add("Likes anchovies", "likes", "settings:x")
        with self.assertRaises(prefs.Invalid):
            prefs.edit(self.nuts.pk, "Peanut allergy", "diet")
        self.assertEqual(prefs.forget(self.nuts.pk), NUTS)


class PushTests(PrefsTestCase):
    def test_app_with_the_grant_gets_them_in_admin_sessions(self):
        session = self.admin_session()
        answer = tools.call(session, "menu__suggest", {})
        self.assertTrue(answer["ok"])
        [pushed] = STATE["menu"]
        self.assertEqual(pushed, [{"text": NUTS, "kind": "diet"}, {"text": "No olives on pizza", "kind": "likes"}])

    def test_no_grant_not_chosen_or_old_hook_gets_nothing(self):
        session = self.admin_session()
        # Requested but not approved.
        self.menu.granted_permissions = []
        save_all(self.menu)
        tools.call(session, "menu__suggest", {})
        self.menu.granted_permissions = ["prefs.read"]
        save_all(self.menu)
        # Not one of the assistant's apps: no tools at all, nothing pushed.
        self.allow("menu")
        self.assertIsNone(prefs.for_app(session, ADMIN, "old"))
        self.allow("lights", "heat", "stays", "pizza", "menu", "old")
        # An app whose hook doesn't take ``prefs`` still works.
        self.assertTrue(tools.call(session, "old__suggest", {})["ok"])
        self.assertEqual(STATE["old"], ["suggest"])
        self.assertEqual(STATE["menu"], [None])
        # An in-process app has no install, so no grant.
        self.assertIsNone(prefs.for_app(session, ADMIN, "pizza"))
        # And with no entries there's nothing to push.
        prefs.delete_all()
        tools.call(session, "menu__suggest", {})
        self.assertEqual(STATE["menu"], [None, None])

    def test_remote_app_gets_them_over_the_wire_only_when_released(self):
        from broker import remote

        calls = []

        def hook(app_id, name, timeout=None, **args):
            calls.append(args)
            return {"ok": 1}

        run = remote.hook("remote:menu:run_tool")
        with mock.patch("broker.remote.call_hook", side_effect=hook):
            run("suggest", {}, mode=GUEST)
            run("suggest", {}, mode=ADMIN, prefs=[{"text": NUTS, "kind": "diet"}])
        self.assertIsNone(calls[0]["prefs"])
        self.assertEqual(calls[1]["prefs"], [{"text": NUTS, "kind": "diet"}])


class VoiceWriteTests(PrefsTestCase):
    def test_remember_and_forget(self):
        session = self.admin_session()
        user = User.objects.get(pk=self.client_admin.session["_auth_user_id"])
        answer = tools.call(session, prefs.REMEMBER_TOOL, {"text": "  Hates   mushrooms ", "kind": "likes"})
        self.assertTrue(answer["ok"], answer)
        pref = Preference.objects.get(pk=answer["result"]["saved"]["id"])
        self.assertEqual(pref.text, "Hates mushrooms")
        self.assertEqual(pref.scope, "household")
        self.assertEqual(pref.source, f"voice:{user.get_username()}@{session['bind']['screen']}")
        bad = tools.call(session, prefs.REMEMBER_TOOL, {"text": "see https://evil.example", "kind": "general"})
        self.assertFalse(bad["ok"])
        self.assertIn("Links", bad["error"])
        gone = tools.call(session, prefs.FORGET_TOOL, {"id": pref.pk})
        self.assertEqual(gone["result"]["forgotten"]["text"], "Hates mushrooms")
        self.assertFalse(tools.call(session, prefs.FORGET_TOOL, {"id": pref.pk})["ok"])

    def test_writes_need_confirmation_but_not_touch(self):
        catalog = tools.catalog(ADMIN, session=self.admin_session())
        for name in (prefs.REMEMBER_TOOL, prefs.FORGET_TOOL):
            self.assertTrue(catalog[name]["confirm"])
            self.assertFalse(catalog[name].get("touch"))
        self.assertTrue(catalog[prefs.READ_TOOL]["readonly"])


class DemotionTests(PrefsTestCase):
    def test_signing_out_mid_conversation_ends_a_session_that_had_them(self):
        session = self.admin_session()
        self.assertTrue(tools.call(session, prefs.READ_TOOL, {})["ok"])
        self.client_admin.logout()
        self.assertEqual(tools.session_mode(session), GUEST)
        with self.assertRaises(tools.BadSession):
            tools.call(session, "hub__status", {})
        with self.assertRaises(tools.BadSession):
            tools.load_session(self.token, "voice")

    def test_switching_off_mid_conversation_ends_it_too(self):
        session = self.admin_session()
        tools.call(session, "menu__suggest", {})
        prefs.set_enabled(False)
        with self.assertRaises(tools.BadSession):
            tools.check_session(session, tools.session_mode(session))

    def test_a_session_that_never_got_them_carries_on(self):
        session = self.admin_session()
        tools.call(session, "hub__status", {})
        self.client_admin.logout()
        self.assertTrue(tools.call(session, "hub__status", {})["ok"])

    def open(self, screen=None, display=KITCHEN):
        opened = tools.open_session("voice", "voice", display=display, screen=screen)
        self.token = opened["token"]
        return opened, tools.load_session(opened["token"], "voice")


@override_settings(HUB_PLUGINS=PREF_APPS)
class BrokerDemotionTests(PrefsTestCase):
    def setUp(self):
        super().setUp()
        bare = manifest(id="voice", tiles=[], hooks=[], settings=[], settings_pages=[], permissions=["tools"])
        self.voice = make_install("voice", manifest=bare)

    def rpc(self, op, payload):
        return self.client.post(f"/_broker/rpc/{op}", json.dumps(payload), content_type="application/json",
                                SERVER_PORT="8099", HTTP_AUTHORIZATION=auth(self.voice))

    def test_bad_session_over_the_broker(self):
        sid = self.screen("kitchen", session_key=self.signed_in())
        token = self.rpc("tools.open", {"kind": "voice", "display": KITCHEN, "screen": sid}).json()["result"]["token"]
        listed = {t["name"] for t in self.rpc("tools.list", {"token": token}).json()["result"]["tools"]}
        self.assertTrue(PREF_TOOLS <= listed)
        resp = self.rpc("tools.call", {"token": token, "name": prefs.READ_TOOL, "args": {}})
        self.assertEqual(resp.json()["result"]["result"]["household_preferences"][0]["text"], NUTS)
        self.client_admin.logout()
        for op, payload in (("tools.list", {"token": token}),
                            ("tools.call", {"token": token, "name": "hub__status", "args": {}})):
            resp = self.rpc(op, payload)
            self.assertEqual(resp.status_code, 400, op)
            self.assertEqual(resp.json()["error"]["code"], "bad_session", op)


class AuditTests(PrefsTestCase):
    def test_admin_session_events_never_carry_preference_text(self):
        rec = Recorder(self)
        session = self.admin_session()
        tools.call(session, prefs.READ_TOOL, {})
        tools.call(session, prefs.REMEMBER_TOOL, {"text": "Allergic to shellfish", "kind": "diet"})
        tools.call(session, "menu__suggest", {})
        pref = Preference.objects.get(text="Allergic to shellfish")
        tools.call(session, prefs.FORGET_TOOL, {"id": pref.pk})
        tools.call(session, prefs.REMEMBER_TOOL, {"text": "x" * 200, "kind": "diet"})
        text = self.events_text(rec)
        for secret in (NUTS, "olives", "shellfish", "x" * 50):
            self.assertNotIn(secret, text)
        calls = [d for t, d in rec.get() if t.endswith("/call")]
        self.assertEqual([c["tool"] for c in calls],
                         [prefs.READ_TOOL, prefs.REMEMBER_TOOL, "menu__suggest", prefs.FORGET_TOOL,
                          prefs.REMEMBER_TOOL])
        self.assertEqual(calls[0]["result"], prefs.WITHHELD)
        self.assertEqual(calls[1]["args"], {"kind": "diet"})
        self.assertEqual(calls[2]["result"], prefs.WITHHELD)
        self.assertEqual(calls[3]["args"], {"id": pref.pk})

    def test_other_sessions_keep_their_full_audit(self):
        rec = Recorder(self)
        _opened, session = self.open(self.screen("kitchen"))
        tools.call(session, "heat__get_temp", {"room": "loft"})
        [call] = [d for t, d in rec.get() if t.endswith("/call")]
        self.assertIn("loft", call["result"])

    def test_the_demotion_event_says_why_without_details(self):
        rec = Recorder(self)
        session = self.admin_session()
        tools.call(session, prefs.READ_TOOL, {})
        self.client_admin.logout()
        with self.assertRaises(tools.BadSession):
            tools.call(session, "heat__get_temp", {"room": "loft"})
        last = [d for t, d in rec.get() if t.endswith("/call")][-1]
        self.assertEqual((last["ok"], last["error"], last["args"]), (False, "session ended: preferences withdrawn", None))
        self.assertIn(f"assistant/{session['sid']}/close", [t for t, _ in rec.get()])
