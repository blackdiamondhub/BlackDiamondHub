"""Remote sign-in for wall screens: grants, redemption, leases, sign-out and the admin-stay rule.

Each test names the bug class from the design it guards against."""
import json
import threading
import time
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.db import connection, transaction
from django.test import Client, TestCase, TransactionTestCase
from django.utils import timezone

from broker import visitor
from broker.models import AuditEntry
from hub import screens
from wallscreens import core
from wallscreens.models import ScreenGrant, ScreenLease, WallScreen

from .rig import IP, Sent, Wall, admin, guest_user, last_stay, stay, stays_with_ids


class WallTestCase(TestCase):
    def setUp(self):
        screens.reset()
        visitor.clear()
        core._pushed.clear()
        self.kick = patch("wallscreens.core.kick").start()
        self.stay = patch("wallscreens.core.stay_now", return_value=(core.NONE, None)).start()
        self.push = patch("wallscreens.core._push_offline").start()
        self.addCleanup(patch.stopall)
        self.addCleanup(screens.reset)
        self.stefan = admin()
        self.sarah = admin("sarah", "Sarah")
        stays_with_ids()

    def in_admin_stay(self, key="stay-1", hours=48, rule_on=True):
        """An admin stay reconcile has seen, with the switch on: what a stay grant needs."""
        kind, st = stay(key, hours)
        core.set_rule(rule_on, self.stefan, self.stefan)
        last_stay(kind, st)
        return st

    def signed_in(self, wall, by=None, reason=ScreenLease.MANUAL, st=None):
        with Sent() as sent:
            grant = core.sign_in(wall.screen, by or self.stefan, by or self.stefan, reason, st)
        self.assertEqual(grant.state, ScreenGrant.PENDING, grant.detail)
        r = wall.redeem(sent.last_grant())
        self.assertEqual(r.status_code, 200, r.content)
        return grant


class GrantTests(WallTestCase):
    def test_happy_path_signs_the_webview_in_with_a_fresh_session(self):
        wall = Wall().boot()
        before = wall.session_key
        with Sent() as sent:
            grant = core.sign_in(wall.screen, self.stefan, self.stefan)
        self.assertEqual(grant.state, ScreenGrant.PENDING)
        # Only that page's own socket gets it.
        self.assertEqual([c for c, _ in sent.messages], [wall.channel])
        token = sent.last_grant()
        self.assertNotIn(token, json.dumps(list(ScreenGrant.objects.values()), default=str), "token stored only hashed")
        r = wall.redeem(token)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json(), {"ok": True, "name": "Stefan", "reason": "manual"})
        self.assertNotEqual(wall.session_key, before, "login() must cycle the session key")
        self.assertEqual(wall.user(), self.stefan)
        lease = wall.lease()
        self.assertEqual((lease.session_key, lease.principal, lease.reason), (wall.session_key, self.stefan, "manual"))
        self.assertIsNone(lease.expires, "a manual sign-in outside a stay has the normal lifetime")
        self.assertEqual(core.grant_status(grant.op).state, ScreenGrant.REDEEMED)
        # The old (pre-sign-in) session is gone.
        self.assertFalse(core._store().exists(before))

    def test_grant_goes_only_to_the_enrolled_screens_own_socket(self):
        wall = Wall().boot()
        other = Wall("Bunk room").boot()
        # A browser at the same address with no device, and a non-kiosk page with the same session.
        screens.hello("test.browser", IP, "x" * 32, kiosk=False, width=1920, height=1080)
        with Sent() as sent:
            core.sign_in(wall.screen, self.stefan, self.stefan)
        self.assertEqual([c for c, _ in sent.messages], [wall.channel])
        self.assertNotIn(other.channel, [c for c, _ in sent.messages])

    def test_offline_screen_gets_no_grant(self):
        wall = Wall()
        wall.check_in()
        with Sent() as sent:
            grant = core.sign_in(wall.screen, self.stefan, self.stefan)
        self.assertEqual(grant.state, ScreenGrant.OFFLINE)
        self.assertEqual(sent.messages, [])

    def test_a_page_from_another_address_is_not_usable(self):
        wall = Wall().boot()
        WallScreen.objects.filter(pk=wall.screen.pk).update(last_ip="10.0.0.9")
        wall.screen.refresh_from_db()
        with Sent() as sent:
            grant = core.sign_in(wall.screen, self.stefan, self.stefan)
        self.assertEqual((grant.state, grant.detail), (ScreenGrant.FAILED, "not ready"))
        self.assertEqual(sent.messages, [])

    def test_non_admin_principal_or_actor_is_refused(self):
        wall = Wall().boot()
        pat = guest_user()
        with Sent() as sent:
            self.assertEqual(core.sign_in(wall.screen, pat, self.stefan).state, ScreenGrant.FAILED)
            self.assertEqual(core.sign_in(wall.screen, self.stefan, pat).state, ScreenGrant.FAILED)
        self.assertEqual(sent.grants(), [])

    def test_already_signed_in_reports_who(self):
        wall = Wall().boot()
        self.signed_in(wall, self.sarah)
        with Sent():
            grant = core.sign_in(wall.screen, self.stefan, self.stefan)
        self.assertEqual((grant.state, grant.detail), (ScreenGrant.ALREADY, "Sarah"))

    def test_no_answer_in_15s_withdraws_the_grant(self):
        wall = Wall().boot()
        with Sent() as sent:
            grant = core.sign_in(wall.screen, self.stefan, self.stefan)
        later = timezone.now() + timedelta(seconds=16)
        self.assertEqual(core.grant_status(grant.op, later).state, ScreenGrant.NO_REPLY)
        # Withdrawn means it can't be used afterwards, even inside its 60 s.
        r = wall.redeem(sent.last_grant())
        self.assertEqual((r.status_code, r.json()["error"]), (409, "no_reply"))
        self.assertFalse(wall.user().is_authenticated)

    def test_the_page_going_away_settles_as_offline(self):
        wall = Wall().boot()
        with Sent():
            grant = core.sign_in(wall.screen, self.stefan, self.stefan)
        screens.gone(wall.channel)
        self.assertEqual(core.grant_status(grant.op).state, ScreenGrant.OFFLINE)

    def test_a_new_grant_cancels_the_pending_one(self):
        wall = Wall().boot()
        with Sent() as sent:
            core.sign_in(wall.screen, self.stefan, self.stefan)
            first = sent.last_grant()
            core.sign_in(wall.screen, self.stefan, self.stefan)
        r = wall.redeem(first)
        self.assertEqual(r.json()["error"], "cancelled")

    def test_audit_never_carries_the_token_or_session_key(self):
        wall = Wall().boot()
        with Sent() as sent:
            core.sign_in(wall.screen, self.stefan, self.sarah)
        token = sent.last_grant()
        old_key = wall.session_key
        wall.redeem(token)
        dump = json.dumps([str(v) for v in AuditEntry.objects.values()])
        for secret in (token, old_key, wall.session_key, wall.secret):
            self.assertNotIn(secret, dump)
        self.assertIn("Signed in Kitchen as Stefan (by Sarah)", dump)


