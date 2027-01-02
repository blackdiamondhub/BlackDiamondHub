"""M8a-1 (plan §2.1, §2.6): who an app's call speaks for.

- ``principals.check``: ``hold``'s predicate without row locks, the same answer for every case;
- the ticket kinds (page, read, action, status), each verified only as its own kind, the ``vid`` binding;
- the read and action mints (``/_bdh/tickets/read``, ``/_bdh/tickets/action``);
- ``access.visible(..., principal=)``: a guest ticket always narrows, an admin ticket lifts only the app-level
  cap and never adds a grant;
- the hard rule: a guest never commands a water heater (or an extension of one), shared or not.
"""
import dataclasses
import json
import time
from datetime import timedelta
from unittest import mock

from django.contrib.auth import HASH_SESSION_KEY
from django.contrib.sessions.models import Session
from django.db import transaction
from django.middleware.csrf import CSRF_SESSION_KEY, _get_new_csrf_string
from django.test import Client
from django.utils import timezone

from appliances.control import access, common, policy, principals
from appliances.control.common import ACCEPTED, REFUSED
from broker import ticket_views, tickets, visitor
from broker.models import TicketUse
from hub import guest_access

from .test_consumer import READ, ConsumerBase, GuestTests, consumer_install, data_shared, session_for

ORIGIN = "http://testserver"


def _session_data(sk):
    s = Session.objects.get(session_key=sk)
    return s, s.get_decoded()


