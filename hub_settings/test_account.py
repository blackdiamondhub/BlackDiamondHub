"""A connector's cloud sign-in and machines on its Settings page (#592; plan §0.5.2-0.5.3, §1.7-1.8; ux.md
§2-5): the page split, the account card's states, the one-tap challenge flow (consumed once, LAN-only
codes, the deadline, no code anywhere but the app's body), the Listen switches (On checked against the
account's list and the credential revision under the install lock; Off is one operation) and the
Connectors line."""
import json
from html import unescape
import time
from unittest import mock

from bdh_sdk import appliances as ap
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from appliances import bindings, connector_ops, registry
from appliances.models import Appliance, ApplianceProposal, Binding
from appliances.tests.test_m5_registry import feeder_manifest
from broker import remote
from broker.models import AuditEntry
from broker.tests.base import auth, make_install, reset_broker

from . import account, store, vault
from .models import AccountChallenge, AppSetting

PLUGINS = tuple(settings.HUB_PLUGINS)  # smarthq is a container app: its spec comes from the manifest
LAN = {"REMOTE_ADDR": "192.168.1.50", "HTTP_HOST": "192.168.1.179:8000"}
CODE = "482913"
SERIALS = ("AB123456", "CD789012", "EF345678")


class Reply:
    def __init__(self, result, status=200):
        self.status_code, self._result = status, result

    def json(self):
        return {"result": self._result}


class FakeApp:
    """The connector's two hooks, as ``remote.signed_request`` reaches them: the bodies it got (for
    assertions) and the state / result it answers with."""

    def __init__(self, state=None, result=None):
        self.state = state if state is not None else {"state": "needs_mfa", "mfa_stage": "send",
                                                      "challenge": "c-send-1", "purpose": "mfa"}
        self.result = result or {"outcome": "sent"}
        self.calls = []
        self.down = False

    def __call__(self, install, method, path, payload, **kw):
        self.calls.append(dict(payload))
        if self.down:
            raise remote.RemoteError("down")
        if payload["hook"] == "account":
            st = dict(self.state)
            if st.pop("_machines", False):
                st.update(machines=list(SERIALS), machines_cred_rev=payload["cred_rev"])
            return Reply(st)
        return Reply(self.result)

    def taps(self):
        return [c for c in self.calls if c["hook"] == "account_accept"]


LAUNDRY = "laundry/1"


def ge_manifest():
    m = feeder_manifest("smarthq", types=[LAUNDRY])
    m["name"] = "GE SmartHQ"
    m.update(hooks=["account", "account_accept"], account_settings=["email", "password"],
             settings=[{"key": "email", "label": "SmartHQ email", "type": "str"},
                       {"key": "password", "label": "SmartHQ password", "type": "secret"},
                       {"key": "message", "label": "Message", "type": "text", "max_length": 150,
                        "default": "The laundry cycle has completed."},
                       {"key": "show_on_screens", "label": "Show on screens", "type": "bool", "default": True}])
    return m


@override_settings(HUB_PLUGINS=PLUGINS, ALLOWED_HOSTS=["*"])
class Base(TestCase):
    databases = {"default", "history"}  # Listen Off takes the history fence strictly
    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        vault.set_provider(vault.StaticKeyProvider(("k1", b"\x05" * 32)))
        self.addCleanup(vault.set_provider, None)
        store.clear()
        self.addCleanup(store.clear)
        self.install = make_install("smarthq", manifest=ge_manifest())
        registry.record("smarthq", "", self.install.manifest)
        self.admin = get_user_model().objects.create_user("stefan", password="pw", is_staff=True)
        self.client.force_login(self.admin)
        AppSetting.objects.create(app_id="smarthq", key="email", value="s@example.com")
        vault.set_secret("smarthq", "password", "pw-not-shown")
        self.app = FakeApp()
        p = mock.patch.object(remote, "signed_request", self.app)
        p.start()
        self.addCleanup(p.stop)
        self.url = "/settings/app/smarthq/"

    def page(self, **extra):
        resp = self.client.get(self.url, **{**LAN, **extra})
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()

    def tap(self, action, challenge, code=None, **extra):
        data = {"action": action, "challenge": challenge}
        if code is not None:
            data["code"] = code
        return self.client.post(reverse("hub_settings_app_account", args=["smarthq"]), data, **{**LAN, **extra})

    def register(self, serial, name):
        resp = self.client.post(f"/_broker/rpc/appliances.register",
                                json.dumps({"local_id": serial, "type": LAUNDRY, "name": name,
                                            "identity": {"model": "PFQ97HSPV2RS"}}),
                                content_type="application/json", SERVER_PORT="8099",
                                HTTP_AUTHORIZATION=auth(self.install))
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["result"]