class RedeemTests(WallTestCase):
    def grant(self, wall):
        with Sent() as sent:
            core.sign_in(wall.screen, self.stefan, self.stefan)
        return sent.last_grant()

    def test_replay_is_refused(self):
        wall = Wall().boot()
        token = self.grant(wall)
        self.assertEqual(wall.redeem(token).status_code, 200)
        wall.check_in()  # a valid CSRF token for the new session
        r = wall.redeem(token)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "redeemed"))

    def test_csrf_is_required(self):
        wall = Wall().boot()
        token = self.grant(wall)
        r = wall.client.post("/wall-screens/device/redeem/", data=json.dumps({"grant": token}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 403)
        self.assertFalse(wall.user().is_authenticated)

    def test_csrf_of_another_session_is_refused(self):
        wall = Wall().boot()
        token = self.grant(wall)
        other = wall.webview()
        wall.check_in(other)          # self.csrf is now the other session's
        r = wall.redeem(token)
        self.assertEqual(r.status_code, 403)

    def test_without_the_device_credential_nothing_happens(self):
        wall = Wall().boot()
        token = self.grant(wall)
        for auth in ("", f"BDH-Screen {wall.id}:{'x' * 43}", f"Bearer {wall.secret}", f"BDH-Screen {wall.id}"):
            r = wall.redeem(token, HTTP_AUTHORIZATION=auth)
            self.assertEqual(r.status_code, 401, auth)
        self.assertEqual(wall.redeem(token).status_code, 200, "the grant was still good")

    def test_another_screens_credential_is_refused(self):
        wall = Wall().boot()
        other = Wall("Bunk room").boot()
        token = self.grant(wall)
        r = other.redeem(token)
        self.assertEqual(r.json()["error"], "unknown")
        self.assertFalse(other.user().is_authenticated)

    def test_wrong_session_is_refused(self):
        """Another WebView/browser with the stolen grant and even the screen's credential."""
        wall = Wall().boot()
        token = self.grant(wall)
        thief = wall.webview()
        own_csrf = wall.csrf
        wall.check_in(thief)
        r = wall.redeem(token, client=thief)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "failed"))
        self.assertFalse(core.user_for_session(thief.cookies["sessionid"].value).is_authenticated)
        self.assertEqual(ScreenGrant.objects.get().detail, "wrong session")
        # And it is spent: the right session can't use it after.
        self.assertEqual(wall.redeem(token, csrf=own_csrf).json()["error"], "failed")

    def test_wrong_address_is_refused(self):
        wall = Wall().boot()
        token = self.grant(wall)
        r = wall.redeem(token, REMOTE_ADDR="10.9.9.9")
        self.assertEqual(r.json()["error"], "failed")
        self.assertEqual(ScreenGrant.objects.get().detail, "wrong address")

    def test_malformed_bodies(self):
        wall = Wall().boot()
        for body in ("", "[]", "{", json.dumps({"grant": 5}), json.dumps({"grant": "x"}), "x" * 5000):
            r = wall.client.post("/wall-screens/device/redeem/", data=body, content_type="application/json",
                                 HTTP_X_CSRFTOKEN=wall.csrf)
            self.assertEqual(r.status_code, 409, body[:20])
        self.assertFalse(wall.user().is_authenticated)

    def test_signout_between_issue_and_redeem_refuses(self):
        wall = Wall().boot()
        token = self.grant(wall)
        with Sent():
            core.sign_out(wall.screen, self.stefan)
        self.assertEqual(wall.redeem(token).json()["error"], "cancelled")
        self.assertFalse(wall.user().is_authenticated)

    def test_generation_bump_alone_refuses(self):
        """Even if the cancel were missed, a grant from before a sign-out can't be used after it."""
        wall = Wall().boot()
        token = self.grant(wall)
        ScreenLease.objects.filter(screen=wall.screen).update(generation=5)
        self.assertEqual(wall.redeem(token).json()["error"], "failed")
        self.assertEqual(ScreenGrant.objects.get().detail, "signed out meanwhile")

    def test_principal_demoted_before_redeem_is_refused(self):
        wall = Wall().boot()
        token = self.grant(wall)
        self.stefan.is_staff = False
        self.stefan.save()
        self.assertEqual(wall.redeem(token).json()["error"], "failed")
        self.assertFalse(wall.user().is_authenticated)

    def test_stay_grant_after_checkout_is_refused(self):
        wall = Wall().boot()
        st = self.in_admin_stay()
        with Sent() as sent:
            core.sign_in(wall.screen, self.stefan, None, ScreenLease.STAY, st)
        ScreenGrant.objects.update(stay_ends=timezone.now() - timedelta(seconds=1))
        self.assertEqual(wall.redeem(sent.last_grant()).json()["error"], "failed")


class ConcurrentRedeemTests(TransactionTestCase):
    """Two redemptions at once, and a redemption racing a sign-out: the lease row lock decides."""

    def setUp(self):
        screens.reset()
        self.addCleanup(screens.reset)
        patch("wallscreens.core.kick").start()
        patch("wallscreens.core.stay_now", return_value=(core.NONE, None)).start()
        self.addCleanup(patch.stopall)
        self.stefan = admin()

    def test_concurrent_redemption_signs_in_once(self):
        wall = Wall().boot()
        with Sent() as sent:
            core.sign_in(wall.screen, self.stefan, self.stefan)
        token = sent.last_grant()
        results = []
        start = threading.Barrier(2)

        def go():
            try:
                start.wait()
                results.append(wall.redeem(token).status_code)
            finally:
                connection.close()

        threads = [threading.Thread(target=go) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results), [200, 409])
        self.assertEqual(ScreenGrant.objects.get().state, ScreenGrant.REDEEMED)

    def test_redeem_waiting_on_a_signout_is_refused(self):
        wall = Wall().boot()
        with Sent() as sent:
            core.sign_in(wall.screen, self.stefan, self.stefan)
        token = sent.last_grant()
        locked = threading.Event()
        result = {}

        def sign_out():
            try:
                with Sent(), transaction.atomic():
                    ScreenLease.objects.select_for_update().get(screen=wall.screen)
                    locked.set()
                    time.sleep(0.6)
                    core.sign_out(wall.screen, self.stefan)
            finally:
                connection.close()

        def redeem():
            try:
                locked.wait(5)
                result["r"] = wall.redeem(token)
            finally:
                connection.close()

        a, b = threading.Thread(target=sign_out), threading.Thread(target=redeem)
        a.start()
        b.start()
        a.join()
        b.join()
        self.assertEqual(result["r"].status_code, 409, result["r"].content)
        lease = ScreenLease.objects.get(screen=wall.screen)
        self.assertEqual(lease.session_key, "")
        self.assertFalse(core.user_for_session(wall.session_key).is_authenticated)


