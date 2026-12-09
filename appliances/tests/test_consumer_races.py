"""M3 PR2 under real concurrency (plan §11, PostgreSQL): the principal, grants, guest sharing and the
install fence against accept and the final check, with barriers at the boundaries the reviews named.
Every scenario ends with the stub transport's write list checked: a refusal means zero writes."""
import json
import socket
import threading
import time
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import Client
from django.utils import timezone

from appliances import bindings
from appliances.control import epoch, pipeline, principals
from appliances.control.common import ACCEPTED, NOT_SENT, REFUSED, SENT
from appliances.models import Appliance, Binding, Command
from broker import events_bridge, remote, services, tickets, tokens
from broker.models import AppInstall
from broker.tests.base import auth, make_install, manifest, reset_broker
from hub import guest_access
from hub_settings.models import GuestShares

from .base import TYPE, mint_page, with_vid
from .test_consumer import CONTROL, consumer_install, guest_mode, rotate
from .test_control import IMAGE
from .test_control_races import WAIT, RaceBase, in_thread, joined


def gate():
    return threading.Event(), threading.Event()


def pause_after(target, name, reached, go, times=1):
    """Patch ``target.name`` so its first ``times`` calls run, then wait at the barrier."""
    real = getattr(target, name)
    count = [0]

    def wrapper(*a, **kw):
        out = real(*a, **kw)
        count[0] += 1
        if count[0] <= times:
            reached.set()
            assert go.wait(WAIT)
        return out

    return mock.patch.object(target, name, side_effect=wrapper)


def pause_before(target, name, reached, go, times=1):
    real = getattr(target, name)
    count = [0]

    def wrapper(*a, **kw):
        count[0] += 1
        if count[0] <= times:
            reached.set()
            assert go.wait(WAIT)
        return real(*a, **kw)

    return mock.patch.object(target, name, side_effect=wrapper)


def still_waiting(t, seconds=0.5):
    t[0].join(seconds)
    return t[0].is_alive()