class PageTests(Base):
    def test_the_account_and_machines_cards_sit_between_the_sign_in_and_the_other_settings(self):
        html = self.page()
        order = [html.index(s) for s in ('id="hs-email"', 'id="account"', 'id="machines"', "When a cycle is done",
                                          'name="message"')]
        self.assertEqual(order, sorted(order))
        self.assertIn("hub_settings/account.js", html)
        self.assertIn("Tap Send code and GE emails a 6-digit code", html)
        # The card's controls have no names: nothing on it goes out with the page's Save.
        card = html[html.index('id="account"'):html.index('id="machines"')]
        self.assertNotIn(" name=", card)

    def test_not_set_up_has_a_disabled_send_code(self):
        AppSetting.objects.filter(key="email").delete()
        html = self.page()
        self.assertIn("Enter the SmartHQ email and password above and tap Save.", html)
        self.assertRegex(html, r'data-acct=""[^>]*disabled>Send code<')

    def test_signed_in_lists_the_machines_on_the_account(self):
        for serial, name in zip(SERIALS, ("Home Washer Dryer", "BDL Left", "BDL Right")):
            self.register(serial, name)
        connector_ops.connect(ApplianceProposal.objects.get(local_id=SERIALS[0]).pk, self.admin)
        self.register("ZZ999999", "Not on the account")
        self.app.state = {"state": "ok", "email": "s\u2022\u2022\u2022@example.com", "_machines": True}
        html = self.page()
        self.assertIn("Signed in as s\u2022\u2022\u2022@example.com", html)
        self.assertIn('aria-label="Listen to Home Washer Dryer"', html)
        self.assertIn("Washer-dryer \u00b7 PFQ97HSPV2RS", html)
        self.assertEqual(html.count('role="switch" aria-label="Listen to'), 3)
        self.assertNotIn("Not on the account", html)
        self.assertRegex(html, r'aria-label="Listen to Home Washer Dryer"[^>]*checked')

    def test_signed_out_has_no_machine_rows(self):
        self.register(SERIALS[0], "Home Washer Dryer")
        html = self.page()
        self.assertIn("Sign in above to see the machines on this SmartHQ account.", html)
        self.assertNotIn("Listen to Home", html)

    def test_a_list_for_another_credential_revision_is_not_shown(self):
        self.register(SERIALS[0], "Home Washer Dryer")
        self.app.state = {"state": "ok", "machines": list(SERIALS), "machines_cred_rev": "old"}
        self.assertNotIn("Listen to Home", self.page())

    def test_app_not_running(self):
        self.app.down = True
        html = unescape(self.page())
        self.assertIn("Can't check the sign-in", html)
        self.assertIn("Start it in Apps", html)

    def test_a_wall_screen_sees_the_state_but_gets_nothing_to_tap(self):
        from wallscreens.core import SESSION_DEVICE

        s = self.client.session
        s[SESSION_DEVICE] = "wall-1"
        s.save()
        self.enterContext(mock.patch("wallscreens.core.lease_allows", return_value=True))  # a live lease
        html = unescape(self.page())
        self.assertIn("Sign in from a phone or computer: codes aren't entered on a wall screen.", html)
        self.assertNotIn('data-acct="mfa_send"', html)
        self.assertFalse(AccountChallenge.objects.exists())

    def test_off_the_home_network_points_at_the_lan_address(self):
        with mock.patch.dict("os.environ", {"HUB_LAN_URL": "http://192.168.1.179:8000"}):
            html = self.page(REMOTE_ADDR="203.0.113.9", HTTP_HOST="hub.example.org")
        self.assertIn("Codes can only be entered on the home network.", html)
        self.assertIn("<b>192.168.1.179:8000/settings/app/smarthq/</b>", html)
        self.assertNotIn('data-acct="mfa_send"', html)

    def test_poll_answers_json_not_cached(self):
        resp = self.client.get(self.url + "?account=1", **LAN)
        self.assertEqual(resp["Cache-Control"], "private, no-store")
        self.assertEqual(resp.json()["state"], "needs_mfa")

    def test_an_app_without_the_account_hook_keeps_one_card(self):
        from .test_secrets import PLUGINS as VAULTED_PLUGINS

        with override_settings(HUB_PLUGINS=VAULTED_PLUGINS):
            make_install("vaulted")
            html = self.client.get("/settings/app/vaulted/").content.decode()
        self.assertNotIn('id="account"', html)
        self.assertEqual(html.count('class="hst-card"'), 1)