class LeaseTests(WallTestCase):
    def test_expired_lease_signs_out_on_next_request_even_after_a_restart(self):
        """Checkout passed while the hub was down: nothing ran at checkout, the next request is a guest."""
        wall = Wall().boot()
        st = self.in_admin_stay()
        self.signed_in(wall, reason=ScreenLease.STAY, st=st)
        self.assertEqual(wall.lease().expires, st["checkout"])
        ScreenLease.objects.filter(screen=wall.screen).update(expires=timezone.now() - timedelta(minutes=1))
        screens.reset()   # "restart": no live state survives
        r = wall.client.get("/settings/wall-screens/")
        self.assertEqual(r.status_code, 302, "an expired stay sign-in is a guest at once")
        self.assertFalse(wall.user().is_authenticated)

    def test_reconcile_ends_expired_leases(self):
        wall = Wall().boot()
        st = self.in_admin_stay()
        self.signed_in(wall, reason=ScreenLease.STAY, st=st)
        key = wall.session_key
        ScreenLease.objects.filter(screen=wall.screen).update(expires=timezone.now() - timedelta(minutes=1))
        self.stay.return_value = (core.UNKNOWN, None)   # even with Stays down
        with Sent() as sent:
            core.reconcile()
        self.assertEqual(wall.lease().session_key, "")
        self.assertFalse(core._store().exists(key))
        self.assertTrue(sent.signouts(wall.channel))

    def test_offline_signout_ends_the_session_now(self):
        wall = Wall().boot()
        self.signed_in(wall)
        key = wall.session_key
        screens.reset()   # the screen went offline
        with Sent() as sent:
            self.assertTrue(core.sign_out(wall.screen, self.stefan))
        self.assertEqual(sent.messages, [])
        self.assertFalse(core._store().exists(key))
        # When it comes back with its old cookie it is a guest.
        self.assertFalse(core.user_for_session(key).is_authenticated)
        r = wall.client.get("/settings/wall-screens/")
        self.assertEqual(r.status_code, 302)

    def test_a_stolen_cookie_of_a_superseded_session_is_not_signed_in(self):
        """A session marked with the screen that isn't the lease's is a guest (lease_allows)."""
        wall = Wall().boot()
        self.signed_in(wall)
        store = core._store()
        store[core.SESSION_DEVICE] = wall.id
        store["_auth_user_id"] = str(self.stefan.pk)
        store["_auth_user_backend"] = core.BACKEND
        store["_auth_user_hash"] = self.stefan.get_session_auth_hash()
        store.create()
        self.assertFalse(core.user_for_session(store.session_key).is_authenticated)

    def test_sessions_without_a_screen_are_untouched(self):
        c = Client()
        self.assertTrue(c.login(username="stefan", password="pw-stefan"))
        self.assertTrue(core.user_for_session(c.cookies["sessionid"].value).is_authenticated)
        self.assertEqual(c.get("/settings/wall-screens/").status_code, 200)

    def test_password_sign_in_at_the_screen_is_adopted(self):
        wall = Wall().boot()
        r = wall.client.post("/accounts/login/", {"username": "sarah", "password": "pw-sarah"},
                             HTTP_X_CSRFTOKEN=wall.csrf)
        self.assertIn(r.status_code, (200, 302))
        lease = wall.lease()
        self.assertEqual((lease.session_key, lease.principal, lease.reason),
                         (wall.session_key, self.sarah, ScreenLease.LOCAL))
        self.assertEqual(wall.user(), self.sarah)

    def test_sign_out_at_the_screen_clears_the_lease(self):
        wall = Wall().boot()
        self.signed_in(wall)
        gen = wall.lease().generation
        wall.check_in()  # login() rotated the CSRF token
        r = wall.client.post("/accounts/logout/", HTTP_X_CSRFTOKEN=wall.csrf)
        self.assertIn(r.status_code, (200, 302))
        lease = wall.lease()
        self.assertEqual(lease.session_key, "")
        self.assertGreater(lease.generation, gen)