class CheckMatchesHoldTests(ConsumerBase):
    """``check`` and ``hold`` share one predicate: every case answers the same through both."""

    def outcome(self, fn, sk, uid, cls):
        try:
            with transaction.atomic():
                return ("ok", fn(sk, uid, cls, timezone.now()))
        except principals.Gone:
            return ("gone", None)

    def assertSame(self, sk, uid, cls, expect):
        held = self.outcome(principals.hold, sk, uid, cls)
        checked = self.outcome(principals.check, sk, uid, cls)
        self.assertEqual(held, checked)
        self.assertEqual(held[0], expect)

    def test_the_same_answer_for_every_case(self):
        User = type(self.admin)
        gsk = session_for(None)
        cases = [
            ("an admin's live session", lambda: (self.sk, self.admin.pk, "admin"), "ok"),
            ("a guest's live session", lambda: (gsk, None, "guest"), "ok"),
            ("an admin session as a guest", lambda: (self.sk, None, "guest"), "ok"),
            ("no session key", lambda: ("", self.admin.pk, "admin"), "gone"),
            ("an unknown session", lambda: ("nope" * 8, self.admin.pk, "admin"), "gone"),
            ("an unknown class", lambda: (self.sk, self.admin.pk, "root"), "gone"),
            ("another user's id", lambda: (self.sk, self.admin.pk + 999, "admin"), "gone"),
            ("a guest session as an admin", lambda: (gsk, self.admin.pk, "admin"), "gone"),
        ]
        for name, args, expect in cases:
            with self.subTest(name):
                self.assertSame(*args(), expect)

        def expired():
            Session.objects.filter(session_key=self.sk).update(expire_date=timezone.now() - timedelta(seconds=1))

        def demoted():
            User.objects.filter(pk=self.admin.pk).update(is_staff=False)

        def deactivated():
            User.objects.filter(pk=self.admin.pk).update(is_active=False)

        def password_changed():
            u = User.objects.get(pk=self.admin.pk)
            u.set_password("another-password-entirely")
            u.save()

        def bad_hash():
            _s, data = _session_data(self.sk)
            data[HASH_SESSION_KEY] = "x" * 40
            Session.objects.filter(session_key=self.sk).update(session_data=Session.objects.encode(data))

        def screen_without_lease():
            from wallscreens.core import SESSION_DEVICE

            _s, data = _session_data(self.sk)
            data[SESSION_DEVICE] = "no-such-screen"
            Session.objects.filter(session_key=self.sk).update(session_data=Session.objects.encode(data))

        for name, change in (("expired", expired), ("demoted", demoted), ("deactivated", deactivated),
                             ("password changed", password_changed), ("bad auth hash", bad_hash),
                             ("a screen with no lease", screen_without_lease)):
            with self.subTest(name):
                sid = transaction.savepoint()
                change()
                self.assertSame(self.sk, self.admin.pk, "admin", "gone")
                transaction.savepoint_rollback(sid)
                self.assertSame(self.sk, self.admin.pk, "admin", "ok")

    def test_check_takes_no_row_lock(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as q:
            principals.check(self.sk, self.admin.pk, "admin")
        self.assertFalse([x["sql"] for x in q.captured_queries if "FOR SHARE" in x["sql"] or "FOR UPDATE" in x["sql"]])
        with CaptureQueriesContext(connection) as q, transaction.atomic():
            principals.hold(self.sk, self.admin.pk, "admin")
        self.assertTrue([x["sql"] for x in q.captured_queries if "FOR SHARE" in x["sql"]])


class TicketKindTests(ConsumerBase):
    def kw(self, **over):
        self.app.refresh_from_db()
        return {"app_id": "dash", "install_pk": self.app.pk, "generation": self.app.generation, **over}

    def read_ticket(self, **over):
        k = self.kw()
        return tickets.mint_read(session_key=self.sk, user_id=self.admin.pk, principal_class="admin",
                                 vid=visitor.vid(self.sk), **{**k, **over})

    def test_a_read_ticket_round_trips_with_its_vid(self):
        claim = tickets.verify_read(self.read_ticket(), vid=visitor.vid(self.sk), **self.kw())
        self.assertEqual((claim.kind, claim.cls, claim.uid, claim.sk), ("read", "admin", self.admin.pk, self.sk))

    def test_another_sessions_vid_is_refused_even_for_the_same_user(self):
        other = session_for(self.admin)
        self.assertNotEqual(visitor.vid(other), visitor.vid(self.sk))
        for vid in (visitor.vid(other), "", None, visitor.vid(self.sk) + "x"):
            with self.subTest(vid=vid), self.assertRaises(tickets.BadTicket):
                tickets.verify_read(self.read_ticket(), vid=vid, **self.kw())

    def test_each_kind_is_verified_only_as_itself(self):
        page = self.mint()
        read = self.read_ticket()
        action = tickets.mint_action(session_key=self.sk, user_id=self.admin.pk, vid=visitor.vid(self.sk),
                                     op="appliances.incident_ack", args={"incident_id": 1}, request_id="a1",
                                     **self.kw())
        status = tickets.mint_status(principal_class="admin", **self.kw())
        vid = visitor.vid(self.sk)
        verifiers = {
            "page": lambda t: tickets.verify(t, key="heater", control="mode", value="eco", request_id="r1",
                                             **self.kw()),
            "read": lambda t: tickets.verify_read(t, vid=vid, **self.kw()),
            "action": lambda t: tickets.verify_action(t, vid=vid, op="appliances.incident_ack",
                                                      args={"incident_id": 1}, request_id="a1", **self.kw()),
            "status": lambda t: tickets.verify_status(t, **self.kw()),
        }
        minted = {"page": page, "read": read, "action": action, "status": status}
        for kind, t in minted.items():
            for vkind, verify in verifiers.items():
                with self.subTest(ticket=kind, verifier=vkind):
                    if kind == vkind:
                        self.assertEqual(verify(t).kind, kind)
                    else:
                        with self.assertRaises(tickets.BadTicket):
                            verify(t)

    def test_lifetimes_per_kind(self):
        now = time.time()
        t = self.read_ticket(now=now - 110)
        tickets.verify_read(t, vid=visitor.vid(self.sk), **self.kw())
        with self.assertRaises(tickets.BadTicket):
            tickets.verify_read(self.read_ticket(now=now - 125), vid=visitor.vid(self.sk), **self.kw())
        with self.assertRaises(tickets.BadTicket):
            tickets.verify_status(tickets.mint_status(principal_class="guest", now=now - 61, **self.kw()),
                                  **self.kw())

    def test_an_action_ticket_is_bound_to_its_op_args_and_request(self):
        vid = visitor.vid(self.sk)
        t = tickets.mint_action(session_key=self.sk, user_id=self.admin.pk, vid=vid, op="appliances.override_keep",
                                args={"key": "heater", "override_id": 3}, request_id="a1", **self.kw())
        tickets.verify_action(t, vid=vid, op="appliances.override_keep", args={"override_id": 3, "key": "heater"},
                              request_id="a1", **self.kw())
        for change in ({"op": "appliances.incident_ack"}, {"args": {"key": "heater", "override_id": 4}},
                       {"request_id": "a2"}, {"vid": visitor.vid(session_for(self.admin))}):
            args = {"vid": vid, "op": "appliances.override_keep", "args": {"key": "heater", "override_id": 3},
                    "request_id": "a1", **change}
            with self.subTest(change=change), self.assertRaises(tickets.BadTicket):
                tickets.verify_action(t, **args, **self.kw())

    def test_the_install_and_generation_fence(self):
        t = self.read_ticket()
        for over in ({"app_id": "other"}, {"install_pk": self.app.pk + 1}, {"generation": self.app.generation + 1}):
            with self.subTest(over=over), self.assertRaises(tickets.BadTicket):
                tickets.verify_read(t, vid=visitor.vid(self.sk), **self.kw(**over))

    def test_a_page_ticket_still_verifies_without_a_vid_and_with_the_right_one(self):
        vid = visitor.vid(self.sk)
        t = tickets.mint_page(session_key=self.sk, user_id=self.admin.pk, principal_class="admin", key="heater",
                              control="mode", value="eco", request_id="r1", vid=vid, **self.kw())
        common = dict(key="heater", control="mode", value="eco", request_id="r1", **self.kw())
        tickets.verify(t, **common)
        tickets.verify(t, vid=vid, **common)
        with self.assertRaises(tickets.BadTicket):
            tickets.verify(t, vid=visitor.vid(session_for(self.admin)), **common)

    def test_a_status_ticket_names_no_session(self):
        claim = tickets.verify_status(tickets.mint_status(principal_class="admin", **self.kw()), **self.kw())
        self.assertEqual((claim.cls, claim.sk, claim.uid), ("admin", "", None))


class VidTests(ConsumerBase):
    def test_vid_is_short_stable_and_reveals_nothing(self):
        v = visitor.vid(self.sk)
        self.assertEqual(len(v), visitor.VID_LEN)
        self.assertEqual(v, visitor.vid(self.sk))
        self.assertNotIn(self.sk[:8], v)
        self.assertEqual(visitor.vid(""), "")

    def test_the_signed_identity_carries_the_sessions_vid(self):
        who = visitor.principal(self.sk, "testserver")
        self.assertEqual(who.ident["vid"], visitor.vid(self.sk))
        self.assertNotIn("vid", visitor.principal("", "testserver").ident)
        self.assertNotIn("vid", visitor.principal(self.sk, "testserver", native=True).ident)

    def test_two_sessions_of_one_user_have_different_vids(self):
        self.assertNotEqual(visitor.vid(session_for(self.admin)), visitor.vid(self.sk))


class MintEndpointTests(ConsumerBase):
    def setUp(self):
        super().setUp()
        ticket_views.limiter.reset()
        self.addCleanup(ticket_views.limiter.reset)
        saved = dict(ticket_views.ACTIONS)  # the hub's own checks (netroutes) stay registered after
        self.addCleanup(lambda: (ticket_views.ACTIONS.clear(), ticket_views.ACTIONS.update(saved)))
        self.page = Client(enforce_csrf_checks=True)
        self.page.force_login(self.admin)
        self.csrf = self.token_for(self.page)

    @staticmethod
    def token_for(client):
        session = client.session
        secret = _get_new_csrf_string()
        session[CSRF_SESSION_KEY] = secret
        session.save()
        return secret

    def post(self, kind, body, client=None):
        client = client or self.page
        return client.post(f"/_bdh/tickets/{kind}", json.dumps(body), content_type="application/json",
                           HTTP_X_CSRFTOKEN=self.csrf, HTTP_ORIGIN=ORIGIN, HTTP_SEC_FETCH_SITE="same-origin")

    def test_an_admin_read_ticket_carries_the_sessions_vid(self):
        resp = self.post("read", {"app_id": "dash"})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp["Cache-Control"], "no-store")
        self.assertEqual(resp.json()["expires_in"], 120)
        sk = self.page.session.session_key
        self.app.refresh_from_db()
        claim = tickets.verify_read(resp.json()["ticket"], app_id="dash", install_pk=self.app.pk,
                                    generation=self.app.generation, vid=visitor.vid(sk))
        self.assertEqual((claim.cls, claim.uid), ("admin", self.admin.pk))

    def test_the_page_mint_puts_the_vid_in_too(self):
        resp = self.post("page", {"app_id": "dash", "key": "heater", "control": "mode", "value": "eco",
                                  "request_id": "r1"})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.app.refresh_from_db()
        tickets.verify(resp.json()["ticket"], app_id="dash", install_pk=self.app.pk, generation=self.app.generation,
                       key="heater", control="mode", value="eco", request_id="r1",
                       vid=visitor.vid(self.page.session.session_key))

    def test_read_refusals_in_order(self):
        self.assertEqual(self.page.get("/_bdh/tickets/read").json()["error"], "method_not_allowed")
        self.assertEqual(self.post("read", {"app_id": ""}).json()["error"], "bad_request")
        self.assertEqual(self.post("read", {"app_id": "nope"}).json()["error"], "unknown_app")
        guest = Client(enforce_csrf_checks=True)
        self.csrf = self.token_for(guest)
        self.assertEqual(self.post("read", {"app_id": "dash"}, client=guest).json()["error"], "unknown_app")
        with mock.patch.object(guest_access, "guest_can_use", return_value=True):
            resp = self.post("read", {"app_id": "dash"}, client=guest)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.app.refresh_from_db()
        claim = tickets.verify_read(resp.json()["ticket"], app_id="dash", install_pk=self.app.pk,
                                    generation=self.app.generation, vid=visitor.vid(guest.session.session_key))
        self.assertEqual((claim.cls, claim.uid), ("guest", None))

    def test_read_is_rate_limited_per_session(self):
        codes = [self.post("read", {"app_id": "dash"}).status_code for _ in range(6)]
        self.assertEqual(codes[:5], [200] * 5)
        self.assertEqual(codes[5], 429)

    def test_an_action_needs_a_registered_op_its_full_effect_check_and_an_admin(self):
        body = {"app_id": "dash", "op": "appliances.incident_ack", "args": {"incident_id": 7}, "request_id": "a1"}
        self.assertEqual(self.post("action", body).json()["error"], "unknown_op")
        seen = []

        def check(install, args):
            seen.append((install.app_id, args))
            if args.get("incident_id") != 7:
                raise ticket_views.Refused("not_granted")
            return {"incident_id": 7}

        ticket_views.register_action("appliances.incident_ack", check)
        self.assertEqual(self.post("action", {**body, "args": {"incident_id": 8}}).json()["error"], "not_granted")
        self.assertEqual(self.post("action", {**body, "request_id": ""}).json()["error"], "bad_request")
        resp = self.post("action", body)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["expires_in"], 30)
        self.app.refresh_from_db()
        tickets.verify_action(resp.json()["ticket"], app_id="dash", install_pk=self.app.pk,
                              generation=self.app.generation, vid=visitor.vid(self.page.session.session_key),
                              op="appliances.incident_ack", args={"incident_id": 7}, request_id="a1")
        guest = Client(enforce_csrf_checks=True)
        self.csrf = self.token_for(guest)
        with mock.patch.object(guest_access, "guest_can_use", return_value=True):
            self.assertEqual(self.post("action", body, client=guest).json()["error"], "not_admitted")
        self.assertFalse(TicketUse.objects.exists(), "a mint spends nothing")