class TapTests(Base):
    def challenge(self):
        self.page()
        return "c-send-1"

    def test_send_code_consumes_the_challenge_once(self):
        c = self.challenge()
        before = time.time()
        resp = self.tap("mfa_send", c)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Cache-Control"], "private, no-store")
        self.assertEqual(resp.json()["outcome"], "sent")
        (body,) = self.app.taps()
        self.assertEqual((body["action"], body["challenge"], body["cred_rev"]),
                         ("mfa_send", c, account.install_cred_rev(self.install)))
        self.assertNotIn("code", body)
        self.assertTrue(before * 1000 < body["deadline"] <= (time.time() + 25) * 1000 + 1)
        # A double tap (or a replay) of the same rendered button does nothing.
        AccountChallenge.objects.all().delete()
        self.app.state = {"state": "needs_mfa", "mfa_stage": "send"}
        self.assertEqual(self.tap("mfa_send", c).json()["outcome"], "stale")
        self.assertEqual(len(self.app.taps()), 1)
        ops = list(AuditEntry.objects.filter(op__startswith="account.").order_by("pk").values_list("op", flat=True))
        self.assertEqual(ops, ["account.mfa_send.attempt", "account.mfa_send.outcome"])

    def test_sign_in_sends_the_normalised_code_only_to_the_app(self):
        self.app.state = {"state": "needs_mfa", "mfa_stage": "code", "challenge": "c-code-1", "purpose": "mfa"}
        self.page()
        self.app.result = {"outcome": "accepted"}
        with self.assertLogs("hub_settings.account", "DEBUG") as logs:
            account.log.debug("marker")
            resp = self.tap("mfa_verify", "c-code-1", code=" 482-913 ")
        self.assertEqual(resp.json()["outcome"], "accepted")
        self.assertEqual(self.app.taps()[0]["code"], CODE)
        self.assertNotIn(CODE, resp.content.decode())
        self.assertNotIn(CODE, "\n".join(logs.output))
        for detail in AuditEntry.objects.values_list("detail", flat=True):
            self.assertNotIn(CODE, detail)
            self.assertNotIn("482-913", detail)
        self.assertEqual(json.loads(AuditEntry.objects.get(op="account.mfa_verify.attempt").detail)["uid"],
                         self.admin.pk)

    def test_off_the_home_network_a_code_is_refused_before_the_challenge_is_touched(self):
        c = self.challenge()
        for extra in ({"REMOTE_ADDR": "203.0.113.9"}, {"HTTP_CF_CONNECTING_IP": "203.0.113.9"},
                      {"HTTP_X_FORWARDED_FOR": "203.0.113.9"}):
            with self.subTest(extra=extra):
                self.assertEqual(self.tap("mfa_send", c, **extra).json()["outcome"], "not_lan")
        self.assertTrue(AccountChallenge.objects.exists())
        self.assertEqual(self.app.taps(), [])

    def test_a_malformed_code_keeps_the_challenge(self):
        self.app.state = {"state": "needs_mfa", "mfa_stage": "code", "challenge": "c-code-1", "purpose": "mfa"}
        self.page()
        for bad in ("12345", "1234567", "12a456", ""):
            self.assertEqual(self.tap("mfa_verify", "c-code-1", code=bad).json()["outcome"], "bad_format")
        self.assertTrue(AccountChallenge.objects.exists())
        self.assertEqual(self.app.taps(), [])

    def test_a_challenge_used_for_another_action_is_stale_and_kept(self):
        c = self.challenge()  # a "send" stage challenge
        for action in ("mfa_verify", "accept"):
            self.assertEqual(self.tap(action, c, code=CODE).json()["outcome"], "stale")
        self.assertTrue(AccountChallenge.objects.exists())
        self.assertEqual(self.app.taps(), [])

    def test_another_session_cannot_use_it(self):
        c = self.challenge()
        other = self.client_class()
        other.force_login(self.admin)
        resp = other.post(reverse("hub_settings_app_account", args=["smarthq"]),
                          {"action": "mfa_send", "challenge": c}, **LAN)
        self.assertEqual(resp.json()["outcome"], "stale")
        self.assertEqual(self.app.taps(), [])

    def test_a_credential_save_after_the_render_makes_it_stale(self):
        c = self.challenge()
        AppSetting.objects.filter(key="email").update(value="new@example.com")  # not through the page
        self.assertEqual(self.tap("mfa_send", c).json()["outcome"], "stale")
        self.assertEqual(self.app.taps(), [])
        self.challenge()
        self.client.post(self.url, {"email": "other@example.com", "message": "x"}, **LAN)  # through the page
        self.assertFalse(AccountChallenge.objects.exists())

    def test_a_wall_screen_and_a_guest_are_refused(self):
        from wallscreens.core import SESSION_DEVICE

        c = self.challenge()
        s = self.client.session
        s[SESSION_DEVICE] = "wall-1"
        s.save()
        self.enterContext(mock.patch("wallscreens.core.lease_allows", return_value=True))  # a live lease
        self.assertEqual(self.tap("mfa_send", c).status_code, 403)
        guest = get_user_model().objects.create_user("guest")
        self.client.force_login(guest)
        self.assertNotEqual(self.tap("mfa_send", c).status_code, 200)
        self.assertEqual(self.app.taps(), [])

    def test_csrf_is_required(self):
        c = self.challenge()
        strict = self.client_class(enforce_csrf_checks=True)
        strict.force_login(self.admin)
        resp = strict.post(reverse("hub_settings_app_account", args=["smarthq"]),
                           {"action": "mfa_send", "challenge": c}, **LAN)
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.app.taps(), [])

    def test_ge_asks_to_wait_the_button_comes_back_at_retry_at(self):
        c = self.challenge()
        later = float(int(time.time()) + 300)  # whole seconds: the button carries them rounded
        self.app.result = {"outcome": "busy", "retry_at": later}
        self.app.state = {"state": "needs_mfa", "mfa_stage": "send", "challenge": "c-send-2", "purpose": "mfa"}
        got = self.tap("mfa_send", c).json()
        self.assertEqual((got["outcome"], got["retry_at"]), ("busy", later))
        self.assertIn("GE asked the hub to wait", got["html"])
        self.assertIn(f'data-until="{int(later)}', got["html"])
        self.assertEqual(len(self.app.taps()), 1)  # never retried by the hub

    def test_an_error_from_the_app_says_nothing_was_sent(self):
        c = self.challenge()
        self.app.result = None
        with mock.patch.object(Reply, "json", side_effect=ValueError("bad")):
            got = self.client.post(reverse("hub_settings_app_account", args=["smarthq"]),
                                   {"action": "mfa_send", "challenge": c}, **LAN)
        self.assertEqual(got.json()["outcome"], "error")
        self.assertEqual(json.loads(AuditEntry.objects.get(op="account.mfa_send.outcome").detail)["outcome"],
                         "error")