class RuleTests(WallTestCase):
    """The admin-stay switch: Stays transitions, vetoes and stale data."""

    def setUp(self):
        super().setUp()
        core.set_rule(True, self.stefan, self.stefan)

    def test_admin_stay_signs_online_screens_in_and_holds_them_to_checkout(self):
        wall = Wall().boot()
        self.stay.return_value = stay()
        with Sent() as sent:
            done = core.reconcile()
        self.assertEqual(done["granted"], 1)
        r = wall.redeem(sent.last_grant())
        self.assertEqual(r.json()["reason"], "stay")
        lease = wall.lease()
        self.assertEqual((lease.reason, lease.stay_id, lease.expires),
                         ("stay", "stay-1", self.stay.return_value[1]["checkout"]))
        self.assertIsNone(lease.actor)

    def test_switch_off_issues_nothing(self):
        Wall().boot()
        core.set_rule(False, self.stefan, self.stefan)
        self.stay.return_value = stay()
        with Sent() as sent:
            core.reconcile()
        self.assertEqual(sent.grants(), [])

    def test_offline_screen_gets_a_push_not_a_grant(self):
        wall = Wall()
        wall.check_in()
        self.stay.return_value = stay()
        with Sent() as sent:
            core.reconcile()
        self.assertEqual(sent.grants(), [])
        self.push.assert_called_once()

    def test_existing_sign_in_is_adopted_into_the_stay(self):
        wall = Wall().boot()
        self.signed_in(wall, self.sarah)
        self.stay.return_value = stay()
        with Sent() as sent:
            done = core.reconcile()
        self.assertEqual(sent.grants(), [])
        self.assertEqual(done["adopted"], 1)
        lease = wall.lease()
        self.assertEqual((lease.principal, lease.stay_id, lease.expires),
                         (self.sarah, "stay-1", self.stay.return_value[1]["checkout"]))

    def test_manual_signout_sticks_across_reconnects_for_this_stay(self):
        wall = Wall().boot()
        self.stay.return_value = stay()
        with Sent() as sent:
            core.reconcile()
        wall.redeem(sent.last_grant())
        with Sent():
            core.sign_out(wall.screen, self.stefan, veto_stay=core.current_admin_stay_key())
        # The page reloads and reconnects, the tick runs: still signed out.
        screens.reset()
        wall.check_in()
        wall.connect("test.chan.again")
        with Sent() as sent:
            core.reconcile()
            core.reconcile()
        self.assertEqual(sent.grants(), [])
        # The next admin stay signs it in again.
        self.stay.return_value = stay("stay-2")
        with Sent() as sent:
            core.reconcile()
        self.assertEqual(len(sent.grants()), 1)

    def test_signout_view_vetoes_the_current_stay(self):
        wall = Wall().boot()
        self.stay.return_value = stay()
        with Sent() as sent:
            core.reconcile()
        wall.redeem(sent.last_grant())
        c = Client()
        c.login(username="stefan", password="pw-stefan")
        with Sent():
            r = c.post(f"/settings/wall-screens/{wall.id}/sign-out/")
        self.assertEqual(r.json()["was_in"], True)
        self.assertEqual(wall.lease().vetoed_stay_id, "stay-1")

    def test_admin_to_admin_rolls_over(self):
        wall = Wall().boot()
        self.stay.return_value = stay("stay-1")
        with Sent() as sent:
            core.reconcile()
        wall.redeem(sent.last_grant())
        first_key = wall.session_key
        self.stay.return_value = stay("stay-2", hours=72)
        with Sent() as sent:
            done = core.reconcile()
        self.assertEqual(done["signed_out"], 1)
        self.assertFalse(core._store().exists(first_key))
        self.assertTrue(sent.signouts(wall.channel))
        # Signed in again for the new stay, ending at its checkout.
        self.assertEqual(len(sent.grants()), 1)

    def test_admin_to_guest_signs_everyone_out_including_by_hand(self):
        a, b = Wall().boot(), Wall("Bunk room").boot()
        self.stay.return_value = stay("stay-1")
        with Sent() as sent:
            core.reconcile()
        a.redeem(sent.grants(a.channel)[0])
        b.redeem(sent.grants(b.channel)[0])
        self.stay.return_value = stay("guest-9", admin_stay=False)
        with Sent() as sent:
            done = core.reconcile()
        self.assertEqual(done["signed_out"], 2)
        self.assertFalse(a.user().is_authenticated)
        self.assertFalse(b.user().is_authenticated)
        self.assertEqual(sent.grants(), [])

    def test_guest_stay_signs_out_with_the_switch_off_too(self):
        wall = Wall().boot()
        core.set_rule(False, self.stefan, self.stefan)
        self.signed_in(wall)
        self.stay.return_value = stay("guest-9", admin_stay=False)
        with Sent():
            core.reconcile()
        self.assertFalse(wall.user().is_authenticated)

    def test_guest_stay_signs_out_once_not_every_tick(self):
        wall = Wall().boot()
        self.stay.return_value = stay("guest-9", admin_stay=False)
        with Sent():
            core.reconcile()
        self.signed_in(wall)    # an admin signs a screen in during the guest stay, on purpose
        with Sent():
            core.reconcile()
        self.assertTrue(wall.user().is_authenticated)

    def test_unknown_stays_never_sign_in_or_out(self):
        wall = Wall().boot()
        other = Wall("Bunk room").boot()
        self.signed_in(other)
        for value in [(core.UNKNOWN, None)]:
            self.stay.return_value = value
            with Sent() as sent:
                core.reconcile()
            self.assertEqual(sent.grants(), [])
            self.assertEqual(sent.signouts(), [])
        self.assertTrue(other.user().is_authenticated)
        self.assertFalse(wall.user().is_authenticated)

    def test_unknown_after_admin_stay_keeps_the_lease_to_its_checkout(self):
        wall = Wall().boot()
        self.stay.return_value = stay()
        with Sent() as sent:
            core.reconcile()
        wall.redeem(sent.last_grant())
        self.stay.return_value = (core.UNKNOWN, None)
        with Sent() as sent:
            core.reconcile()
        self.assertTrue(wall.user().is_authenticated)
        self.assertEqual(core.current_admin_stay_key(), "stay-1", "a failed lookup isn't a transition")

    def test_switch_on_with_non_admin_user_issues_nothing(self):
        Wall().boot()
        pat = guest_user()
        core.set_rule(True, pat, self.stefan)
        self.stay.return_value = stay()
        with Sent() as sent:
            core.reconcile()
        self.assertEqual(sent.grants(), [])


class StayNowTests(TestCase):
    """Stays input, strictly: fresh, stable id, tz-aware, finite, arrival <= now < checkout."""

    def spec(self):
        from types import SimpleNamespace

        return [SimpleNamespace(id="stays", stay="stays.hooks:stay")]

    def run_with(self, entry, now=None):
        results = {("stay", "stays"): entry} if entry is not None else {}
        with patch("hub.modes.plugins", return_value=self.spec()), \
                patch("hub.status._gather", return_value=results):
            return core.stay_now(now)

    def value(self, **kw):
        now = timezone.now()
        v = {"id": "s-1", "guest": "", "admin": True,
             "arrival": now - timedelta(hours=1), "checkout": now + timedelta(days=1)}
        v.update(kw)
        return {"value": v, "updated": time.time(), "stale": False}

    def test_admin_and_guest(self):
        self.assertEqual(self.run_with(self.value())[0], core.ADMIN)
        self.assertEqual(self.run_with(self.value(admin=False))[0], core.GUEST)
        self.assertEqual(self.run_with(self.value(admin="yes"))[0], core.GUEST, "only True is an admin stay")

    def test_no_stay(self):
        self.assertEqual(self.run_with({"value": None, "updated": time.time(), "stale": False}),
                         (core.NONE, None))
        future = self.value(arrival=timezone.now() + timedelta(hours=2), checkout=timezone.now() + timedelta(days=2))
        self.assertEqual(self.run_with(future)[0], core.NONE)

    def test_stale_failed_or_malformed_is_unknown(self):
        from datetime import datetime

        now = timezone.now()
        cases = {
            "missing": None,
            "stale": dict(self.value(), stale=True),
            "old": dict(self.value(), updated=time.time() - 3600),
            "no updated": {"value": self.value()["value"], "stale": False},
            "not a dict": {"value": "admin", "updated": time.time(), "stale": False},
            "naive": self.value(arrival=datetime.now() - timedelta(hours=1)),
            "string": self.value(checkout="2099-01-01T00:00:00Z"),
            "backwards": self.value(arrival=now + timedelta(days=1), checkout=now - timedelta(hours=1)),
            "infinite": self.value(checkout=None),
        }
        for name, entry in cases.items():
            self.assertEqual(self.run_with(entry)[0], core.UNKNOWN, name)

    def test_admin_stay_without_a_stable_id_is_noid(self):
        for name, sid in (("no id", None), ("blank", "  "), ("long", "x" * 65), ("not a string", 42)):
            kind, st = self.run_with(self.value(id=sid))
            self.assertEqual(kind, core.NOID, name)
            self.assertEqual(st["key"], "", name)

    def test_guest_stay_without_an_id_gets_a_key_from_its_arrival(self):
        entry = self.value(id=None, admin=False)
        kind, st = self.run_with(entry)
        self.assertEqual(kind, core.GUEST)
        self.assertEqual(st["key"], "guest-at:" + entry["value"]["arrival"].isoformat())

    def test_lookup_raising_is_unknown(self):
        with patch("hub.modes.plugins", return_value=self.spec()), \
                patch("hub.status._gather", side_effect=RuntimeError("down")):
            self.assertEqual(core.stay_now()[0], core.UNKNOWN)

    def test_no_stays_app_is_unknown(self):
        with patch("hub.modes.plugins", return_value=[]):
            self.assertEqual(core.stay_now()[0], core.UNKNOWN)