class PrincipalVisibilityTests(ConsumerBase):
    """``visible(principal=)`` (plan §2.1): the same grant check for all; only the cap differs."""

    def setUp(self):
        super().setUp()
        self.reader = consumer_install("reader", perms=(READ,))

    def vis(self, install, principal, op=access.READ, shares=frozenset()):
        install.refresh_from_db()
        return access.visible(install, op, self.heater, shares=shares, principal=principal)

    def test_the_matrix(self):
        shared = data_shared(self.install)
        self.assertTrue(self.vis(self.reader, None))
        self.assertTrue(self.vis(self.reader, "admin"))
        self.assertFalse(self.vis(self.reader, "guest"), "a guest ticket narrows even an uncapped app")
        self.assertTrue(self.vis(self.reader, "guest", shares=shared))
        # The app itself is guest-usable: its own view is capped; an admin ticket lifts only that.
        capped = data_shared(apps={"reader"})
        self.assertFalse(self.vis(self.reader, None, shares=capped))
        self.assertTrue(self.vis(self.reader, "admin", shares=capped))
        self.assertFalse(self.vis(self.reader, "guest", shares=capped))

    def test_an_admin_ticket_never_adds_a_grant(self):
        none = consumer_install("none", perms=("alerts",))
        for op in (access.READ, access.HISTORY, access.CONTROL):
            with self.subTest(op=op):
                self.assertFalse(self.vis(none, "admin", op=op))
        self.assertFalse(self.vis(self.reader, "admin", op=access.HISTORY), "read doesn't cover history")
        self.assertFalse(self.vis(self.reader, "admin", op=access.CONTROL))

    def test_a_wildcard_never_covers_a_sensitive_contract_even_for_an_admin(self):
        star = consumer_install("star", perms=("appliances.read:*",))
        self.assertTrue(self.vis(star, "admin"))
        real = access._contract

        def sensitive(a):
            c = real(a)
            return dataclasses.replace(c, sensitivity="sensitive") if c is not None else c

        with mock.patch.object(access, "_contract", sensitive):
            self.assertFalse(self.vis(star, "admin"))
            self.assertFalse(self.vis(star, None))

    def test_an_unknown_principal_sees_nothing(self):
        self.assertFalse(self.vis(self.reader, "root"))