class ConsumerRaceBase(RaceBase):
    def setUp(self):
        super().setUp()
        reset_broker()
        self.addCleanup(reset_broker)
        self.app = consumer_install()
        c = Client()
        c.force_login(self.admin)
        self.sk = c.session.session_key
        patcher = mock.patch.object(events_bridge, "send_to_install", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def mint(self, value="eco", request_id="r1", sk=None, uid="admin", cls="admin"):
        self.app.refresh_from_db()
        return mint_page(app_id="dash", install_pk=self.app.pk, generation=self.app.generation,
                                 session_key=sk or self.sk, user_id=self.admin.pk if uid == "admin" else uid,
                                 principal_class=cls, key="heater", control="mode", value=value,
                                 request_id=request_id)

    def command(self, ticket=None, value="eco", request_id="r1"):
        self.app.refresh_from_db()
        resp = Client().post("/_broker/rpc/appliances.command",
                             json.dumps(with_vid({"key": "heater", "control": "mode", "value": value,
                                                  "request_id": request_id,
                                                  "ticket": ticket or self.mint(value, request_id)})),
                             content_type="application/json", SERVER_PORT="8099", HTTP_AUTHORIZATION=auth(self.app))
        assert resp.status_code == 200, resp.content
        return resp.json()["result"]

    def dispatch(self, res):
        return pipeline.dispatch(res["command_id"], self.transport)

    def cmd(self, res):
        return Command.objects.get(pk=res["command_id"])


class WallScreenRaceTests(ConsumerRaceBase):
    """H1: accept reads the session unlocked to find the screen, then locks lease → session and
    revalidates both. The real wall-screen sign-out at that boundary, both orders."""

    def setUp(self):
        super().setUp()
        from wallscreens.core import SESSION_DEVICE
        from wallscreens.models import ScreenLease, WallScreen

        self.screen = WallScreen.objects.create(name="Kitchen", secret_hash="x" * 64)
        c = Client()
        c.force_login(self.admin)
        s = c.session
        s[SESSION_DEVICE] = self.screen.public_id
        s.save()
        self.sk = s.session_key
        ScreenLease.objects.create(screen=self.screen, session_key=self.sk, principal=self.admin, actor=self.admin,
                                   reason=ScreenLease.MANUAL, since=timezone.now(),
                                   expires=timezone.now() + timedelta(hours=1))
        p = mock.patch("hub.alerts.send_to", return_value=True)
        p.start()
        self.addCleanup(p.stop)

    def sign_out(self):
        from wallscreens import core

        return core.sign_out(self.screen, actor=self.admin)

    def test_a_sign_out_between_the_unlocked_read_and_the_lease_lock_wins(self):
        reached, go = gate()
        ticket = self.mint()
        with pause_before(principals, "_lease_row", reached, go):
            t = in_thread(self.command, ticket)
            self.assertTrue(reached.wait(WAIT))
            self.assertTrue(self.sign_out())
            go.set()
            res = joined(*t)
        self.assertEqual((res["state"], res["reason"], res["command_id"]), (REFUSED, "bad_ticket", None))
        self.assertFalse(Command.objects.exists())

    def test_a_sign_out_after_the_locks_waits_for_accept_then_the_final_check_refuses(self):
        reached, go = gate()
        ticket = self.mint()
        with pause_after(principals, "hold", reached, go):
            t = in_thread(self.command, ticket)
            self.assertTrue(reached.wait(WAIT))
            s = in_thread(self.sign_out)
            self.assertTrue(still_waiting(s), "the sign-out waits for accept's lease share lock")
            go.set()
            res = joined(*t)
        joined(*s)
        self.assertEqual(res["state"], ACCEPTED)
        attempt = self.dispatch(res)
        self.assertEqual((attempt.outcome, self.cmd(res).reason), (NOT_SENT, "authority_changed"))
        self.assertEqual(self.transport.writes, [])

    def test_a_sign_out_during_the_handoff_waits_and_lands_after_the_write(self):
        res = self.command()
        reached, go = gate()

        def hold():
            reached.set()
            assert go.wait(WAIT)

        self.transport.before_send = hold
        t = in_thread(self.dispatch, res)
        self.assertTrue(reached.wait(WAIT))
        s = in_thread(self.sign_out)
        self.assertTrue(still_waiting(s), "the sign-out waits for txn B's lease share lock")
        go.set()
        self.assertEqual(joined(*t).outcome, SENT)
        joined(*s)
        self.assertEqual(len(self.transport.writes), 1)

    def test_a_replaced_screen_session_refuses_at_the_final_check(self):
        from wallscreens.models import ScreenLease

        res = self.command()
        ScreenLease.objects.filter(screen=self.screen).update(session_key="another-session")
        self.dispatch(res)
        self.assertEqual(self.cmd(res).reason, "authority_changed")
        self.assertEqual(self.transport.writes, [])

    def test_a_lease_that_expires_while_queued_refuses(self):
        from wallscreens.models import ScreenLease

        res = self.command()
        ScreenLease.objects.filter(screen=self.screen).update(expires=timezone.now() - timedelta(seconds=1))
        self.dispatch(res)
        self.assertEqual(self.cmd(res).reason, "authority_changed")
        self.assertEqual(self.transport.writes, [])

    def test_the_lease_end_bounds_the_send_deadline(self):
        from wallscreens.models import ScreenLease

        from appliances.control.transport import NotSent

        res = self.command()
        end = timezone.now() + timedelta(seconds=2)  # the session itself lasts much longer
        ScreenLease.objects.filter(screen=self.screen).update(expires=end)
        seen = []

        def late(appliance_pk, ticket, translated, send_by_ts, wait=1.0):
            seen.append(send_by_ts)
            raise NotSent("deadline")

        with mock.patch.object(self.transport, "send", side_effect=late):
            self.dispatch(res)
        self.assertLessEqual(seen[0], end.timestamp() + 0.001)
        self.assertEqual(self.cmd(res).reason, "authority_changed")


class UserRaceTests(ConsumerRaceBase):
    """H2: the final check locks the user row FOR SHARE and re-checks it; the real model writes race it."""

    def change(self, what):
        user = get_user_model().objects.get(pk=self.admin.pk)
        if what == "password":
            user.set_password("changed")
        else:
            setattr(user, what, False)
        user.save()

    def test_each_change_between_the_claim_and_txn_b_refuses_with_zero_writes(self):
        for i, what in enumerate(("password", "is_staff", "is_active")):
            with self.subTest(what):
                get_user_model().objects.filter(pk=self.admin.pk).update(is_staff=True, is_active=True)
                self.admin.refresh_from_db()
                c = Client()
                c.force_login(self.admin)
                self.sk = c.session.session_key
                res = self.command(request_id=f"u{i}", value=["eco", "electric", "heat_pump"][i])
                self.assertEqual(res["state"], ACCEPTED, res)
                reached, go = gate()
                with pause_before(pipeline, "final_check", reached, go):
                    t = in_thread(self.dispatch, res)
                    self.assertTrue(reached.wait(WAIT))
                    self.change(what)
                    go.set()
                    attempt = joined(*t)
                self.assertEqual((attempt.outcome, self.cmd(res).reason), (NOT_SENT, "authority_changed"))
        self.assertEqual(self.transport.writes, [])

    def test_a_password_change_during_the_handoff_waits_for_it(self):
        res = self.command()
        reached, go = gate()

        def hold():
            reached.set()
            assert go.wait(WAIT)

        self.transport.before_send = hold
        t = in_thread(self.dispatch, res)
        self.assertTrue(reached.wait(WAIT))
        p = in_thread(self.change, "password")
        self.assertTrue(still_waiting(p), "the password change waits for txn B's user share lock")
        go.set()
        self.assertEqual(joined(*t).outcome, SENT)
        joined(*p)


class GrantRaceTests(ConsumerRaceBase):
    """R2/H3: a revocation or token rotation before capture or before the handoff wins with zero writes."""

    def test_a_grant_revoked_between_the_claim_and_txn_b(self):
        res = self.command()
        reached, go = gate()
        with pause_before(pipeline, "final_check", reached, go):
            t = in_thread(self.dispatch, res)
            self.assertTrue(reached.wait(WAIT))
            services.set_permissions("dash", [])
            go.set()
            attempt = joined(*t)
        self.assertEqual((attempt.outcome, self.cmd(res).reason), (NOT_SENT, "authority_changed"))
        self.assertEqual(self.transport.writes, [])

    def test_a_grant_revoked_before_the_epoch_capture(self):
        reached, go = gate()
        ticket = self.mint()
        with pause_before(pipeline, "_lock_appliance", reached, go):
            t = in_thread(self.command, ticket)
            self.assertTrue(reached.wait(WAIT))
            r = in_thread(services.set_permissions, "dash", [])
            # The install row is held FOR SHARE by accept: the grant change waits for it.
            self.assertTrue(still_waiting(r))
            go.set()
            res = joined(*t)
        joined(*r)
        if res["state"] == ACCEPTED:
            self.dispatch(res)
            self.assertEqual(self.cmd(res).reason, "authority_changed")
        self.assertEqual(self.transport.writes, [])

    def test_a_token_rotation_between_the_claim_and_txn_b(self):
        res = self.command()
        reached, go = gate()
        with pause_before(pipeline, "final_check", reached, go):
            t = in_thread(self.dispatch, res)
            self.assertTrue(reached.wait(WAIT))
            rotate(self.app)
            go.set()
            attempt = joined(*t)
        self.assertEqual(attempt.outcome, NOT_SENT)
        self.assertEqual(self.transport.writes, [])

    def test_own_binding_lost_between_the_claim_and_txn_b(self):
        conn = self.install
        conn.refresh_from_db()
        ticket = mint_page(app_id=conn.app_id, install_pk=conn.pk, generation=conn.generation,
                                   session_key=self.sk, user_id=self.admin.pk, principal_class="admin",
                                   key="heater", control="mode", value="eco", request_id="own")
        resp = Client().post("/_broker/rpc/appliances.command",
                             json.dumps(with_vid({"key": "heater", "control": "mode", "value": "eco",
                                                  "request_id": "own", "ticket": ticket})),
                             content_type="application/json", SERVER_PORT="8099", HTTP_AUTHORIZATION=auth(conn))
        res = resp.json()["result"]
        self.assertEqual(res["state"], ACCEPTED, res)
        reached, go = gate()
        with pause_before(pipeline, "final_check", reached, go):
            t = in_thread(self.dispatch, res)
            self.assertTrue(reached.wait(WAIT))
            bindings.end(self.heater, "removed")
            go.set()
            attempt = joined(*t)
        self.assertEqual(attempt.outcome, NOT_SENT)
        self.assertEqual(self.transport.writes, [])

    def test_concurrent_same_request_id_makes_one_command(self):
        ticket = self.mint()
        threads = [in_thread(self.command, ticket) for _ in range(4)]
        results = [joined(*t) for t in threads]
        self.assertEqual(Command.objects.count(), 1)
        ids = {r["command_id"] for r in results}
        self.assertEqual(len(ids), 1, results)
        self.assertEqual(sorted(r["replayed"] for r in results), [False, True, True, True])


class GuestRaceTests(ConsumerRaceBase):
    """H4/r4/r5: GuestShares FOR SHARE at accept and in txn B against the real sharing writer, and the
    rebind gap."""

    def setUp(self):
        super().setUp()
        guest_mode(self)
        AppInstall.objects.filter(pk=self.app.pk).update(
            runtime=AppInstall.CONTAINER, manifest_fetched_at=timezone.now(),
            version="1.2.0")
        AppInstall.objects.filter(pk=self.install.pk).update(version="1.2.0")
        views = {a.app_id: {"app_id": a.app_id, "status": "installed", "installed_version": a.version,
                            "image": a.manifest_image, "upgrade_stage": None} for a in AppInstall.objects.all()}
        p = mock.patch.object(guest_access, "views_uncached", return_value=views)
        p.start()
        self.addCleanup(p.stop)
        from importlib import import_module

        from django.conf import settings

        s = import_module(settings.SESSION_ENGINE).SessionStore()
        s.create()
        self.gsk = s.session_key
        GuestShares.objects.update_or_create(pk=1, defaults={"apps": ["dash", "rheem_hpwh"], "revision": 1,
                                                             "appliance_connectors": [[self.install.pk,
                                                                                       "blackdiamondhub"]]})

    def guest(self, request_id="g1"):
        return self.command(ticket=self.mint(request_id=request_id, sk=self.gsk, uid=None, cls="guest"),
                            request_id=request_id)

    def unshare(self, app_id):
        """Through the real sharing writers. For the connector, the appliance-data opt-in (M8 plan §2.5) is
        what a guest command depends on; its pages stay shared."""
        if app_id == "rheem_hpwh":
            return guest_access.share_connector(self.install.pk, False, by="t")
        row = GuestShares.objects.get(pk=1)
        return guest_access.save_all([a for a in row.apps if a != app_id], expected_revision=row.revision, by="t")

    def test_an_unshare_while_a_cross_connector_accept_is_uncommitted_refuses_with_zero_writes(self):
        reached, go = gate()
        with pause_after(principals, "hold", reached, go):
            t = in_thread(self.guest)
            self.assertTrue(reached.wait(WAIT))
            u = in_thread(self.unshare, "rheem_hpwh")
            self.assertTrue(still_waiting(u), "the sharing writer waits for accept's GuestShares share lock")
            go.set()
            res = joined(*t)
        joined(*u)
        self.assertEqual(res["state"], ACCEPTED, res)
        attempt = self.dispatch(res)  # refused at the claim (None) or at txn B (not_sent): never sent
        self.assertTrue(attempt is None or attempt.outcome == NOT_SENT, attempt)
        self.assertEqual(self.cmd(res).state, REFUSED)
        self.assertIn(self.cmd(res).reason, ("not_shared", "authority_changed"))  # the unshare bumped the epoch
        self.assertEqual(self.transport.writes, [])

    def test_an_unshare_during_the_handoff_waits_and_lands_after(self):
        res = self.guest()
        self.assertEqual(res["state"], ACCEPTED, res)
        reached, go = gate()

        def hold():
            reached.set()
            assert go.wait(WAIT)

        self.transport.before_send = hold
        t = in_thread(self.dispatch, res)
        self.assertTrue(reached.wait(WAIT))
        u = in_thread(self.unshare, "rheem_hpwh")
        self.assertTrue(still_waiting(u))
        go.set()
        self.assertEqual(joined(*t).outcome, SENT)
        joined(*u)

    def test_txn_b_holds_the_guest_list_through_the_handoff(self):
        from django.db import OperationalError

        res = self.guest()
        self.assertEqual(res["state"], ACCEPTED, res)
        reached, go = gate()

        def hold():
            reached.set()
            assert go.wait(WAIT)

        def try_lock():
            try:
                with transaction.atomic():
                    GuestShares.objects.select_for_update(nowait=True).get(pk=1)
                return "free"
            except OperationalError:
                return "locked"

        self.transport.before_send = hold
        t = in_thread(self.dispatch, res)
        self.assertTrue(reached.wait(WAIT))
        probe = in_thread(try_lock)
        got = joined(*probe)
        go.set()
        self.assertEqual(joined(*t).outcome, SENT)
        self.assertEqual(got, "locked", "the final check reads guest sharing from the row it holds FOR SHARE")

    def _rebind_in_the_gap(self, other):
        reached, go = gate()

        def rebind():
            with transaction.atomic():
                AppInstall.objects.select_for_update().filter(pk=other.pk).exists()
                a = Appliance.objects.select_for_update().get(pk=self.heater.pk)
                epoch.bump(a.pk)
                old = Binding.objects.select_for_update().get(appliance=a, until__isnull=True)
                Binding.objects.filter(pk=old.pk).update(until=timezone.now())
                Binding.objects.create(appliance=a, install=other, app_id=other.app_id, publisher="",
                                       image="", contract=a.type, sources=old.sources, spec_digest=old.spec_digest,
                                       since=timezone.now(), approval=old.approval)

        with pause_before(pipeline, "_lock_appliance", reached, go):
            t = in_thread(self.guest)
            self.assertTrue(reached.wait(WAIT))
            rebind()
            go.set()
            return joined(*t)

    def test_a_rebind_to_a_shared_but_disabled_connector_in_the_gap_accepts_nothing(self):
        # Sharing passes for the new connector, so only the target-install check (r5 b) catches that the
        # install accept locked isn't the appliance's connector any more: decided again for the new one.
        other = make_install("other_conn", manifest=manifest(id="other_conn", kind="connector",
                                                             appliance_types=[TYPE],
                                                             permissions=["appliances.report"]),
                             requested=["appliances.report"])
        AppInstall.objects.filter(pk=other.pk).update(enabled=False, runtime=AppInstall.CONTAINER,
                                                      manifest_image=IMAGE, admitted_image=IMAGE,
                                                      publisher="blackdiamondhub")
        GuestShares.objects.filter(pk=1).update(
            apps=["dash", "rheem_hpwh", "other_conn"],
            appliance_connectors=[[self.install.pk, "blackdiamondhub"], [other.pk, "blackdiamondhub"]])
        res = self._rebind_in_the_gap(other)
        self.assertEqual((res["state"], res["reason"]), (REFUSED, "not_shared"), res)  # decided for other_conn
        self.assertFalse(Command.objects.filter(state=ACCEPTED).exists())
        self.assertEqual(self.transport.writes, [])

    def test_a_rebind_to_an_unshared_connector_in_the_gap_accepts_nothing(self):
        other = make_install("other_conn", manifest=manifest(id="other_conn", kind="connector",
                                                             appliance_types=[TYPE],
                                                             permissions=["appliances.report"]),
                             requested=["appliances.report"])
        reached, go = gate()

        def rebind():
            # In the hub's lock order (install, appliance, epoch, binding) but, like bindings.end and the
            # reconnect paths, without the old connector's install row, which accept holds by now: the
            # worst case for the gap between accept's install lock and its appliance lock.
            with transaction.atomic():
                AppInstall.objects.select_for_update().filter(pk=other.pk).exists()
                a = Appliance.objects.select_for_update().get(pk=self.heater.pk)
                epoch.bump(a.pk)
                old = Binding.objects.select_for_update().get(appliance=a, until__isnull=True)
                Binding.objects.filter(pk=old.pk).update(until=timezone.now())
                Binding.objects.create(appliance=a, install=other, app_id=other.app_id, publisher="",
                                       image="", contract=a.type, sources=old.sources, spec_digest=old.spec_digest,
                                       since=timezone.now(), approval=old.approval)

        with pause_before(pipeline, "_lock_appliance", reached, go):
            t = in_thread(self.guest)
            self.assertTrue(reached.wait(WAIT))
            rebind()
            go.set()
            res = joined(*t)
        self.assertEqual(res["state"], REFUSED, res)
        self.assertIsNone(res["command_id"])
        self.assertFalse(Command.objects.filter(state=ACCEPTED).exists())
        self.assertEqual(self.transport.writes, [])


class ViewSnapshotRaceTests(ConsumerRaceBase):
    """M8 r1 M3: a change committed by another connection after the broker read the caller and before the
    view's snapshot is what the view answers with (the install, its grants, its token, the session are all
    re-read in the snapshot); one committed after the snapshot began is in the next ``rev``."""

    def setUp(self):
        super().setUp()
        from django.contrib.auth import get_user_model as users

        from .test_consumer import READ

        self.app = consumer_install("home_appliances", perms=(READ, CONTROL))
        self.users = users()

    def view(self, payload=None):
        self.app.refresh_from_db()
        resp = Client().post("/_broker/rpc/appliances.view", json.dumps(payload or {}),
                             content_type="application/json", SERVER_PORT="8099", HTTP_AUTHORIZATION=auth(self.app))
        return resp.json()

    def committed_before_the_snapshot(self, change, payload=None):
        from appliances.control import view

        def elsewhere():
            joined(*in_thread(change))

        with mock.patch.object(view, "_before_snapshot", elsewhere):
            return self.view(payload)

    def test_each_kind_of_revocation(self):
        from broker import visitor

        def admin_payload():
            self.app.refresh_from_db()
            return {"ticket": tickets.mint_read(app_id=self.app.app_id, install_pk=self.app.pk,
                                                generation=self.app.generation, session_key=self.sk,
                                                user_id=self.admin.pk, principal_class="admin",
                                                vid=visitor.vid(self.sk)),
                    "vid": visitor.vid(self.sk)}

        self.assertEqual([a["key"] for a in self.view()["result"]["appliances"]], ["heater"])
        cases = [
            ("grants", lambda: AppInstall.objects.filter(pk=self.app.pk).update(granted_permissions=[]),
             None, lambda r: r["result"]["appliances"] == []),
            ("session", lambda: __import__("django.contrib.sessions.models", fromlist=["Session"]).Session
             .objects.filter(session_key=self.sk).delete(), admin_payload,
             lambda r: r["error"]["code"] == "bad_ticket"),
            ("demoted", lambda: self.users.objects.filter(pk=self.admin.pk).update(is_staff=False), admin_payload,
             lambda r: r["error"]["code"] == "bad_ticket"),
            ("token", lambda: rotate(AppInstall.objects.get(pk=self.app.pk), pending=False), None,
             lambda r: r["error"]["code"] == "not_found"),
            ("disabled", lambda: AppInstall.objects.filter(pk=self.app.pk).update(enabled=False), None,
             lambda r: r["error"]["code"] == "not_found"),
        ]
        from .test_consumer import READ

        for name, change, payload, expect in cases:
            with self.subTest(name):
                # A fresh start for each: grants, enabled, an admin, a live session, the rate limit.
                reset_broker()
                AppInstall.objects.filter(pk=self.app.pk).update(granted_permissions=[READ, CONTROL], enabled=True)
                self.users.objects.filter(pk=self.admin.pk).update(is_staff=True)
                c = Client()
                c.force_login(self.users.objects.get(pk=self.admin.pk))
                self.sk = c.session.session_key
                body = payload() if payload else None
                self.assertIn("result", self.view(body), "it stands before the change")
                got = self.committed_before_the_snapshot(change, body)
                self.assertTrue(expect(got), got)


class LockOrderRaceTests(ConsumerRaceBase):
    """r5 (a): the manifest refresh takes GuestShares before the install's identity locks, as save_all
    does, so the two can't deadlock. Both orders through the real paths."""

    def setUp(self):
        super().setUp()
        AppInstall.objects.filter(pk=self.app.pk).update(runtime=AppInstall.CONTAINER, version="1.2.0")
        GuestShares.objects.update_or_create(pk=1, defaults={"apps": ["dash"], "revision": 1})

    def fetch(self):
        install = AppInstall.objects.get(pk=self.app.pk)

        class Resp:
            status_code = 200

            def json(self_inner):
                return manifest(id="dash", name="Dashboard", permissions=[CONTROL])

        with mock.patch.object(remote, "signed_request", return_value=Resp()), \
                mock.patch.object(remote, "running_image", return_value=""):
            return remote.fetch_manifest(install)

    def save_all(self):
        row = GuestShares.objects.get(pk=1)
        return guest_access.save_all([], expected_revision=row.revision, by="t")

    def test_refresh_holding_the_identity_locks_then_save_all(self):
        reached, go = gate()
        with pause_after(bindings, "lock_identity", reached, go):
            f = in_thread(self.fetch)
            self.assertTrue(reached.wait(WAIT))
            s = in_thread(self.save_all)
            self.assertTrue(still_waiting(s), "save_all waits for the guest list the refresh holds")
            go.set()
            joined(*f)
        joined(*s)

    def test_save_all_holding_the_list_then_a_refresh(self):
        reached, go = gate()
        with pause_before(guest_access, "_bump_sharing", reached, go):
            s = in_thread(self.save_all)
            self.assertTrue(reached.wait(WAIT))
            f = in_thread(self.fetch)
            self.assertTrue(still_waiting(f), "the refresh waits for the guest list first")
            go.set()
            joined(*s)
        joined(*f)

    # -- r1 H1: the token-retry confirm inside the real manifest load, and the real CLI uninstall ----------
    def load(self):
        """``services._load_manifest`` as the update worker runs it, with a rotation pending: the previous
        token is refused ("not signed by the hub"), the new one answers, and ``send_signed`` confirms it
        (``tokens.confirm_token``) inside the load's fence transaction, before the manifest is written."""
        install = AppInstall.objects.get(pk=self.app.pk)

        class Resp:
            def __init__(self, status, body):
                self.status_code, self._body = status, body
                self.text = body if isinstance(body, str) else json.dumps(body)

            def json(self):
                return self._body

            def close(self):
                pass

        answers = [Resp(403, remote.AUTH_REJECTED), Resp(200, manifest(id="dash", name="Dashboard",
                                                                         permissions=[CONTROL]))]
        with mock.patch.object(services.supervisor, "start"), \
                mock.patch.object(remote, "running_image", return_value=""), \
                mock.patch.object(remote.requests, "request", side_effect=lambda *a, **kw: answers.pop(0)):
            return services._load_manifest(install, tries=1)

    def test_a_token_confirm_in_the_manifest_load_then_save_all(self):
        rotate(self.app, pending=True)
        reached, go = gate()
        with pause_after(bindings, "lock_identity", reached, go):
            f = in_thread(self.load)
            self.assertTrue(reached.wait(WAIT))  # confirm_token holds the identity locks
            s = in_thread(self.save_all)
            self.assertTrue(still_waiting(s), "save_all waits for the guest list the confirm took first")
            go.set()
            self.assertEqual(joined(*f), services.VERIFIED)
        joined(*s)
        row = AppInstall.objects.get(pk=self.app.pk)
        self.assertFalse(row.settings_pending)  # confirmed
        self.assertEqual(GuestShares.objects.get(pk=1).apps, [])

    def test_save_all_then_a_token_confirm_in_the_manifest_load(self):
        rotate(self.app, pending=True)
        reached, go = gate()
        with pause_before(guest_access, "_bump_sharing", reached, go):
            s = in_thread(self.save_all)
            self.assertTrue(reached.wait(WAIT))
            f = in_thread(self.load)
            self.assertTrue(still_waiting(f), "the confirm waits for the guest list first")
            go.set()
            joined(*s)
        self.assertEqual(joined(*f), services.VERIFIED)

    def save_all_or_conflict(self):
        # The uninstall takes dash off the list itself: a Conflict is save_all's honest answer then (no deadlock).
        try:
            return self.save_all()
        except guest_access.Conflict:
            return None

    def remove(self):
        import io

        from django.core.management import call_command

        call_command("broker_app", "dash", "--remove", stdout=io.StringIO())

    def test_the_cli_uninstall_holding_the_identity_locks_then_save_all(self):
        reached, go = gate()
        with pause_after(bindings, "lock_identity", reached, go):
            r = in_thread(self.remove)
            self.assertTrue(reached.wait(WAIT))
            s = in_thread(self.save_all_or_conflict)
            self.assertTrue(still_waiting(s), "save_all waits for the guest list the uninstall took first")
            go.set()
            joined(*r)
        joined(*s)
        self.assertFalse(AppInstall.objects.filter(app_id="dash").exists())

    def test_save_all_holding_the_list_then_the_cli_uninstall(self):
        reached, go = gate()
        with pause_before(guest_access, "_bump_sharing", reached, go):
            s = in_thread(self.save_all_or_conflict)
            self.assertTrue(reached.wait(WAIT))
            r = in_thread(self.remove)
            self.assertTrue(still_waiting(r), "the uninstall waits for the guest list first")
            go.set()
            joined(*s)
        joined(*r)
        self.assertFalse(AppInstall.objects.filter(app_id="dash").exists())


class PushRaceTests(ConsumerRaceBase):
    """H5: a push holds the install fence shared through the send; a rotation takes it exclusively and
    waits; after the rotation (pending or confirmed) nothing at all is sent."""

    def setUp(self):
        super().setUp()
        self.sent = []

    def push(self, res):
        cmd = self.cmd(res)
        return events_bridge.push_pinned(cmd.install_id, cmd.install_gen,
                                         {"topic": f"_appliances/commands/{cmd.pk}", "data": {}, "time": 0})

    def test_a_rotation_waits_for_an_in_flight_push_then_nothing_more_is_sent(self):
        res = self.command()
        reached, go = gate()

        class Resp:
            status_code = 200

            def close(self):
                pass

        def send(install, token, *a, **kw):
            self.sent.append(token)
            if len(self.sent) == 1:
                reached.set()
                assert go.wait(WAIT)
            return Resp()

        with mock.patch.object(remote, "send_pinned_token", side_effect=send):
            p = in_thread(self.push, res)
            self.assertTrue(reached.wait(WAIT))
            r = in_thread(rotate, AppInstall.objects.get(pk=self.app.pk))
            self.assertTrue(still_waiting(r), "the rotation waits for the push's shared fence")
            go.set()
            self.assertTrue(joined(*p))
            joined(*r)
            self.assertFalse(self.push(res))  # pending
            row = AppInstall.objects.get(pk=self.app.pk)
            tokens.confirm_token(row, row.generation)
            self.assertFalse(self.push(res))  # confirmed: another generation
        self.assertEqual(len(self.sent), 1)

    def test_pushes_do_not_wait_for_each_other(self):
        res = self.command()
        reached, go = gate()
        calls = []

        class Resp:
            status_code = 200

            def close(self):
                pass

        def send(install, token, *a, **kw):
            calls.append(token)
            if len(calls) == 1:
                reached.set()
                assert go.wait(WAIT)
            return Resp()

        with mock.patch.object(remote, "send_pinned_token", side_effect=send):
            p1 = in_thread(self.push, res)
            self.assertTrue(reached.wait(WAIT))
            p2 = in_thread(self.push, res)
            self.assertTrue(joined(*p2))
            go.set()
            self.assertTrue(joined(*p1))

    def test_a_hanging_app_releases_the_fence_within_seconds(self):
        res = self.command()
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        self.addCleanup(srv.close)
        AppInstall.objects.filter(pk=self.app.pk).update(upstream=f"http://127.0.0.1:{srv.getsockname()[1]}")
        started = time.monotonic()
        with self.assertRaises(Exception):
            self.push(res)
        self.assertLess(time.monotonic() - started, 6.0)
        rotate(AppInstall.objects.get(pk=self.app.pk))  # the fence is free