class EnforcementTests(WallTestCase):
    """After expiry or sign-out: the app proxy, the sockets and the voice screen check all see a guest."""

    def expire(self, wall):
        ScreenLease.objects.filter(screen=wall.screen).update(expires=timezone.now() - timedelta(seconds=1))
        visitor.clear()

    def test_proxy_principal_after_expiry(self):
        wall = Wall().boot()
        self.signed_in(wall)
        self.assertTrue(visitor.user_for_session(wall.session_key).is_authenticated)
        self.assertTrue(visitor.for_session(wall.session_key, "hub.local").get("staff"))
        self.expire(wall)
        self.assertFalse(visitor.user_for_session(wall.session_key).is_authenticated)
        self.assertFalse(visitor.for_session(wall.session_key, "hub.local").get("staff", False))
        p = visitor.principal(wall.session_key, "hub.local")
        self.assertFalse(p.ident.get("staff", False))

    def test_screen_staff_check_after_signout(self):
        wall = Wall().boot()
        self.signed_in(wall)
        screens.hello("test.after", IP, wall.session_key, kiosk=True, width=1920, height=1080, device=wall.id)
        conn = screens.channel_screen("test.after")
        self.assertTrue(screens.signed_in_staff(conn))
        self.expire(wall)
        self.assertFalse(screens.signed_in_staff(conn))

    def test_alerts_socket_admin_check_after_expiry(self):
        from hub.alerts import AlertConsumer

        wall = Wall().boot()
        self.signed_in(wall)
        consumer = AlertConsumer()
        consumer.scope = {"session": core._store(wall.session_key)}
        self.assertTrue(consumer._signed_in_admin_now())
        self.expire(wall)
        self.assertFalse(consumer._signed_in_admin_now())

    def test_lease_guard_demotes_a_socket_opened_after_expiry(self):
        from asgiref.sync import async_to_sync

        from wallscreens.middleware import LeaseGuard

        wall = Wall().boot()
        self.signed_in(wall)
        self.expire(wall)
        seen = {}

        async def inner(scope, receive, send):
            seen["user"] = scope["user"]

        # database_sync_to_async closes "old" connections, which would close
        # the TestCase's transaction connection.
        with patch("channels.db.close_old_connections"):
            scope = {"type": "websocket", "session": core._store(wall.session_key), "user": self.stefan}
            async_to_sync(LeaseGuard(inner))(scope, None, None)
            self.assertIsInstance(seen["user"], AnonymousUser)
            # A socket of an ordinary session is left alone.
            ordinary = core._store()
            ordinary["x"] = 1
            ordinary.save()
            scope = {"type": "websocket", "session": core._store(ordinary.session_key), "user": self.stefan}
            async_to_sync(LeaseGuard(inner))(scope, None, None)
            self.assertEqual(seen["user"], self.stefan)


    def test_an_expired_http_request_before_the_tick_still_tells_the_screen(self):
        # Checkout passed; the screen's page fetches something before the tick runs.
        wall = Wall().boot()
        self.signed_in(wall)
        key = wall.session_key
        ScreenLease.objects.filter(screen=wall.screen).update(expires=timezone.now() - timedelta(seconds=1))
        with Sent() as sent:
            r = wall.client.get("/")
        self.assertFalse(r.wsgi_request.user.is_authenticated)
        self.assertEqual([m["why"] for m in sent.signouts(wall.channel)], ["expired"],
                         "the open page is told to reload to the guest view")
        self.assertEqual(wall.lease().session_key, "")
        self.assertFalse(core._store().exists(key))
        self.assertTrue(AuditEntry.objects.filter(op="wall_signout", allowed=True).exists())
        # The tick after it has nothing left to do and doesn't tell the screen again.
        with Sent() as sent:
            done = core.reconcile()
        self.assertEqual((done["expired"], sent.signouts()), (0, []))

    def test_a_live_lease_isnt_touched_by_a_request(self):
        wall = Wall().boot()
        self.signed_in(wall)
        with Sent() as sent:
            r = wall.client.get("/")
        self.assertTrue(r.wsgi_request.user.is_authenticated)
        self.assertEqual(sent.signouts(), [])

    def test_a_check_in_without_the_leases_session_ends_it(self):
        # The app redeemed for a page that had gone and didn't install the cookie:
        # its next check-in carries the old cookie, so nobody holds the lease's session.
        wall = Wall().boot()
        pre = wall.session_key
        with Sent() as sent:
            core.sign_in(wall.screen, self.stefan, self.stefan)
        self.assertEqual(wall.redeem(sent.last_grant()).status_code, 200)
        signed = wall.session_key
        wall.client.cookies["sessionid"] = pre
        self.assertEqual(wall.check_in().status_code, 200)
        self.assertEqual(wall.lease().session_key, "")
        self.assertFalse(core._store().exists(signed))
        self.assertFalse(wall.user().is_authenticated)