class LanTests(TestCase):
    def req(self, **meta):
        from django.test import RequestFactory

        return RequestFactory().get("/", **{**LAN, **meta})

    @override_settings(ALLOWED_HOSTS=["192.168.1.179", "homehub.mi", "hub.example.org"])
    def test_lan_origin(self):
        self.assertTrue(account.lan_origin(self.req()))
        self.assertTrue(account.lan_origin(self.req(HTTP_HOST="homehub.mi:8000")))
        self.assertFalse(account.lan_origin(self.req(REMOTE_ADDR="203.0.113.9")))
        self.assertFalse(account.lan_origin(self.req(HTTP_CF_RAY="x")))
        self.assertFalse(account.lan_origin(self.req(HTTP_FORWARDED="for=1.2.3.4")))
        with mock.patch.dict("os.environ", {"HOST": "https://hub.example.org"}):
            self.assertFalse(account.lan_origin(self.req(HTTP_HOST="hub.example.org")))

    def test_lan_url(self):
        with mock.patch.dict("os.environ", {"HUB_LAN_URL": "http://192.168.1.179:8000/", "HOST": ""}):
            self.assertEqual(account.lan_url("smarthq"), ("http://192.168.1.179:8000/settings/app/smarthq/",
                                                          "192.168.1.179:8000/settings/app/smarthq/"))
        with mock.patch.dict("os.environ", {"HUB_LAN_URL": "", "HOST": "http://192.168.10.216:8000"}):
            self.assertEqual(account.lan_url("smarthq")[1], "192.168.10.216:8000/settings/app/smarthq/")
        with mock.patch.dict("os.environ", {"HUB_LAN_URL": "", "HOST": "https://hub.example.org"}):
            self.assertEqual(account.lan_url("smarthq"), ("", ""))


