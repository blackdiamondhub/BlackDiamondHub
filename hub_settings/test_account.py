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


class BadJson(Reply):
    def json(self):
        raise ValueError("not JSON")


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
        if self.state.get("challenge") == payload.get("challenge"):
            # As the connector: a tap that reached it leaves a new challenge for the next one (plan §1.7.2).
            self.state = {**self.state, "challenge": payload["challenge"] + "+"}
        return Reply(self.result)

    def taps(self):
        return [c for c in self.calls if c["hook"] == "account_accept"]


LAUNDRY = "laundry/1"


def shown(html):
    """The card's HTML as it reads: without the data-lost lines account.js keeps for a redraw it can't make."""
    import re

    return unescape(re.sub(r' data-lost="[^"]*"', "", html))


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

    def connect(self, p):
        """Connect ``p`` as a Listen On does: with the account's current list (review A3)."""
        return connector_ops.connect(p.pk, self.admin,
                                     account_check=(p.local_id, SERIALS, account.install_cred_rev(self.install)))

    def lease(self):
        """This session becomes a leased wall screen (a staff user on a screen)."""
        from wallscreens.core import SESSION_DEVICE

        s = self.client.session
        s[SESSION_DEVICE] = "wall-1"
        s.save()
        self.enterContext(mock.patch("wallscreens.core.lease_allows", return_value=True))  # a live lease

    def unconsumed(self, challenge=None):
        rows = AccountChallenge.objects.filter(consumed_at__isnull=True)
        return (rows.filter(challenge_hash=account._hash(challenge)) if challenge else rows).count()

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
        self.assertIn("Tap Send code and GE emails a 6\u2011digit code", html)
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
        self.connect(ApplianceProposal.objects.get(local_id=SERIALS[0]))
        self.register("ZZ999999", "Not on the account")
        self.app.state = {"state": "ok", "email": "s\u2022\u2022\u2022@example.com", "_machines": True}
        html = self.page()
        self.assertIn("Signed in as s\u2022\u2022\u2022@example.com", html)
        self.assertIn('aria-label="Listen to Home Washer Dryer"', html)
        self.assertIn("Laundry machine \u00b7 PFQ97HSPV2RS", html)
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
        html = self.page()
        self.assertNotIn("Listen to Home", html)
        # Unknown, not empty (review A3): the sign-in line, never "no machines".
        self.assertIn("Sign in above to see the machines on this SmartHQ account.", html)

    def test_a_list_from_a_state_other_than_ok_is_not_shown(self):
        self.register(SERIALS[0], "Home Washer Dryer")
        self.app.state = {"state": "needs_mfa", "mfa_stage": "send", "_machines": True}
        html = self.page()
        self.assertNotIn("Listen to Home", html)
        self.assertIn("Sign in above to see the machines on this SmartHQ account.", html)

    def test_app_not_running(self):
        self.app.down = True
        html = unescape(self.page())
        self.assertIn("Can't check the sign-in", html)
        self.assertIn("Start it in Apps", html)

    def test_a_leased_wall_screen_gets_no_account_data(self):
        # Review A1: a staff user's session on a leased wall screen. The app is never asked, and nothing of
        # the account is drawn: no state, note, challenge, terms link or machine; nothing is cached.
        self.register(SERIALS[0], "Home Washer Dryer")
        self.app.state = {"state": "needs_terms", "challenge": "t1", "purpose": "terms",
                          "email": "s\u2022\u2022\u2022@example.com", "_machines": True}
        self.lease()
        resp = self.client.get(self.url, **LAN)
        html = unescape(resp.content.decode())
        self.assertEqual(self.app.calls, [])
        self.assertEqual(resp["Cache-Control"], "private, no-store")
        self.assertIn("Open this page on a phone or computer to see the sign-in.", html)
        for leak in ("terms", "s\u2022\u2022\u2022", 'data-challenge="t1"', "hst-note", "data-acct=",
                     "Listen to", "Signed in", "Read GE"):
            self.assertNotIn(leak, html.split('id="account"', 1)[1].split("When a cycle is done", 1)[0], leak)
        self.assertFalse(AccountChallenge.objects.exists())
        # Its poll and the Connectors page too.
        self.assertEqual(self.client.get(self.url + "?account=1", **LAN)["Cache-Control"], "private, no-store")
        conn = self.client.get(reverse("appliances_connectors"), **LAN)
        self.assertEqual(conn["Cache-Control"], "private, no-store")
        self.assertNotIn("terms accepted", conn.content.decode())
        self.assertEqual(self.app.calls, [])

    def test_the_settings_and_connectors_pages_are_never_cached(self):
        self.assertEqual(self.client.get(self.url, **LAN)["Cache-Control"], "private, no-store")
        self.assertEqual(self.client.get(reverse("appliances_connectors"), **LAN)["Cache-Control"],
                         "private, no-store")

    def test_the_subtitle_is_the_catalog_description(self):
        with mock.patch("broker.names._catalog_app", lambda app_id, data=None: {
                "description": "Shows a message on the wall screens when a laundry cycle finishes."}):
            html = self.page()
        self.assertIn("<p>Shows a message on the wall screens when a laundry cycle finishes.</p>", html)
        self.assertNotIn("override the server's environment", html)

    def test_off_the_home_network_points_at_the_lan_address(self):
        with mock.patch.dict("os.environ", {"HUB_LAN_URL": "http://192.168.1.179:8000"}):
            html = self.page(REMOTE_ADDR="203.0.113.9", HTTP_HOST="hub.example.org")
        self.assertIn("Codes can only be entered on the home network.", html)
        # In bold, breaking only after a "/" (ux review U4).
        self.assertIn("<b><span>192.168.1.179:8000/</span><wbr><span>settings/</span><wbr><span>app/</span><wbr>"
                      "<span>smarthq/</span><wbr></b>", html)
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
        # A double tap (or a replay) of the same rendered button does nothing, even after a redraw that shows
        # the same challenge again (review A4): the consumed row is never re-armed.
        self.assertEqual(self.unconsumed(c), 0)
        self.app.state = {**self.app.state, "challenge": c}  # a connector still showing it
        self.page()
        self.assertEqual(self.unconsumed(c), 0)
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
        self.assertEqual(self.unconsumed(), 0)

    def test_a_redraw_keeps_the_first_binding_and_expiry(self):
        # Review A4: an ordinary redraw of the same challenge changes nothing about its row.
        c = self.challenge()
        row = AccountChallenge.objects.get()
        later = mock.patch("django.utils.timezone.now",
                           return_value=row.expires_at - account.CHALLENGE_TTL + account.CHALLENGE_TTL / 2)
        with later:
            self.page()
        again = AccountChallenge.objects.get()
        self.assertEqual((again.pk, again.expires_at, again.session_hash, again.user_id, again.consumed_at),
                         (row.pk, row.expires_at, row.session_hash, row.user_id, None))
        self.assertEqual(self.tap("mfa_send", c).json()["outcome"], "sent")

    def test_two_admin_sessions_one_challenge(self):
        # Review A4: the second admin's page shows the same challenge; it stays bound to the first session.
        c = self.challenge()
        other = self.client_class()
        other.force_login(self.admin)
        self.assertEqual(other.get(self.url, **LAN).status_code, 200)
        self.assertEqual(AccountChallenge.objects.count(), 1)
        resp = other.post(reverse("hub_settings_app_account", args=["smarthq"]),
                          {"action": "mfa_send", "challenge": c}, **LAN)
        self.assertEqual(resp.json()["outcome"], "stale")
        self.assertEqual(self.tap("mfa_send", c).json()["outcome"], "sent")
        self.assertEqual(self.tap("mfa_send", c).json()["outcome"], "stale")
        self.assertEqual(len(self.app.taps()), 1)

    def test_a_wall_screen_and_a_guest_are_refused(self):
        c = self.challenge()
        self.lease()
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

    def test_a_bad_answer_from_the_app_may_have_been_sent(self):
        # The app answered, so its hook ran: never "nothing was sent" (review A5).
        got = self.dispatch_fails("mfa_send", BadJson(None))
        self.assertEqual(got["outcome"], "no_answer")
        self.assertIn("GE didn't answer, so the hub can't tell if a code was sent.", shown(got["html"]))
        self.assertNotIn("not sent", unescape(got["html"]))
        self.assertEqual(json.loads(AuditEntry.objects.get(op="account.mfa_send.outcome").detail)["outcome"],
                         "no_answer")

    def dispatch_fails(self, action, failure, code=None):
        """One tap (on a fresh challenge) whose dispatch ``failure`` (an exception, an HTTP status or a reply)
        ends it; the hub's answer."""
        self.n = getattr(self, "n", 0) + 1
        c = f"c-{self.n}"
        stage = "code" if action == "mfa_verify" else "send"
        self.app.state = {"state": "needs_mfa", "mfa_stage": stage, "challenge": c, "purpose": "mfa"}
        self.page()
        real = self.app.__call__

        def fake(install, method, path, payload, **kw):
            if payload["hook"] == "account_accept":
                self.app.calls.append(dict(payload))
                if isinstance(failure, int):
                    return Reply(None, status=failure)
                if isinstance(failure, Reply):
                    return failure
                raise failure
            return real(install, method, path, payload, **kw)

        with mock.patch.object(remote, "signed_request", fake):
            return self.tap(action, c, code=code).json()

    def test_known_not_sent_is_error_and_may_have_been_sent_is_no_answer(self):
        import requests

        sent = remote.RemoteError("supervisor: lost reply")
        sent.sent = True
        held_after = remote.Held("answered by another build")
        held_after.sent = True
        lost = requests.ConnectionError("didn't answer")
        cases = [(remote.RemoteError("no supervisor"), "error"), (remote.Held("not admitted"), "error"),
                 (remote._NotRunning("stopped"), "error"), (403, "error"), (401, "error"), (400, "error"),
                 (sent, "no_answer"), (held_after, "no_answer"), (lost, "no_answer"),
                 (requests.Timeout("slow"), "no_answer"), (500, "no_answer"), (502, "no_answer")]
        for failure, want in cases:
            with self.subTest(failure=failure):
                self.assertEqual(self.dispatch_fails("mfa_send", failure)["outcome"], want)

    def test_error_copy_is_per_button(self):
        got = self.dispatch_fails("mfa_send", remote.RemoteError("no supervisor"))
        self.assertIn("Code not sent: something went wrong on the hub. Try again.", unescape(got["html"]))
        got = self.dispatch_fails("mfa_verify", remote.RemoteError("no supervisor"), code=CODE)
        self.assertIn("Not signed in yet: something went wrong on the hub. Try again with the same code.",
                      unescape(got["html"]))
        got = self.dispatch_fails("mfa_send", requests_timeout())
        self.assertNotIn("something went wrong on the hub", unescape(got["html"]))

    def test_a_lost_answer_redraws_as_no_answer_and_sends_nothing(self):
        # The browser lost the hub's answer to a tap (review A5): its redraw says GE didn't answer.
        resp = self.client.get(self.url + "?account=1&lost=mfa_send", **LAN)
        self.assertIn("GE didn't answer, so the hub can't tell if a code was sent.", shown(resp.json()["html"]))
        self.assertEqual(self.app.taps(), [])
        resp = self.client.get(self.url + "?account=1&lost=bogus", **LAN)
        self.assertNotIn("GE didn't answer", shown(resp.json()["html"]))

    def test_too_many_keeps_its_wait_and_a_lockout_stays_a_lockout(self):
        # Review A9: the tap's too_many retry_at shows on the resend button; GE's own lockout keeps its card.
        self.app.state = {"state": "needs_mfa", "mfa_stage": "code", "challenge": "c-code-1", "purpose": "mfa"}
        self.page()
        later = float(int(time.time()) + 600)
        self.app.result = {"outcome": "too_many", "retry_at": later}
        got = self.tap("mfa_verify", "c-code-1", code=CODE).json()
        html = unescape(got["html"])
        self.assertIn("That code didn't work twice. Send a new one.", html)
        self.assertIn(f'data-until="{int(later)}', got["html"])
        self.assertIn("Send code again at ", html)
        # GE locked the account meanwhile: the card stays the lockout, not the tap's reason.
        self.app.state = {"state": "mfa_locked", "hold_until": later + 600, "challenge": "c-send-9", "purpose": "mfa",
                          "mfa_stage": "send"}
        self.page()
        html = unescape(self.tap("mfa_send", "c-send-9").json()["html"])
        self.assertIn("GE has paused sign-ins", html)
        self.assertNotIn("didn't work twice", html)

    def test_an_uncertain_send_dispatch_is_the_no_code_card_and_a_refusal_is_not(self):
        # Lead ruling (a), through the pinned supervisor dispatch path: a Send code whose dispatch may have reached
        # the app (a timeout, a lost reply after sending) reads "No code to enter yet", with no code box and no
        # automatic resend. A definite refusal before dispatch stays its own case: "Code not sent", nothing sent.
        import requests

        sent = remote.RemoteError("supervisor: lost reply")
        sent.sent = True
        for failure in (requests.Timeout("slow"), sent):
            with self.subTest(failure=type(failure).__name__):
                got = self.dispatch_fails("mfa_send", failure)
                html = shown(got["html"])
                self.assertEqual(got["outcome"], "no_answer")
                self.assertIn("No code to enter yet", html)
                self.assertNotIn('id="sq-code"', html)
                self.assertNotIn("not sent", html)
        got = self.dispatch_fails("mfa_send", remote.RemoteError("no supervisor"))
        html = shown(got["html"])
        self.assertEqual(got["outcome"], "error")
        self.assertIn("Code not sent: something went wrong on the hub. Try again.", html)
        self.assertNotIn("No code to enter yet", html)


