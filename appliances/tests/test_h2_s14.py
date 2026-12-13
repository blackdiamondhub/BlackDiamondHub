"""M5 H2 §9.9: S14 screen confirmation at the hub (``/_bdh/confirm/...``), the plan §12.12 list.

A ``confirm: "screen"`` control is sent only after a person held the hub's own sheet in this session, for
this value, while the appliance's binding generation and auth epoch are the ones prepared against. Each
refusal sends nothing (the seam's vendor counts writes). The app frame's half (``no_shell`` when not framed)
is the SDK's ``tests/js/embed_bridge.test.js``; the browser round trip is ``test_h2_s14_browser``.
"""
import threading
import uuid
from unittest import mock

from django.db import connection, transaction
from django.middleware.csrf import CSRF_SESSION_KEY, _get_new_csrf_string
from django.test import Client
from django.utils import timezone

from appliances import bindings, registry
from appliances.control import common, confirm, epoch, pipeline, quiesce
from appliances.models import Appliance, Command, Confirmation
from broker import proxy

from .test_m5_registry import DIGEST_A, EXT_ID, FEEDER, ext, feeder_manifest
from .test_seam_e2e import GUEST_LIGHT, LIGHT, SeamBase

ORIGIN = "http://testserver"


def page_client(user=None, *, csrf=True, origin=ORIGIN, site="same-origin"):
    """A browser on the hub page: signed in as ``user`` (or a guest's session), with its CSRF token."""
    c = Client(enforce_csrf_checks=True)
    if user is not None:
        c.force_login(user)
    s = c.session
    secret = _get_new_csrf_string()
    s[CSRF_SESSION_KEY] = secret
    if user is None:
        s["bdh_guest"] = True
    s.save()
    if user is None:
        from django.conf import settings

        c.cookies[settings.SESSION_COOKIE_NAME] = s.session_key
    hdr = {"HTTP_ORIGIN": origin, "HTTP_SEC_FETCH_SITE": site}
    if csrf:
        hdr["HTTP_X_CSRFTOKEN"] = secret
    c.h2_headers = hdr
    return c


def post(c, url, body=None, **extra):
    return c.post(url, body or {}, content_type="application/json", **{**c.h2_headers, **extra})


class S14Base(SeamBase):
    def prepare(self, c=None, value=1, control="feed", **body):
        c = c or self.client_
        data = {"app_id": "petkit", "key": self.feeder.key, "control": control, "value": value,
                "request_id": uuid.uuid4().hex, **body}
        return post(c, "/_bdh/confirm/prepare", data)

    def setUp(self):
        super().setUp()
        self.client_ = page_client(self.admin)

    def prepared(self, **kw):
        resp = self.prepare(**kw)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def redeem(self, prep, c=None):
        return post(c or self.client_, prep["redeem"])

    def assert_refused(self, resp, reason=None, status=409):
        self.assertEqual(resp.status_code, status, resp.content)
        if reason is not None:
            body = resp.json()
            self.assertEqual(body.get("reason", body.get("error")), reason)
        self.assertEqual(Command.objects.filter(state=common.ACCEPTED).count(), 0)
        self.assertEqual(self.vendor.writes, [])

    def send_all(self):
        for cmd in Command.objects.filter(state=common.ACCEPTED):
            self.seam.send(cmd)