class VoiceTests(TestCase):
    def test_only_settings_and_the_rule_issue_grants(self):
        """The voice assistant can't sign a screen in: no tool, op or other module calls sign_in."""
        import pathlib
        import re

        from django.conf import settings

        root = pathlib.Path(settings.BASE_DIR)
        callers = set()
        for path in root.rglob("*.py"):
            parts = path.relative_to(root).parts
            if "tests" in parts or parts[0] in ("apps", "node_modules", ".venv") or "migrations" in parts:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            if re.search(r"\bcore\.sign_in\(|\bsign_in\(screen", text):
                callers.add(str(path.relative_to(root)).replace("\\", "/"))
        self.assertEqual(callers, {"wallscreens/views.py", "wallscreens/core.py"})

    def test_no_hub_tool_mentions_wall_screens(self):
        import pathlib

        from django.conf import settings

        text = (pathlib.Path(settings.BASE_DIR) / "hub" / "tools.py").read_text(encoding="utf-8")
        self.assertNotIn("wallscreens", text)


class RedeemRechecksTests(WallTestCase):
    """Under the redemption's lease lock the grant must still fit: the same live page and
    session, and for a stay grant the same switch, account and stay, and no veto."""

    def grant(self, wall, st=None):
        stay_grant = st is not None
        with Sent() as sent:
            g = core.sign_in(wall.screen, self.stefan, None if stay_grant else self.stefan,
                             ScreenLease.STAY if stay_grant else ScreenLease.MANUAL, st)
        self.assertEqual(g.state, ScreenGrant.PENDING, g.detail)
        return g, sent.last_grant()

    def assert_refused(self, wall, g, token, state, detail):
        r = wall.redeem(token)
        self.assertNotEqual(r.status_code, 200, r.content)
        self.assertFalse(wall.user().is_authenticated)
        g.refresh_from_db()
        self.assertEqual((g.state, g.detail), (state, detail))
        self.assertEqual(wall.lease().session_key, "")

    def test_the_page_is_no_longer_connected(self):
        wall = Wall().boot()
        g, token = self.grant(wall)
        with patch("hub.screens.channel_screen", return_value=None):
            self.assert_refused(wall, g, token, ScreenGrant.FAILED, "connection changed")

    def test_the_socket_now_belongs_to_another_session(self):
        wall = Wall().boot()
        g, token = self.grant(wall)
        wall.connect(wall.channel, session_key="x" * 32)   # same channel, said hello again with another cookie
        self.assert_refused(wall, g, token, ScreenGrant.FAILED, "connection changed")

    def test_the_socket_now_belongs_to_another_screen(self):
        wall, other = Wall().boot(), Wall("Bunk room").boot()
        g, token = self.grant(wall)
        screens.hello(wall.channel, IP, wall.session_key, kiosk=True, width=1920, height=1080, device=other.id)
        self.assert_refused(wall, g, token, ScreenGrant.FAILED, "connection changed")

    def test_switch_off_withdraws_a_stay_grant(self):
        wall = Wall().boot()
        st = self.in_admin_stay()
        g, token = self.grant(wall, st)
        core.set_rule(False, self.stefan, self.stefan)
        g.refresh_from_db()
        self.assertEqual((g.state, g.detail), (ScreenGrant.CANCELLED, "switch changed"))
        self.assertNotEqual(wall.redeem(token).status_code, 200)
        self.assertFalse(wall.user().is_authenticated)

    def test_switch_off_is_checked_at_redemption_too(self):
        # The rule changed without set_rule's withdrawal (e.g. a race): the lock-time check refuses.
        wall = Wall().boot()
        st = self.in_admin_stay()
        g, token = self.grant(wall, st)
        core._save_setting(core.RULE_KEY, {"on": False, "user": self.stefan.pk})
        self.assert_refused(wall, g, token, ScreenGrant.CANCELLED, "switch changed")

    def test_account_change_withdraws_and_is_checked(self):
        wall = Wall().boot()
        st = self.in_admin_stay()
        g, token = self.grant(wall, st)
        core.set_rule(True, self.sarah, self.stefan)
        g.refresh_from_db()
        self.assertEqual((g.state, g.detail), (ScreenGrant.CANCELLED, "switch changed"))
        # And at redemption, if only the setting changed.
        g2, token2 = self.grant(wall, st)   # principal Stefan, rule now Sarah
        self.assert_refused(wall, g2, token2, ScreenGrant.CANCELLED, "switch changed")

    def test_stays_source_switched_between_issue_and_redeem(self):
        # Stays went to a source without stay ids after the grant was sent; no tick ran since.
        wall = Wall().boot()
        st = self.in_admin_stay()
        g, token = self.grant(wall, st)
        stays_with_ids(False)
        self.assert_refused(wall, g, token, ScreenGrant.CANCELLED, "stays source changed")

    def test_a_grant_by_hand_doesnt_need_stay_ids(self):
        wall = Wall().boot()
        g, token = self.grant(wall)
        stays_with_ids(False)
        self.assertEqual(wall.redeem(token).status_code, 200)

    def test_the_stay_changed_before_redemption(self):
        wall = Wall().boot()
        st = self.in_admin_stay()
        g, token = self.grant(wall, st)
        last_stay(*stay("stay-2"))
        self.assert_refused(wall, g, token, ScreenGrant.CANCELLED, "stay changed")

    def test_vetoed_before_redemption(self):
        wall = Wall().boot()
        st = self.in_admin_stay()
        g, token = self.grant(wall, st)
        ScreenLease.objects.filter(screen=wall.screen).update(vetoed_stay_id="stay-1")
        self.assert_refused(wall, g, token, ScreenGrant.CANCELLED, "signed out by hand")

    def test_guest_arrival_withdraws_a_grant_made_by_hand(self):
        wall = Wall().boot()
        g, token = self.grant(wall)
        self.stay.return_value = stay("guest-9", admin_stay=False)
        with Sent():
            core.reconcile()
        g.refresh_from_db()
        self.assertEqual(g.state, ScreenGrant.CANCELLED)
        self.assertNotEqual(wall.redeem(token).status_code, 200)
        self.assertFalse(wall.user().is_authenticated)

    def test_stay_end_withdraws_a_stay_grant_but_not_one_by_hand(self):
        wall, other = Wall().boot(), Wall("Bunk room").boot()
        st = self.in_admin_stay()
        g, token = self.grant(wall, st)
        g2, token2 = self.grant(other)
        self.stay.return_value = (core.NONE, None)
        with Sent():
            core.reconcile()
        g.refresh_from_db()
        g2.refresh_from_db()
        self.assertEqual((g.state, g2.state), (ScreenGrant.CANCELLED, ScreenGrant.PENDING))
        self.assertEqual(other.redeem(token2).status_code, 200)