class RedrawTests(Base):
    """Review R1: a card never offers a tap the hub would refuse; Refresh gets a new challenge instead."""

    def card(self, html):
        return shown(html).split('id="account"', 1)[1].split('id="machines"', 1)[0]

    def test_a_used_challenge_redraws_as_refresh(self):
        self.page()
        self.tap("mfa_send", "c-send-1")
        self.app.state = {**self.app.state, "challenge": "c-send-1"}  # as if the tap never reached the app
        card = self.card(self.page())
        self.assertIn("data-locked", card)
        self.assertNotIn('data-acct="mfa_send"', card)
        self.assertIn("data-acct-refresh", card)
        self.assertIn(account.USED, card)
        self.assertEqual(self.unconsumed("c-send-1"), 0)  # never re-armed
        # Refresh is a new read; the app's new challenge brings the button back.
        self.app.state = {**self.app.state, "challenge": "c-send-new"}
        card = self.card(self.client.get(self.url + "?account=1", **LAN).json()["html"])
        self.assertNotIn("data-locked", card)
        self.assertRegex(card, r'data-acct="mfa_send" data-ready="Send code"\s*>Send code<')
        self.assertEqual(self.tap("mfa_send", "c-send-new").json()["outcome"], "sent")

    def test_another_sessions_challenge_redraws_as_refresh(self):
        self.page()
        other = self.client_class()
        other.force_login(self.admin)
        card = self.card(other.get(self.url, **LAN).content.decode())
        self.assertIn("data-acct-refresh", card)
        self.assertNotIn('data-acct="mfa_send"', card)
        self.assertEqual(self.tap("mfa_send", "c-send-1").json()["outcome"], "sent")  # still the first session's

    def test_an_expired_code_challenge_locks_the_code_row(self):
        from datetime import timedelta

        from django.utils import timezone

        self.app.state = {"state": "needs_mfa", "mfa_stage": "code", "challenge": "c-code-1", "purpose": "mfa",
                          "resend_at": time.time() + 40}
        self.page()
        AccountChallenge.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        card = self.card(self.page())
        self.assertIn("data-locked", card)
        self.assertIn("data-acct-refresh", card)
        self.assertRegex(card, r'data-acct="mfa_verify"[^>]*disabled>Sign in<')
        self.assertRegex(card, r'data-acct="mfa_send"[^>]*disabled>Send a new code<')
        self.assertNotIn("data-until", card)  # nothing comes back by itself
        self.assertEqual(self.tap("mfa_verify", "c-code-1", code=CODE).json()["outcome"], "stale")
        self.assertEqual(self.app.taps(), [])

    def test_no_answer_names_the_tapped_button_and_keeps_it(self):
        # Review R2: a tap that may have reached GE never reads "not sent"; the button the note names is live.
        import requests

        consent = "GE didn't answer, so the hub can't tell if that went through. Reload this page in a minute; " \
                  "if this card is still here, tap {} again."
        cases = [({"state": "needs_mfa", "mfa_stage": "send", "purpose": "mfa"}, "mfa_send", None,
                  # Lead ruling (a): an uncertain Send code dispatch is the no-code card (ux.md v5.8), its
                  # resend live but never pressed by the hub.
                  account.NO_CODE[1], r'No code to enter yet[\s\S]*data-acct="mfa_send" data-ready="Send a new code"\s*>Send a new code<'),
                 ({"state": "needs_mfa", "mfa_stage": "code", "purpose": "mfa"}, "mfa_verify", CODE,
                  "Not signed in yet: GE didn't answer. Wait a minute, then tap Sign in again with the same code.",
                  r'data-acct="mfa_verify"'),
                 ({"state": "needs_terms", "purpose": "terms"}, "accept", None, consent.format("Accept"),
                  r'data-acct="accept" data-ready="Accept"\s*>Accept<'),
                 ({"state": "needs_consent", "purpose": "consent"}, "accept", None, consent.format("Allow"),
                  r'data-acct="accept" data-ready="Allow"\s*>Allow<')]
        real = self.app.__call__

        def slow(install, method, path, payload, **kw):
            got = real(install, method, path, payload, **kw)  # it reached the app, which moved on
            if payload["hook"] == "account_accept":
                raise requests.Timeout("slow")
            return got

        with mock.patch.object(remote, "signed_request", slow):
            for i, (state, action, code, line, live) in enumerate(cases):
                with self.subTest(action=action, state=state["state"]):
                    self.app.state = {**state, "challenge": f"c-na-{i}"}
                    self.page()
                    got = self.tap(action, f"c-na-{i}", code=code).json()
                    html = shown(got["html"])
                    self.assertEqual(got["outcome"], "no_answer")
                    self.assertIn(line, html)
                    self.assertNotIn("not sent", html)
                    self.assertNotIn("data-locked", html)
                    self.assertRegex(html, live)
        self.assertEqual(len(self.app.taps()), 4)  # never retried

    def test_a_card_carries_its_challenges_expiry(self):
        # Review R1: a wait that outlives the challenge's ten minutes must not re-enable its button; account.js
        # reads the card again at data-expires. The card says when.
        far = float(int(time.time()) + 3 * 3600)
        self.app.state = {"state": "needs_mfa", "mfa_stage": "code", "challenge": "c-code-1", "purpose": "mfa",
                          "last_error": "daily_limit", "retry_at": far}
        html = self.page()
        card = self.card(html)
        row = AccountChallenge.objects.get()
        self.assertIn(f'data-expires="{int(round(row.expires_at.timestamp()))}"', card)
        self.assertLess(row.expires_at.timestamp(), far)
        self.assertIn(f'data-until="{int(far)}"', card)
        lines = json.loads(unescape(html.split('data-lost="', 1)[1].split('"', 1)[0]))
        self.assertEqual(lines["used"], account.USED)
        self.assertEqual(lines["mfa_verify"], account.NO_ANSWER_NOTES["mfa_verify"][1])

    def test_a_lost_sign_in_with_the_app_unreadable_keeps_its_line(self):
        # Review R2: the tap timed out after reaching the app, then the app couldn't be read: the answer still
        # says GE didn't answer (state empty, so account.js keeps the card and the code), and nothing is resent.
        import requests

        self.app.state = {"state": "needs_mfa", "mfa_stage": "code", "challenge": "c-code-1", "purpose": "mfa"}
        self.page()
        real = self.app.__call__

        def lost(install, method, path, payload, **kw):
            got = real(install, method, path, payload, **kw)
            if payload["hook"] == "account_accept":
                self.app.down = True
                raise requests.Timeout("slow")
            return got

        with mock.patch.object(remote, "signed_request", lost):
            got = self.tap("mfa_verify", "c-code-1", code=CODE).json()
        self.assertEqual((got["outcome"], got["state"]), ("no_answer", ""))
        self.assertIn(account.NO_ANSWER_NOTES["mfa_verify"][1], shown(got["html"]))
        self.assertNotIn(CODE, got["html"])
        # The browser's own recovery read, with the app still down, says the same.
        got = self.client.get(self.url + "?account=1&lost=mfa_verify", **LAN).json()
        self.assertEqual(got["state"], "")
        self.assertIn(account.NO_ANSWER_NOTES["mfa_verify"][1], shown(got["html"]))
        self.assertEqual(len(self.app.taps()), 1)

    def test_a_lost_sign_in_with_ges_no_answer_in_the_state_keeps_its_own_note(self):
        # Review round 3: Sign in timed out; the app's state still on the code stage with last_error="no_answer".
        # The answer to that tap names Sign in, never "A code may be on its way".
        import requests

        self.app.state = {"state": "needs_mfa", "mfa_stage": "code", "challenge": "c-code-1", "purpose": "mfa"}
        self.page()
        real = self.app.__call__

        def lost(install, method, path, payload, **kw):
            got = real(install, method, path, payload, **kw)
            if payload["hook"] == "account_accept":
                self.app.state = {**self.app.state, "last_error": "no_answer"}
                raise requests.Timeout("slow")
            return got

        with mock.patch.object(remote, "signed_request", lost):
            got = self.tap("mfa_verify", "c-code-1", code=CODE).json()
        html = self.card(got["html"])
        self.assertEqual((got["outcome"], got["state"]), ("no_answer", "needs_mfa"))
        self.assertIn(account.NO_ANSWER_NOTES["mfa_verify"][1], html)
        self.assertIn("Code sent", html)
        self.assertNotIn(account.MAYBE_SENT[0], html)
        self.assertNotIn(account.NO_ANSWER_NOTES["mfa_send"][1], html)
        # The browser's lost-answer read for that Sign in says the same; a plain read is neutral.
        html = self.card(self.client.get(self.url + "?account=1&lost=mfa_verify", **LAN).json()["html"])
        self.assertIn(account.NO_ANSWER_NOTES["mfa_verify"][1], html)
        self.assertNotIn(account.MAYBE_SENT[0], html)
        html = self.card(self.client.get(self.url + "?account=1", **LAN).json()["html"])
        self.assertIn(account.UNSURE[0], html)
        self.assertNotIn(account.MAYBE_SENT[0], html)
        self.assertEqual(len(self.app.taps()), 1)

    def test_a_resend_told_too_soon_waits_for_its_retry_at(self):
        # Review R4: the card's resend_at is already past when the resend is answered too_soon: the resend
        # waits for the tap's retry_at. A long wait names the time instead of counting down.
        self.app.state = {"state": "needs_mfa", "mfa_stage": "code", "challenge": "c-code-1", "purpose": "mfa",
                          "resend_at": time.time() - 30}
        self.page()
        later = float(int(time.time()) + 420)
        self.app.result = {"outcome": "too_soon", "retry_at": later}
        html = unescape(self.tap("mfa_send", "c-code-1").json()["html"])
        self.assertRegex(html, rf'data-acct="mfa_send"[^>]*data-until="{int(later)}" data-count="Send a new code in" '
                               r'disabled>Send a new code<')
        self.assertIn("You can send another code at", html)
        far = float(int(time.time()) + 6 * 3600)
        self.app.result = {"outcome": "daily_limit", "retry_at": far}
        html = unescape(self.tap("mfa_send", "c-code-1+").json()["html"])
        self.assertRegex(html, rf'data-acct="mfa_send"[^>]*data-until="{int(far)}" disabled>Send a new code at ')
        self.assertIn("at most 3 times a day", html)
        self.assertEqual(len(self.app.taps()), 2)