class CardTests(TestCase):
    def card(self, admin=True, lan=True, outcome=None, configured=True, **state):
        return account.card(ap.AccountState(**state), label="GE SmartHQ", app_id="smarthq", admin=admin, lan=lan,
                            outcome=outcome, configured=configured, now=1000.0)

    def test_states(self):
        c = self.card(state="needs_mfa", mfa_stage="code", resend_at=1042.0)
        self.assertEqual((c["head"], c["code"]["resend_at"], c["code"]["sign"]), ("Code sent", 1042.0, "Sign in"))
        c = self.card(state="needs_mfa", mfa_stage="code", last_error="wrong_code")
        self.assertIn("One more try", c["notes"][0]["text"])
        c = self.card(state="needs_mfa", mfa_stage="send", last_error="expired")
        self.assertEqual((c["button"]["label"], c["text"]), ("Send code again", "The code can't be used any more."))
        c = self.card(state="needs_mfa", mfa_stage="send", last_error="daily_limit", retry_at=5000.0)
        self.assertEqual((c["head"], c["button"]["until"]), ("Too many sign-ins today", 5000.0))
        self.assertTrue(c["button"]["label"].startswith("Send code at "))
        c = self.card(state="needs_mfa", mfa_stage="code", last_error="busy", retry_at=1300.0)
        self.assertEqual((c["head"], c["code"]["until"]), ("GE asked the hub to wait", 1300.0))
        self.assertTrue(c["code"]["sign"].startswith("Sign in at "))
        c = self.card(state="needs_mfa", mfa_stage="send", last_error="too_soon", retry_at=1500.0)
        self.assertIn("a few minutes ago", c["text"])
        c = self.card(state="needs_mfa", mfa_stage="send", mfa_reason="signed_out")
        self.assertEqual((c["head"], c["tone"]), ("Sign in again", "warn"))
        c = self.card(state="ok", email="s\u2022\u2022\u2022@x.com")
        self.assertEqual((c["head"], c["button"], c["code"]), ("Signed in as s\u2022\u2022\u2022@x.com", None, None))
        c = self.card(state="finishing")
        self.assertTrue(c["reload"])
        c = self.card(state="needs_terms", challenge="t", purpose="terms")
        self.assertEqual(c["button"]["action"], "accept")

    def test_not_lan_and_wall(self):
        c = self.card(lan=False, state="needs_mfa", mfa_stage="code")
        self.assertEqual((c["code"], c["lan_off"], c["head"]), (None, True, "Not signed in"))
        c = self.card(admin=False, state="needs_mfa", mfa_stage="send")
        self.assertEqual((c["button"], c["code"]), (None, None))
        self.assertIn("wall screen", c["notes"][-1]["text"])
        # Accept needs no code: it works off the home network.
        c = self.card(lan=False, state="needs_terms", challenge="t", purpose="terms")
        self.assertEqual(c["button"]["action"], "accept")

    def test_a_tap_outcome_adds_its_note_once(self):
        c = self.card(outcome="stale", state="needs_mfa", mfa_stage="send")
        self.assertEqual(c["notes"][0]["text"], "This changed in the meantime. Here's where it is now.")