class HeaterRuleTests(GuestTests):
    """M8 ruling (a): a guest never commands a water heater, whatever is shared, whatever the control says
    (here the mode control is made guest-allowed, as ``guest_mode`` does, and both sides are shared)."""

    heater_rule = True

    def test_the_rule_covers_the_base_type_and_extensions(self):
        self.assertTrue(access.guest_control_forbidden(self.heater))
        from types import SimpleNamespace

        ext = SimpleNamespace(id="acme.water_heater/1", extends="water_heater/1", controls={})
        self.assertTrue(access.guest_control_forbidden(ext))
        self.assertFalse(access.guest_control_forbidden(common.contract_of("lights/1")))
        self.assertTrue(access.guest_control_forbidden("no_such_type/1"), "unknown fails closed")

    def test_a_guest_command_is_not_granted_with_nothing_spent(self):
        self.share("dash", "rheem_hpwh")
        res = self.guest_command()
        self.assertEqual((res["state"], res["reason"]), (REFUSED, "not_granted"))
        self.assertFalse(TicketUse.objects.exists())

    def test_guest_visibility_for_control_is_false_but_reading_stays(self):
        shared = data_shared(self.install)
        self.app.refresh_from_db()
        self.assertFalse(access.visible(self.app, access.CONTROL, self.heater, shares=shared, control="mode",
                                        principal="guest"))
        self.assertTrue(access.visible(self.app, access.READ, self.heater, shares=shared, principal="guest"))

    def test_policy_guest_ok_refuses(self):
        rows = access.lock_installs({self.app.pk, self.install.pk})
        self.assertFalse(policy.guest_ok(rows[self.app.pk], rows[self.install.pk], self.heater,
                                         data_shared(self.install, apps={"dash", "rheem_hpwh"}), {}))

    def test_a_guest_command_accepted_before_the_rule_is_refused_at_the_final_check(self):
        self.share("dash", "rheem_hpwh")
        with mock.patch.object(access, "GUEST_CONTROL_FORBIDDEN", frozenset()):
            res = self.guest_command()
        self.assertEqual(res["state"], ACCEPTED, res)
        self.dispatch(res)
        self.assertEqual((self.cmd(res).state, self.cmd(res).reason), (REFUSED, "not_shared"))
        self.assertEqual(self.transport.writes, [])

    def test_the_guest_page_mint_is_not_granted(self):
        self.share("dash", "rheem_hpwh")
        page = Client(enforce_csrf_checks=True)
        session = page.session
        secret = _get_new_csrf_string()
        session[CSRF_SESSION_KEY] = secret
        session.save()
        with mock.patch.object(guest_access, "guest_can_use", return_value=True):
            resp = page.post("/_bdh/tickets/page", json.dumps({"app_id": "dash", "key": "heater", "control": "mode",
                                                               "value": "eco", "request_id": "g1"}),
                             content_type="application/json", HTTP_X_CSRFTOKEN=secret, HTTP_ORIGIN=ORIGIN,
                             HTTP_SEC_FETCH_SITE="same-origin")
        self.assertEqual(resp.json(), {"ok": False, "error": "not_granted"})


# GuestTests' own cases are run by test_consumer; this module runs only the rule's.
for _name in [n for n in dir(GuestTests) if n.startswith("test_")]:
    if _name not in HeaterRuleTests.__dict__:
        setattr(HeaterRuleTests, _name, None)
del _name