def requests_timeout():
    import requests

    return requests.Timeout("slow")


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
    def card(self, admin=True, lan=True, outcome=None, configured=True, tapped=None, via=None, **state):
        return account.card(ap.AccountState(**state), label="GE SmartHQ", app_id="smarthq", admin=admin, lan=lan,
                            outcome=outcome, configured=configured, tapped=tapped, via=via, now=1000.0)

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
        self.assertEqual((c["head"], c["spin"], c["reload"], c["button"]), ("Checking the sign-in\u2026", True, True, None))
        self.assertTrue(c["notes"][-1]["after_poll"])  # shown once account.js's polling window ends (A9)
        c = self.card(state="starting")
        self.assertEqual((c["head"], c["text"], c["spin"], c["button"]),
                         ("Checking the sign-in\u2026", "This takes a few seconds.", True, None))
        self.assertTrue(c["reload"])  # bounded: account.js stops polling and offers Reload (review r3 hub 2)
        self.assertTrue(c["notes"][-1]["after_poll"])
        c = self.card(state="needs_terms", challenge="t", purpose="terms")
        self.assertEqual(c["button"]["action"], "accept")

    def test_finishing_claims_a_code_only_after_this_pages_sign_in(self):
        # Review r3 hub 2: an Accept or Allow hop (or a read that can't tell) finishes with neutral copy.
        for kw in ({"tapped": "mfa_verify"}, {"via": "mfa_verify"}):
            c = self.card(state="finishing", **kw)
            self.assertEqual(c["after"]["head"], "Code sent")
            self.assertIn("GE took the code", c["notes"][-1]["text"])
        for kw in ({}, {"tapped": "accept"}, {"via": "accept"}, {"via": "mfa_send"}):
            with self.subTest(**kw):
                c = self.card(state="finishing", **kw)
                self.assertEqual((c["after"]["head"], c["after"]["text"]), account.FINISHING_AFTER)
                self.assertEqual([(n["tone"], n["text"]) for n in c["notes"]], [("info", account.FINISHING_NOTE)])
                for text in ("Code sent", "GE took the code", "code"):
                    self.assertNotIn(text, c["after"]["head"] + c["after"]["text"] + c["notes"][-1]["text"])

    def test_finishing_copy_is_ux_v511(self):
        self.assertEqual(account.FINISHING_AFTER,
                         ("Finishing the sign-in", "The hub is still waiting for GE to finish this step."))
        self.assertEqual(account.FINISHING_NOTE, "Reload this page in a minute to check.")
        c = self.card(state="starting")
        self.assertEqual((c["after"]["head"], c["after"]["text"]), account.FINISHING_AFTER)
        self.assertEqual([(n["tone"], n["text"]) for n in c["notes"]], [("info", account.FINISHING_NOTE)])

    def test_save_lost_is_paused_with_nothing_to_tap(self):
        # ux.md v5.12: the sign-in in memory ran out while the hub still couldn't save it. The connector's writer
        # keeps trying and resumes by itself, so the card has no button, no code row and no challenge.
        c = self.card(state="needs_mfa", mfa_reason="signed_out", last_error="save_failed")
        self.assertEqual((c["icon"], c["tone"], c["head"], c["text"]),
                         ("fa-triangle-exclamation", "warn", "Laundry alerts paused",
                          "The hub couldn't save its SmartHQ sign-in, so laundry alerts are paused. It keeps trying "
                          "and resumes by itself; you don't need to do anything."))
        self.assertEqual((c["button"], c["code"], c["notes"]), (None, None, []))
        # A Send tap that got no answer before the state read never turns it into a no-code card with a button.
        c = self.card(state="needs_mfa", mfa_reason="signed_out", last_error="save_failed", tapped="mfa_send",
                      outcome="no_answer")
        self.assertEqual((c["head"], c["button"], c["code"]), ("Laundry alerts paused", None, None))
        # When the writer gives up the connector reports plain signed_out: the ordinary card, which can Send.
        c = self.card(state="needs_mfa", mfa_stage="send", mfa_reason="signed_out", challenge="s", purpose="mfa")
        self.assertEqual((c["head"], c["button"]["action"]), ("Sign in again", "mfa_send"))

    def test_signed_in_with_an_unsaved_sign_in_says_so(self):
        # Lead ruling b, ux.md v5.10: alerts still run on the sign-in in memory; an info note while the hub is
        # saving, a warning after 10 min of failed saves. Signed in either way: no buttons, no re-sign-in.
        for err, tone in (("save_pending", "info"), ("save_failed", "warn")):
            c = self.card(state="ok", email="s@x.com", last_error=err)
            self.assertEqual((c["head"], c["button"], c["code"]), ("Signed in as s@x.com", None, None))
            self.assertEqual([(n["tone"], n["text"]) for n in c["notes"]], [account.SAVE_NOTES[err]])
            self.assertEqual(account.SAVE_NOTES[err][0], tone)
            self.assertNotIn("paused", account.SAVE_NOTES[err][1])
        self.assertIn("aren't affected", account.SAVE_NOTES["save_pending"][1])
        self.assertIn("still work", account.SAVE_NOTES["save_failed"][1])
        self.assertIn("can't save", account.SAVE_NOTES["save_failed"][1])
        self.assertEqual(self.card(state="ok", email="s@x.com")["notes"], [])

    def test_a_send_with_no_answer_reads_as_a_code_that_may_be_on_its_way(self):
        # ux.md v5.6: the connector moved to the code stage after a Send with no answer (plan §1.8.1 step 7).
        for c in (self.card(state="needs_mfa", mfa_stage="code", last_error="no_answer", resend_at=1059.0,
                            tapped="mfa_send"),
                  self.card(state="needs_mfa", mfa_stage="code", resend_at=1059.0, outcome="no_answer",
                            tapped="mfa_send")):
            self.assertEqual((c["icon"], c["head"], c["text"]), ("fa-envelope",) + account.MAYBE_SENT)
            self.assertEqual(c["notes"], [])  # the heading says it; no second GE-didn't-answer line
            self.assertEqual((c["code"]["resend_at"], c["code"]["count"], c["code"]["sign"]), (1059.0, True, "Sign in"))
        # A lost Sign in on the code stage is not a maybe-sent code.
        c = self.card(state="needs_mfa", mfa_stage="code", outcome="no_answer", tapped="mfa_verify")
        self.assertEqual(c["head"], "Code sent")
        self.assertIn("Not signed in yet: GE didn't answer.", c["notes"][0]["text"])
        # Review round 3: the same with the app's own last_error="no_answer": the known tap wins.
        c = self.card(state="needs_mfa", mfa_stage="code", last_error="no_answer", outcome="no_answer",
                      tapped="mfa_verify")
        self.assertEqual((c["head"], c["text"]), ("Code sent", account.SENT))
        self.assertEqual([n["text"] for n in c["notes"]], [account.NO_ANSWER_NOTES["mfa_verify"][1]])
        # A read with no tap can't tell Send from Sign in: neutral copy, no step-specific line.
        c = self.card(state="needs_mfa", mfa_stage="code", last_error="no_answer", resend_at=1059.0)
        self.assertEqual((c["icon"], c["head"], c["text"], c["notes"]), ("fa-envelope",) + account.UNSURE + ([],))
        self.assertEqual((c["code"]["resend_at"], c["code"]["sign"]), (1059.0, "Sign in"))
        for text in (account.MAYBE_SENT[0], "Code sent", "a code was sent", "Sign in again with the same code"):
            self.assertNotIn(text, c["head"] + c["text"])

    def test_a_send_with_no_answer_and_no_code_form_has_no_code_box(self):
        # ux.md v5.8 / plan v16.4 step 7: the connector keeps no code form after a Send code with no answer, so
        # there is nothing to type a code into; only the resend, counting down. A tap or a page load alike.
        for kw in ({"tapped": "mfa_send", "outcome": "no_answer"}, {"tapped": "mfa_send"}, {}):
            c = self.card(state="needs_mfa", mfa_stage="send", last_error="no_answer", resend_at=1059.0,
                          challenge="t", purpose="mfa", **kw)
            self.assertEqual((c["icon"], c["head"], c["text"]), ("fa-envelope",) + account.NO_CODE, kw)
            self.assertIsNone(c["code"], "no code box and no Sign in")
            self.assertEqual(c["notes"], [], "the text says GE didn't answer; no second line")
            b = c["button"]
            self.assertEqual((b["action"], b["until"], b["count"], b["label"], b["ready"]),
                             ("mfa_send", 1059.0, "Send a new code in", "Send a new code in 0:59", "Send a new code"))
        # A long wait (the password gap) names the time instead of counting.
        c = self.card(state="needs_mfa", mfa_stage="send", last_error="no_answer", resend_at=1700.0)
        # ux.md v5.9: over 10 min the disabled button names the time, with non-breaking spaces in {clock}.
        self.assertEqual(c["button"]["label"], f"Send a new code at {account.clock(1700.0)}")
        self.assertIn("\u00a0", c["button"]["label"].removeprefix("Send a new code at "))
        self.assertNotIn(" ", c["button"]["label"].removeprefix("Send a new code at "))
        self.assertNotIn("count", c["button"])
        from django.template.loader import render_to_string
        html = render_to_string("hub_settings/_account_card.html", {"a": c, "acct_url": "/x/"})
        self.assertIn('data-until="1700"', html)
        self.assertNotIn("data-count", html)
        self.assertRegex(html, r'data-acct="mfa_send"[^>]*disabled>Send a new code at ')
        # Ready: a plain Send a new code.
        c = self.card(state="needs_mfa", mfa_stage="send", last_error="no_answer")
        self.assertEqual((c["button"]["label"], c["button"]["until"]), ("Send a new code", None))
        # Off the home network it's the not-LAN card, as for any send.
        c = self.card(lan=False, state="needs_mfa", mfa_stage="send", last_error="no_answer", resend_at=1059.0)
        self.assertEqual((c["button"], c["lan_off"]), (None, True))

    def test_the_no_code_screen_renders_no_code_box(self):
        from django.template.loader import render_to_string
        c = self.card(state="needs_mfa", mfa_stage="send", last_error="no_answer", resend_at=1059.0, challenge="t",
                      purpose="mfa")
        html = render_to_string("hub_settings/_account_card.html", {"a": c, "acct_url": "/x/"})
        self.assertIn("No code to enter yet", html)
        self.assertNotIn('id="sq-code"', html)
        self.assertNotIn('data-acct="mfa_verify"', html)
        self.assertIn('data-count="Send a new code in"', html)
        self.assertIn('data-until="1059"', html)

    def test_a_resend_cooldown_does_not_claim_a_recent_sign_in(self):
        # Review R4/R3: code-stage too_soon is the resend cooldown; its countdown stays.
        c = self.card(state="needs_mfa", mfa_stage="code", last_error="too_soon", retry_at=1300.0)
        self.assertEqual(len(c["notes"]), 1)
        self.assertTrue(c["notes"][0]["text"].startswith("You can send another code at "))
        self.assertNotIn("signed in", c["notes"][0]["text"])
        self.assertEqual((c["code"]["resend_at"], c["code"]["count"]), (1300.0, True))

    def test_a_card_that_cannot_read_keeps_the_taps_uncertainty(self):
        # Review R2: the redraw after a lost answer couldn't read the app either.
        c = account.card(None, label="GE SmartHQ", app_id="smarthq", outcome="no_answer", tapped="mfa_verify")
        self.assertEqual(c["head"], "Can't check the sign-in")
        self.assertEqual([n["text"] for n in c["notes"]], [account.NO_ANSWER_NOTES["mfa_verify"][1]])
        self.assertEqual(account.card(None, label="GE SmartHQ", app_id="smarthq")["notes"], [])

    def test_not_lan_and_wall(self):
        c = self.card(lan=False, state="needs_mfa", mfa_stage="code")
        self.assertEqual((c["code"], c["lan_off"], c["head"]), (None, True, "Not signed in"))
        c = self.card(admin=False, state="needs_terms", challenge="t", purpose="terms", email="s@x",
                      terms_url="https://x")
        self.assertEqual((c["button"], c["code"], c["challenge"], c["notes"], c["terms"], c["state"]),
                         (None, None, "", [], None, ""))
        self.assertEqual(c["text"], "Open this page on a phone or computer to see the sign-in.")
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

    def test_wall_screens_cannot_switch_or_see_the_machines(self):
        self.lease()
        self.assertEqual(self.on().status_code, 403)
        self.app.calls.clear()
        html = self.page()
        self.assertIn("Open this page on a phone or computer to pick the machines.", html)
        self.assertNotIn("Listen to", html)
        self.assertEqual(self.app.calls, [])

    def legacy_connect(self, p=None):
        p = p or self.p
        return self.client.post(reverse("appliances_found_connect", args=[p.pk]),
                                {"stamp": connector_ops.connect_stamp(p, self.install)}, **LAN)

    def test_the_legacy_connect_needs_a_current_list(self):
        # Review A3: Connectors' old Connect button binds an account connector's machine only when the account
        # lists it now, from state ok and the current credential revision.
        rev = account.install_cred_rev(self.install)
        for state in ({"state": "needs_mfa", "mfa_stage": "send", "_machines": True},  # not ok
                      {"state": "ok", "machines": list(SERIALS), "machines_cred_rev": "old"},  # another revision
                      {"state": "ok", "machines": list(SERIALS[1:]), "machines_cred_rev": rev},  # not listed
                      {"state": "ok"}):  # no list
            with self.subTest(state=state):
                self.app.state = state
                self.assertEqual(self.legacy_connect().status_code, 302)
                self.assertFalse(Binding.objects.exists())
        self.app.down = True
        self.legacy_connect()
        self.assertFalse(Binding.objects.exists())
        self.app.down = False
        self.app.state = {"state": "ok", "_machines": True}
        self.legacy_connect()
        self.assertIsNotNone(bindings.active(Appliance.objects.get(local_id=SERIALS[0])))

    def test_the_legacy_connect_is_unchanged_for_other_connectors(self):
        other = make_install("petkit", manifest=feeder_manifest())
        registry.record("petkit", "", other.manifest)
        resp = self.client.post("/_broker/rpc/appliances.register",
                                json.dumps({"local_id": "F1", "type": "pet_feeder/1", "name": "Kitchen feeder"}),
                                content_type="application/json", SERVER_PORT="8099", HTTP_AUTHORIZATION=auth(other))
        self.assertEqual(resp.status_code, 200, resp.content)
        p = ApplianceProposal.objects.get(local_id="F1")
        calls = len(self.app.calls)
        self.client.post(reverse("appliances_found_connect", args=[p.pk]),
                         {"stamp": connector_ops.connect_stamp(p, other)}, **LAN)
        self.assertIsNotNone(bindings.active(Appliance.objects.get(local_id="F1")))
        self.assertEqual(len(self.app.calls), calls)

    def test_two_ons_audit_one_bind(self):
        # Review A11: two Ons for the same row (the second arrives after the first committed): one bind audit.
        self.assertEqual(self.on().json()["outcome"], "ok")
        second = self.on(self.p).json()["outcome"]
        self.assertIn(second, ("ok", "stale"))
        self.assertEqual(Binding.objects.count(), 1)
        self.assertEqual(AuditEntry.objects.filter(op="appliance_bind").count(), 1)

    def test_a_bind_that_commits_between_the_proposal_reads_audits_once(self):
        # Review R5: the second On has read the proposal (outside the locks) when the first On binds and
        # commits; the second then takes the locks, finds it consumed and returns the appliance. One audit.
        from broker import leases

        real, ran = leases.held, []

        def held(app_id, kind):
            if not ran:
                ran.append(kind)
                with mock.patch.object(leases, "held", real):
                    self.assertEqual(self.on().json()["outcome"], "ok")  # the first On, start to finish
                self.assertEqual(AuditEntry.objects.filter(op="appliance_bind").count(), 1)
            return real(app_id, kind)

        with mock.patch.object(leases, "held", held):
            second = self.on().json()["outcome"]
        self.assertEqual((ran, second), (["add"], "ok"))
        self.assertEqual(Binding.objects.count(), 1)
        self.assertEqual(AuditEntry.objects.filter(op="appliance_bind").count(), 1)