class StayLifetimeTests(WallTestCase):
    """How long a sign-in lasts around admin stays."""

    def test_a_confirmed_end_signs_stay_sign_ins_out_at_once(self):
        wall = Wall().boot()
        core.set_rule(True, self.stefan, self.stefan)
        self.stay.return_value = stay()
        with Sent() as sent:
            core.reconcile()
        wall.redeem(sent.last_grant())
        self.assertTrue(wall.user().is_authenticated)
        # The stay was cut short or cancelled: Stays answers fresh, with no stay.
        self.stay.return_value = (core.NONE, None)
        with Sent() as sent:
            done = core.reconcile()
        self.assertEqual(done["signed_out"], 1)
        self.assertFalse(wall.user().is_authenticated)
        self.assertTrue(sent.signouts(wall.channel))

    def test_stays_unavailable_keeps_the_stored_end(self):
        wall = Wall().boot()
        core.set_rule(True, self.stefan, self.stefan)
        self.stay.return_value = stay()
        with Sent() as sent:
            core.reconcile()
        wall.redeem(sent.last_grant())
        ends = wall.lease().expires
        for value in ((core.UNKNOWN, None), (core.NOID, {"key": ""})):
            self.stay.return_value = value
            with Sent():
                core.reconcile()
            self.assertTrue(wall.user().is_authenticated)
            self.assertEqual(wall.lease().expires, ends)

    def test_a_sign_in_by_hand_during_an_admin_stay_ends_with_it(self):
        wall = Wall().boot()
        self.stay.return_value = stay()
        with Sent():
            core.reconcile()           # switch off: nothing signs in, but the stay is known
        self.signed_in(wall, self.sarah)
        lease = wall.lease()
        self.assertEqual((lease.reason, lease.stay_id, lease.expires),
                         (ScreenLease.MANUAL, "stay-1", self.stay.return_value[1]["checkout"]),
                         "the checkout is its end from the start, not from the next tick")
        self.stay.return_value = (core.NONE, None)
        with Sent():
            core.reconcile()
        self.assertFalse(wall.user().is_authenticated)

    def test_a_password_sign_in_at_the_screen_during_an_admin_stay_ends_with_it(self):
        wall = Wall().boot()
        self.stay.return_value = stay()
        with Sent():
            core.reconcile()
        wall.client.post("/accounts/login/", {"username": "sarah", "password": "pw-sarah"},
                         HTTP_X_CSRFTOKEN=wall.csrf)
        lease = wall.lease()
        self.assertEqual((lease.reason, lease.stay_id, lease.expires),
                         (ScreenLease.LOCAL, "stay-1", self.stay.return_value[1]["checkout"]))

    def test_a_moved_checkout_moves_the_end(self):
        wall = Wall().boot()
        core.set_rule(True, self.stefan, self.stefan)
        self.stay.return_value = stay(hours=48)
        with Sent() as sent:
            core.reconcile()
        wall.redeem(sent.last_grant())
        later = stay(hours=96)
        self.stay.return_value = later
        with Sent() as sent:
            core.reconcile()
        self.assertEqual(sent.signouts(), [], "the same stay: no sign-out")
        self.assertEqual(wall.lease().expires, later[1]["checkout"])
        self.assertEqual(core.admin_stay_ends()[1], later[1]["checkout"])

    def test_signing_out_at_the_screen_vetoes_the_stay(self):
        wall = Wall().boot()
        core.set_rule(True, self.stefan, self.stefan)
        self.stay.return_value = stay()
        with Sent() as sent:
            core.reconcile()
        wall.redeem(sent.last_grant())
        wall.check_in()   # login() rotated the CSRF token
        r = wall.client.post("/accounts/logout/", HTTP_X_CSRFTOKEN=wall.csrf)
        self.assertIn(r.status_code, (200, 302))
        self.assertEqual(wall.lease().vetoed_stay_id, "stay-1")
        # The page reloads and reconnects; the tick runs: it stays out for this stay.
        screens.reset()
        wall.check_in()
        wall.connect("test.chan.after")
        with Sent() as sent:
            core.reconcile()
            core.reconcile()
        self.assertEqual(sent.grants(), [])

    def test_admin_to_admin_rollover_signs_in_again_on_the_new_session(self):
        wall = Wall().boot()
        core.set_rule(True, self.stefan, self.stefan)
        self.stay.return_value = stay("stay-1")
        with Sent() as sent:
            core.reconcile()
        wall.redeem(sent.last_grant())
        first_key = wall.session_key
        nxt = stay("stay-2", hours=72)
        self.stay.return_value = nxt
        with Sent() as sent:
            core.reconcile()
        self.assertFalse(core._store().exists(first_key))
        self.assertTrue(sent.signouts(wall.channel))
        # The page reloads into the guest view: its old socket goes, a new session checks in
        # and connects, and the screen is signed in for the new stay.
        screens.gone(wall.channel)
        wall.check_in()
        self.assertNotEqual(wall.session_key, first_key)
        wall.connect("test.chan.rollover")
        with Sent() as sent:
            core.reconcile()
        self.assertEqual(len(sent.grants("test.chan.rollover")), 1)
        r = wall.redeem(sent.grants("test.chan.rollover")[0])
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(wall.user(), self.stefan)
        lease = wall.lease()
        self.assertEqual((lease.reason, lease.stay_id, lease.expires),
                         (ScreenLease.STAY, "stay-2", nxt[1]["checkout"]))


    def test_rollover_ends_every_sign_in_held_to_the_old_stay(self):
        """A->B ends what was held to A, however it signed in: sent for the stay,
        by hand, or a password at the screen, the last two adopted into A."""
        core.set_rule(True, self.stefan, self.stefan)
        by_rule, by_hand, by_password = Wall("Kitchen").boot(), Wall("Loft").boot(), Wall("Mudroom").boot()
        # Before the stay: one signed in from Settings, one with a password at the screen.
        self.signed_in(by_hand, self.sarah)
        by_password.client.post("/accounts/login/", {"username": "sarah", "password": "pw-sarah"},
                                HTTP_X_CSRFTOKEN=by_password.csrf)
        self.assertEqual(by_password.lease().reason, ScreenLease.LOCAL)
        self.stay.return_value = stay("stay-1")
        with Sent() as sent:
            core.reconcile()
        self.assertEqual(by_rule.redeem(sent.grants(by_rule.channel)[0]).status_code, 200)
        walls = (by_rule, by_hand, by_password)
        self.assertEqual([w.lease().stay_id for w in walls], ["stay-1"] * 3, "adopted into stay A")
        self.assertEqual([w.lease().reason for w in walls],
                         [ScreenLease.STAY, ScreenLease.MANUAL, ScreenLease.LOCAL])
        old = [w.session_key for w in walls]
        self.stay.return_value = stay("stay-2", hours=72)
        with Sent() as sent:
            core.reconcile()
        for wall, key in zip(walls, old):
            name = wall.screen.name
            self.assertFalse(core._store().exists(key), name)
            self.assertFalse(core.user_for_session(key).is_authenticated, name)
            self.assertTrue(sent.signouts(wall.channel), name)
            # The old cookie is turned away.
            r = wall.client.get("/")
            self.assertFalse(r.wsgi_request.user.is_authenticated, name)
            self.assertNotEqual(wall.lease().session_key, key, name)