class MachinesTests(Base):
    def setUp(self):
        super().setUp()
        for serial, name in zip(SERIALS, ("Home Washer Dryer", "BDL Left", "BDL Right")):
            self.register(serial, name)
        self.app.state = {"state": "ok", "email": "s\u2022\u2022\u2022@example.com", "_machines": True}
        self.p = ApplianceProposal.objects.get(local_id=SERIALS[0])

    def switch(self, row, on, **fields):
        return self.client.post(reverse("hub_settings_app_machines", args=["smarthq"]),
                                {"row": row, "on": "1" if on else "0", **fields}, **LAN)

    def on(self, p=None):
        p = p or self.p
        return self.switch(f"p{p.pk}", True, stamp=connector_ops.connect_stamp(p, self.install))

    def test_on_then_off_then_on(self):
        got = self.on().json()
        self.assertEqual(got["outcome"], "ok")
        a = Appliance.objects.get(local_id=SERIALS[0])
        b1 = bindings.active(a)
        self.assertRegex(got["machines"], r'aria-label="Listen to Home Washer Dryer"[^>]*checked')
        self.assertTrue(AuditEntry.objects.filter(op="appliance_bind", detail__contains="listen_on by stefan").exists())
        got = self.switch(f"a{a.pk}", False, gen=str(b1.pk)).json()
        self.assertEqual(got["outcome"], "ok")
        self.assertIsNone(bindings.active(a))
        self.assertTrue(Appliance.objects.filter(pk=a.pk).exists())  # history kept
        p = ApplianceProposal.objects.get(local_id=SERIALS[0])
        self.assertEqual(p.appliance_id, a.pk)
        self.assertTrue(AuditEntry.objects.filter(op="appliance_unbind", detail__contains="listen_off").exists())
        # Straight back on: the same appliance (key), a new binding generation.
        self.assertEqual(self.on(p).json()["outcome"], "ok")
        b2 = bindings.active(Appliance.objects.get(pk=a.pk))
        self.assertNotEqual(b1.pk, b2.pk)
        self.assertEqual(Appliance.objects.filter(local_id=SERIALS[0]).count(), 1)

    def test_off_then_the_connector_registers_again_stays_off(self):
        self.on()
        a = Appliance.objects.get(local_id=SERIALS[0])
        self.switch(f"a{a.pk}", False, gen=str(bindings.active(a).pk))
        self.assertEqual(self.register(SERIALS[0], "Home Washer Dryer"), {"status": "proposed"})
        self.assertIsNone(bindings.active(a))
        self.assertEqual(self.ok_mine(), [])

    def ok_mine(self):
        resp = self.client.post("/_broker/rpc/appliances.mine", "{}", content_type="application/json",
                                SERVER_PORT="8099", HTTP_AUTHORIZATION=auth(self.install))
        return resp.json()["result"]["appliances"]

    def test_off_with_an_old_generation_is_stale(self):
        self.on()
        a = Appliance.objects.get(local_id=SERIALS[0])
        b = bindings.active(a)
        got = self.switch(f"a{a.pk}", False, gen=str(b.pk + 999)).json()
        self.assertEqual(got["outcome"], "stale")
        self.assertIn("This list changed in the meantime.", got["machines"])
        self.assertEqual(bindings.active(a).pk, b.pk)

    def test_on_for_a_machine_no_longer_on_the_account_is_stale(self):
        self.app.state = {"state": "ok", "machines": list(SERIALS[1:]), "machines_cred_rev": "x"}
        with mock.patch.object(account, "install_cred_rev", return_value="x"):
            got = self.on().json()
        self.assertEqual(got["outcome"], "stale")
        self.assertFalse(Appliance.objects.exists())

    def test_on_when_the_app_cannot_say_is_refused(self):
        self.app.down = True
        self.assertEqual(self.on().json()["outcome"], "stale")
        self.assertFalse(Appliance.objects.exists())

    def test_a_credential_save_between_the_list_and_the_bind_is_stale(self):
        real = account.read_state

        def then_saved(request, install):
            got = real(request, install)
            AppSetting.objects.filter(key="email").update(value="new@example.com")
            return got

        with mock.patch.object(account, "read_state", then_saved):
            got = self.on().json()
        self.assertEqual(got["outcome"], "stale")
        self.assertFalse(Appliance.objects.exists())
        self.assertFalse(Binding.objects.exists())

    def test_wall_screens_cannot_switch(self):
        from wallscreens.core import SESSION_DEVICE

        s = self.client.session
        s[SESSION_DEVICE] = "wall-1"
        s.save()
        self.enterContext(mock.patch("wallscreens.core.lease_allows", return_value=True))  # a live lease
        self.assertEqual(self.on().status_code, 403)
        html = self.page()
        self.assertIn("Change these from a phone or computer.", html)
        self.assertRegex(html, r'aria-label="Listen to BDL Left"[^>]*disabled')