class ConnectorsPageTests(Base):
    def test_the_sign_in_line_and_no_found_rows(self):
        for serial, name in zip(SERIALS, ("Home Washer Dryer", "BDL Left", "BDL Right")):
            self.register(serial, name)
        self.connect(ApplianceProposal.objects.get(local_id=SERIALS[0]))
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
        pending = line(state="ok", email="s@x.com", last_error="save_pending")  # the normal Signed in line
        self.assertEqual(pending, line(state="ok", email="s@x.com"))
        got = line(state="ok", email="s@x.com", last_error="save_failed")
        self.assertEqual(got, {"head": "Signed in as s@x.com", "line": "Signed in, but the hub can't save its sign-in.",
                               "warn": True})
        self.assertIn("can't save", got["line"])
        self.assertNotIn("paused", got["line"])
        got = line(state="needs_mfa", mfa_reason="signed_out", last_error="save_failed")  # save_lost, v5.12
        self.assertEqual(got, {"head": "Laundry alerts paused",
                               "line": "The hub couldn't save its sign-in. It keeps trying and resumes by itself.",
                               "warn": True})
        got = line(state="needs_mfa", mfa_stage="send", mfa_reason="signed_out")  # the writer gave up
        self.assertEqual((got["head"], got["warn"]), ("Sign in again", True))
        self.assertEqual(account.connectors_line(self.install, None, "", "GE SmartHQ")["line"],
                         "The GE SmartHQ app isn't running.")