class RedeemTests(S14Base):
    def test_negative_control_one_hold_sends_once(self):
        prep = self.prepared()
        self.assertEqual(prep["sheet"]["title"], "Kitchen feeder")
        resp = self.redeem(prep)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.send_all()
        self.assertEqual(self.vendor.writes, [1])

    def test_a_page_ticket_or_a_tool_cant_send_a_screen_control(self):
        for via in ("page", "tool"):
            with self.subTest(via):
                cmd = pipeline.accept(Appliance.objects.get(pk=self.feeder.pk), "feed", 1, user=self.admin,
                                      principal_class=common.ADMIN, via=via, origin="ui",
                                      install_id=self.install.pk, app_id="petkit")
                self.assertEqual((cmd.state, cmd.reason), (common.REFUSED, "needs_screen"))
        self.send_all()
        self.assertEqual(self.vendor.writes, [])

    def test_a_replay_is_refused(self):
        prep = self.prepared()
        self.assertEqual(self.redeem(prep).status_code, 200)
        again = self.redeem(prep)
        self.assertEqual((again.status_code, again.json()["reason"]), (409, "bad_ticket"))
        self.send_all()
        self.assertEqual(self.vendor.writes, [1])
        self.assertEqual(Command.objects.count(), 1)

    def test_two_concurrent_redeems_one_wins(self):
        """One command. The loser is refused, or (it raced past the early check and accept found the
        request id recorded) answered with the winner's command: idempotent, never a second command."""
        prep = self.prepared()
        barrier = threading.Barrier(2, timeout=10)
        answers = []

        def run():
            try:
                barrier.wait()
                r = self.redeem(prep)
                answers.append((r.status_code, r.json().get("command_id")))
            finally:
                connection.close()

        threads = [threading.Thread(target=run) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(Command.objects.count(), 1)
        won = str(Command.objects.get().pk)
        self.assertIn((200, won), answers)
        self.assertTrue(all(a in ((200, won), (409, None)) for a in answers), answers)
        self.send_all()
        self.assertEqual(self.vendor.writes, [1])

    def test_a_cancel_landing_mid_redeem_is_refused(self):
        """Mutation m09: the person cancels (or a pause cancels the sheet) after redeem's early state check
        but before the confirmation is used. The one conditional UPDATE (``state=PENDING``) must lose:
        no command, no write."""
        prep = self.prepared()
        real = confirm.principals.hold

        def cancelled_meanwhile(*a, **kw):
            Confirmation.objects.filter(pk=prep["id"]).update(state=Confirmation.CANCELLED)
            return real(*a, **kw)

        with mock.patch.object(confirm.principals, "hold", side_effect=cancelled_meanwhile):
            resp = self.redeem(prep)
        self.assert_refused(resp, "bad_ticket")
        self.assertEqual(Command.objects.count(), 0)
        self.send_all()
        self.assertEqual(self.vendor.writes, [])

    def test_the_value_or_control_changed_is_refused(self):
        for field, new in (("value", 2), ("control", "petkit_light")):
            with self.subTest(field):
                prep = self.prepared()
                Confirmation.objects.filter(pk=prep["id"]).update(**{field: new})
                self.assert_refused(self.redeem(prep), "bad_ticket")

    def test_an_epoch_change_or_a_rebind_is_stale(self):
        def bump():
            with transaction.atomic():
                epoch.ensure(self.feeder.pk)
                epoch.bump(self.feeder.pk)

        def rebind():
            bindings.end(Appliance.objects.get(pk=self.feeder.pk), "test")
            self.register()
            self.connect()

        for name, change in (("epoch", bump), ("rebind", rebind)):
            with self.subTest(name):
                prep = self.prepared()
                change()
                resp = self.redeem(prep)
                self.assertEqual(resp.status_code, 409, resp.content)
                self.send_all()
                self.assertEqual(self.vendor.writes, [])

    def test_an_approval_landing_inside_prepare_is_refused_at_redeem(self):
        """Review r1-2 barrier: an extension approval that widens the authority lands while prepare holds
        its snapshot (between its contract read and the rest). The sheet the person held came from the old
        authority, so the redeem must refuse ``authority_changed`` and nothing is sent, even though the
        binding generation and auth epoch never moved (approval doesn't bump them)."""
        from bdh_sdk.appliance_contracts import ControlDef, Extension

        from broker.models import AppInstall

        wider = Extension(EXT_ID, "PetKit feeder", extends=FEEDER, owner="petkit", minor=2,
                          sensors=dict(GUEST_LIGHT.sensors),
                          controls={"petkit_light": LIGHT,
                                    "petkit_reset": ControlDef(type="bool", kind="action", label="Reset",
                                                               observe=None)})
        real = confirm._contract
        landed = []

        def racing(appliance):
            contract = real(appliance)
            if not landed:
                landed.append(True)
                # The approval commits from another session (an admin's request) while prepare is mid-way.
                errors = []

                def approve():
                    try:
                        m = feeder_manifest(extensions=[ext(wider)])
                        AppInstall.objects.filter(pk=self.install.pk).update(manifest=m)
                        registry.approve("petkit", DIGEST_A, m, self.admin)
                        registry.record("petkit", DIGEST_A, m)
                    except BaseException as exc:  # noqa: BLE001
                        errors.append(exc)
                    finally:
                        connection.close()

                t = threading.Thread(target=approve)
                t.start()
                t.join(20)
                self.assertFalse(t.is_alive(), "the approval blocked on prepare's locks")
                if errors:
                    raise errors[0]
            return contract

        before = epoch.current(self.feeder.pk)
        with mock.patch.object(confirm, "_contract", side_effect=racing):
            prep = self.prepared()
        self.assertEqual(landed, [True])
        self.assertEqual(epoch.current(self.feeder.pk), before)  # only the digest tells them apart
        resp = self.redeem(prep)
        self.assert_refused(resp, "authority_changed")
        self.assertEqual(Command.objects.count(), 0)
        self.send_all()
        self.assertEqual(self.vendor.writes, [])

    def test_another_session_or_a_guest_browser_cant_redeem(self):
        prep = self.prepared()
        other = page_client(self.admin)  # the same admin, another browser
        self.assert_refused(self.redeem(prep, other), "bad_ticket")
        guest = page_client(None)
        resp = self.redeem(prep, guest)
        self.assertIn(resp.status_code, (401, 409))
        self.assertEqual(self.vendor.writes, [])
        self.assertEqual(self.redeem(prep).status_code, 200)  # still the owner's to use

    def test_a_request_id_is_replayed_only_to_the_session_that_made_it(self):
        """Review r1 H (M8 §2.3.1): a redemption shares the install's request ids with its page commands.
        Another session's own valid sheet for the same id and value gets request_id_reused, never the
        first session's command id or state; the session that made it gets its receipt back."""
        rid = uuid.uuid4().hex
        first = self.redeem(self.prepared(request_id=rid))
        self.assertEqual(first.status_code, 200, first.content)
        cid = first.json()["command_id"]
        for name, c in (("the same admin, another browser", page_client(self.admin)),):
            with self.subTest(name):
                resp = self.redeem(self.prepared(c=c, request_id=rid), c)
                self.assertEqual((resp.status_code, resp.json().get("reason")), (409, "request_id_reused"))
                self.assertNotIn(cid, resp.content.decode())
        again = self.redeem(self.prepared(request_id=rid))
        self.assertEqual((again.status_code, again.json().get("command_id")), (200, cid), again.content)
        self.assertEqual(Command.objects.count(), 1)
        self.send_all()
        self.assertEqual(self.vendor.writes, [1])

    def test_a_guest_cant_prepare_an_admin_control(self):
        resp = self.prepare(page_client(None))
        self.assertIn(resp.status_code, (403, 404))
        self.assertFalse(Confirmation.objects.exists())

    def test_expired_is_refused(self):
        prep = self.prepared()
        Confirmation.objects.filter(pk=prep["id"]).update(expires=timezone.now())
        self.assert_refused(self.redeem(prep), "bad_ticket")

    def test_cancel_ends_it(self):
        prep = self.prepared()
        self.assertEqual(post(self.client_, prep["cancel"]).status_code, 200)
        self.assert_refused(self.redeem(prep), "bad_ticket")

    def test_paused_opens_no_sheet_and_ends_a_prepared_one(self):
        prep = self.prepared()
        quiesce.pause("test")
        self.addCleanup(quiesce.resume)
        self.assert_refused(self.prepare(), "paused")
        self.assert_refused(self.redeem(prep), "paused")


class BrowserBoundaryTests(S14Base):
    def test_no_csrf_is_refused(self):
        c = page_client(self.admin, csrf=False)
        self.assertEqual(self.prepare(c).status_code, 403)
        prep = self.prepared()
        self.assertEqual(self.redeem(prep, c).status_code, 403)
        self.assertEqual(Command.objects.count(), 0)

    def test_a_foreign_origin_or_cross_site_is_refused(self):
        for kw in ({"origin": "http://testserver:9100"},  # the app's own port: same site, another origin
                   {"origin": "http://evil.example"}, {"site": "cross-site"}):
            with self.subTest(**kw):
                c = page_client(self.admin, **kw)
                resp = self.prepare(c)
                self.assertEqual(resp.status_code, 403, resp.content)
        self.assertFalse(Confirmation.objects.exists())

    def test_the_app_proxy_never_forwards_the_hub_session(self):
        """The app frame shares the hub's host, so the browser sends it the hub's cookies; the proxy keeps
        only the app's own and drops Authorization, so an app can't use the session to redeem."""
        from django.conf import settings

        self.assertIn("cookie", proxy.DROP_REQUEST)
        self.assertIn("authorization", proxy.DROP_REQUEST)
        jar = f"{settings.SESSION_COOKIE_NAME}=abc; {settings.CSRF_COOKIE_NAME}=def; petkit_pref=1"
        self.assertEqual(proxy.app_cookies(jar, ["petkit_pref"]), "petkit_pref=1")
        self.assertFalse(proxy._forwardable("cookie"))
        self.assertFalse(proxy._forwardable("authorization"))

    def test_logs_carry_only_id_prefixes(self):
        with self.assertLogs("appliances", level="INFO") as logs:
            prep = self.prepared()
            self.redeem(prep)
            self.send_all()
        text = "\n".join(logs.output)
        self.assertIn(prep["id"][:8], text)
        self.assertNotIn(prep["id"], text)
        for cmd in Command.objects.all():
            self.assertNotIn(str(cmd.pk), text)


class SheetWordsTests(S14Base):
    """UX rule 11 / ui-surfaces confirm sheet: eyebrow = the app, heading = the appliance, the amount on the
    hold button, a second line only for a known equivalent. The class: no sheet word carries "Feed: N"."""

    def test_the_sheet_says_who_what_and_how_much_on_the_button(self):
        for value, hold in ((1, "Feed 1 portion"), (2, "Feed 2 portions")):
            with self.subTest(value):
                s = self.prepared(value=value)["sheet"]
                self.assertEqual((s["eyebrow"], s["title"], s["line"], s["hold"]),
                                 ("PetKit", "Kitchen feeder", "", hold))

    def test_from_voice_is_in_the_eyebrow_only(self):
        s = self.prepared(via="voice")["sheet"]
        self.assertEqual(s["eyebrow"], "PetKit · From voice")
        self.assertEqual(self.prepared(via="tool")["sheet"]["eyebrow"], "PetKit")

    def test_a_known_equivalent_is_the_second_line(self):
        with mock.patch.dict(confirm.EQUIVALENTS, {("feed", 1): "¼ cup"}):
            self.assertEqual(self.prepared()["sheet"]["line"], "¼ cup")

    def test_negative_control_no_colon_amount_anywhere(self):
        for value in (1, 2, 10):
            s = self.prepared(value=value)["sheet"]
            for k, v in s.items():
                self.assertNotRegex(str(v), r"\w:\s*\d", (k, v))
        # The template carries no amount of its own either.
        from django.template.loader import get_template
        src = get_template("broker/_confirm_sheet.html").template.source
        self.assertNotIn("Feed:", src)
        self.assertNotIn('data-hold-variant="compact"', src)