class ConnectorsPageTests(Base):
    def test_the_sign_in_line_and_no_found_rows(self):
        for serial, name in zip(SERIALS, ("Home Washer Dryer", "BDL Left", "BDL Right")):
            self.register(serial, name)
        connector_ops.connect(ApplianceProposal.objects.get(local_id=SERIALS[0]).pk, self.admin)
        self.app.state = {"state": "ok", "email": "s\u2022\u2022\u2022@example.com", "_machines": True}
        html = self.client.get(reverse("appliances_connectors"), **LAN).content.decode()
        self.assertIn("Signed in as s\u2022\u2022\u2022@example.com", html)
        self.assertIn("Listening to 1 of 3 machines.", html)
        self.assertIn('href="/settings/app/smarthq/"', html)
        self.assertNotIn("found a laundry machine: BDL Left", html)

    def test_lines(self):
        line = lambda **s: account.connectors_line(self.install, ap.AccountState(**s), "r", "GE SmartHQ")  # noqa: E731
        self.assertEqual(line(state="needs_mfa", mfa_stage="send")["head"], "Not signed in")
        got = line(state="needs_mfa", mfa_stage="send", mfa_reason="signed_out")
        self.assertEqual((got["head"], got["warn"]), ("Sign in again", True))
        self.assertEqual(line(state="bad_credentials")["line"], "GE refused the email or password.")
        self.assertIn("terms accepted", line(state="needs_terms")["line"])
        self.assertEqual(line(state="ok")["line"], "Not listening to any machines yet.")
        self.assertEqual(account.connectors_line(self.install, None, "", "GE SmartHQ")["line"],
                         "The GE SmartHQ app isn't running.")