class NoStableIdTests(WallTestCase):
    """Fail closed when Stays can't tell one stay from the next."""

    def test_admin_stay_without_an_id_signs_nothing_in(self):
        Wall().boot()
        core.set_rule(True, self.stefan, self.stefan)
        kind, st = stay()
        self.stay.return_value = (core.NOID, {**st, "key": ""})
        with Sent() as sent:
            core.reconcile()
        self.assertEqual(sent.grants(), [])
        self.assertEqual(core.last_seen_stay()["kind"], core.NOID)
        self.assertEqual(core.current_admin_stay_key(), "")

    def test_stays_source_without_ids_signs_nothing_in(self):
        Wall().boot()
        stays_with_ids(False)
        core.set_rule(True, self.stefan, self.stefan)
        self.stay.return_value = stay()
        with Sent() as sent:
            core.reconcile()
        self.assertEqual(sent.grants(), [])
        stays_with_ids(True)
        with Sent() as sent:
            core.reconcile()
        self.assertEqual(len(sent.grants()), 1, "control: with ids it would")

    def test_no_source_setting_is_no_ids(self):
        from hub_settings.models import AppSetting

        AppSetting.objects.filter(app_id=core.STAYS_APP).delete()
        self.assertFalse(core.stay_ids_ok())

    def test_a_guest_stay_without_an_id_still_signs_everyone_out(self):
        wall = Wall().boot()
        self.signed_in(wall)
        now = timezone.now()
        self.stay.return_value = (core.GUEST, {"key": "guest-at:" + (now - timedelta(hours=1)).isoformat(),
                                               "arrival": now - timedelta(hours=1),
                                               "checkout": now + timedelta(days=2), "guest": "Pat"})
        with Sent():
            core.reconcile()
        self.assertFalse(wall.user().is_authenticated)


class StaysContractTests(WallTestCase):
    """stay_now against what the installed Stays app really sends: the SDK serialises its
    Stay, the app runtime sends it as JSON, and the hub's remote hook parses it back."""

    def setUp(self):
        super().setUp()
        from django.core.cache import cache

        cache.clear()
        self.addCleanup(cache.clear)
        patch.stopall()   # the real stay_now this time
        self.addCleanup(patch.stopall)
        patch("wallscreens.core.kick").start()
        patch("wallscreens.core._push_offline").start()

    def through_the_app(self, stay_obj):
        from types import SimpleNamespace

        from bdh_sdk.hooks import stay_value
        from django.core.serializers.json import DjangoJSONEncoder

        wire = json.loads(json.dumps(stay_value(stay_obj), cls=DjangoJSONEncoder))
        spec = SimpleNamespace(id="stays", stay="remote:stays:stay")
        with patch("hub.modes.plugins", return_value=[spec]), \
                patch("broker.remote.call_hook", return_value=wire) as hook:
            out = core.stay_now()
        self.assertTrue(hook.called)
        return out

    def booking(self, **kw):
        from bdh_sdk.plugins import Stay

        now = timezone.now()
        args = dict(guest="Stefan", arrival=now - timedelta(hours=2), checkout=now + timedelta(days=2), admin=True)
        args.update(kw)
        return Stay(**args)

    def test_the_app_source_with_ids_is_an_admin_stay(self):
        kind, st = self.through_the_app(self.booking(id="42"))
        self.assertEqual(kind, core.ADMIN)
        self.assertEqual(st["key"], "42")
        self.assertIsNotNone(st["checkout"].tzinfo)

    def test_the_ha_source_without_ids_is_noid(self):
        kind, st = self.through_the_app(self.booking())
        self.assertEqual(kind, core.NOID)

    def test_a_guest_stay(self):
        self.assertEqual(self.through_the_app(self.booking(id="43", admin=False))[0], core.GUEST)

    def test_no_stay(self):
        from types import SimpleNamespace

        spec = SimpleNamespace(id="stays", stay="remote:stays:stay")
        with patch("hub.modes.plugins", return_value=[spec]), \
                patch("broker.remote.call_hook", return_value=None):
            self.assertEqual(core.stay_now(), (core.NONE, None))

    def test_the_real_stays_app_marks_its_own_bookings_with_ids(self):
        """The installed Stays app: its "app" source gives each stay its booking id."""
        try:
            from stays import homepage
        except ImportError:
            self.skipTest("Stays app not installed")
        if not hasattr(homepage, "_from_app"):
            self.skipTest("this Stays version has no app source")
        import inspect

        self.assertIn("id=", inspect.getsource(homepage._from_app))


class RevokeAllTests(WallTestCase):
    """wallscreens_revoke_all: the rollback step. Every kiosk session is gone afterwards."""

    def test_sessions_from_before_are_rejected(self):
        from io import StringIO

        from django.contrib.sessions.models import Session
        from django.core.management import call_command

        a, b = Wall().boot(), Wall("Bunk room").boot()
        self.signed_in(a)
        key_a, key_b = a.session_key, b.session_key
        with Sent() as sent:
            g = core.sign_in(b.screen, self.stefan, self.stefan)
        token = sent.last_grant()
        browser = Client()
        browser.login(username="stefan", password="pw-stefan")
        out = StringIO()
        with Sent():
            call_command("wallscreens_revoke_all", stdout=out)
        self.assertIn("Deleted 2 wall screen session(s); withdrew 1 grant(s).", out.getvalue())
        self.assertFalse(Session.objects.filter(session_key__in=[key_a, key_b]).exists())
        # The old cookie is a guest now, on this image and on one without wall screens.
        stale = Client()
        stale.cookies["sessionid"] = key_a
        self.assertEqual(stale.get("/settings/wall-screens/").status_code, 302)
        g.refresh_from_db()
        self.assertEqual(g.state, ScreenGrant.CANCELLED)
        self.assertNotEqual(b.redeem(token).status_code, 200)
        self.assertEqual(a.lease().session_key, "")
        # Sessions that aren't a wall screen's are untouched.
        self.assertEqual(browser.get("/settings/wall-screens/").status_code, 200)
        self.assertTrue(AuditEntry.objects.filter(op="wall_revoke_all", allowed=True).exists())

