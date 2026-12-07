"""M3 PR2: the consumer broker ops (plan §4–§9, §11): tickets at the command, the per-op authorization
matrix, the one accept transaction (replay, spend, recorded refusals), the final check of the principal,
guest tickets, the result push and the epoch bumps. Through the real broker RPC with a stub transport
(no device); the races are in ``test_consumer_races``."""
import json
import uuid
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client, override_settings
from django.utils import timezone

from appliances import bindings
from appliances.control import access, consumer, epoch, pipeline, principals, push, results
from appliances.control.common import ACCEPTED, DISPATCHED, NOT_SENT, OBSERVED, REFUSED, SENT
from appliances.models import Appliance, AuthEpoch, Command, CommandAttempt, CommandRequest, CurrentValue
from broker import events_bridge, services, tickets, tokens
from broker.models import AppInstall, TicketUse
from broker.tests.base import TEST_IMAGE, auth, make_install, manifest, reset_broker
from hub import guest_access
from hub_settings.models import GuestShares

from .base import TYPE, appliance, approved_mapping
from .test_control import CTRL_ROLES, CTRL_SPEC, ControlBase, approve

CONTROL = "appliances.control:water_heater/1"
READ = "appliances.read:water_heater/1"
HISTORY = "appliances.history:water_heater/1"


def session_for(user=None):
    """A real session: signed in as ``user`` (through Django's login), or an anonymous guest's."""
    c = Client()
    if user is not None:
        c.force_login(user)
        return c.session.session_key
    from importlib import import_module

    s = import_module(settings.SESSION_ENGINE).SessionStore()
    s["bdh_guest"] = True
    s.create()
    return s.session_key


def consumer_install(app_id="dash", perms=(CONTROL,), granted=None, **kw):
    m = manifest(id=app_id, name="Dashboard", permissions=list(perms))
    return make_install(app_id, manifest=m, requested=list(perms),
                        grants=list(perms) if granted is None else list(granted), **kw)


class ConsumerBase(ControlBase):
    def setUp(self):
        super().setUp()
        reset_broker()
        self.addCleanup(reset_broker)
        self.app = consumer_install()
        self.sk = session_for(self.admin)
        self.pushed = []
        patcher = mock.patch.object(events_bridge, "send_to_install",
                                    side_effect=lambda *a: self.pushed.append(a) or True)
        patcher.start()
        self.addCleanup(patcher.stop)

    # -- the broker ------------------------------------------------------------------------------------
    def call(self, op, payload, install=None):
        install = install or self.app
        install.refresh_from_db()
        return self.client.post(f"/_broker/rpc/appliances.{op}", json.dumps(payload),
                                content_type="application/json", SERVER_PORT="8099",
                                HTTP_AUTHORIZATION=auth(install))

    def ok(self, op, payload, install=None):
        resp = self.call(op, payload, install)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["result"]

    def error(self, op, payload, install=None):
        resp = self.call(op, payload, install)
        self.assertNotEqual(resp.status_code, 200, resp.content)
        return resp.status_code, resp.json()["error"]

    def mint(self, control="mode", value="eco", request_id="r1", key="heater", sk=None, user="admin",
             install=None, cls=None):
        install = install or self.app
        install.refresh_from_db()
        user = self.admin if user == "admin" else user
        cls = cls or ("admin" if user is not None else "guest")
        return tickets.mint_page(app_id=install.app_id, install_pk=install.pk, generation=install.generation,
                                 session_key=sk or self.sk, user_id=getattr(user, "pk", None), principal_class=cls,
                                 key=key, control=control, value=value, request_id=request_id)

    def command(self, control="mode", value="eco", request_id="r1", key="heater", ticket="mint", install=None,
                **extra):
        if ticket == "mint":
            ticket = self.mint(control, value, request_id, key, install=install)
        payload = {"key": key, "control": control, "value": value, "request_id": request_id, **extra}
        if ticket is not None:
            payload["ticket"] = ticket
        return self.ok("command", payload, install)

    def dispatch(self, result):
        return pipeline.dispatch(uuid.UUID(result["command_id"]), self.transport)

    def cmd(self, result):
        return Command.objects.get(pk=result["command_id"])


class CommandTests(ConsumerBase):
    def test_a_ticketed_command_is_accepted_sent_and_pushed_to_its_install(self):
        with self.captureOnCommitCallbacks(execute=True):
            res = self.command()
        self.assertEqual((res["state"], res["request_id"], res["replayed"]), (ACCEPTED, "r1", False))
        cmd = self.cmd(res)
        from broker import names

        self.assertEqual((cmd.install_id, cmd.install_gen, cmd.app_name, cmd.via, cmd.principal_class),
                         (self.app.pk, self.app.generation, names.install_name(self.app), "page", "admin"))
        self.assertTrue(cmd.principal_ref)
        self.assertNotIn(self.sk, cmd.principal_ref)
        self.assertEqual(TicketUse.objects.count(), 1)
        with self.captureOnCommitCallbacks(execute=True):
            attempt = self.dispatch(res)
        self.assertEqual(attempt.outcome, SENT)
        self.assertEqual(len(self.transport.writes), 1)
        self.assertEqual([p[:3] for p in self.pushed],
                         [(self.app.pk, self.app.generation, f"_appliances/commands/{res['command_id']}")])
        self.assertEqual(self.pushed[0][3]["state"], DISPATCHED)
        self.assertEqual(set(self.pushed[0][3]), {"command_id", "state", "reason", "at", "value_observed"})

    def test_settling_clears_the_principal(self):
        res = self.command()
        self.dispatch(res)
        self.reading({"mode_setting": "eco"}, at=timezone.now().timestamp())
        cmd = self.cmd(res)
        self.assertEqual((cmd.state, cmd.principal_ref), (OBSERVED, ""))

    def test_no_ticket_is_needs_ticket_and_not_recorded(self):
        res = self.command(ticket=None)
        self.assertEqual((res["state"], res["reason"], res["command_id"]), (REFUSED, "needs_ticket", None))
        self.assertFalse(Command.objects.exists())
        self.assertFalse(CommandRequest.objects.exists())

    def test_every_ticket_mismatch_is_the_same_bad_ticket(self):
        cases = {
            "tampered": self.mint()[:-4] + "AAAA",
            "another value": self.mint(value="electric"),
            "another control": self.mint(control="vacation", value=True),
            "another request id": self.mint(request_id="r2"),
            "another key": self.mint(key="other"),
            "another app": self.mint(install=consumer_install("other_app")),
            "not a ticket": "bdhpt1.nonsense",
        }
        for name, ticket in cases.items():
            with self.subTest(name):
                reset_broker()
                res = self.command(ticket=ticket)
                self.assertEqual((res["state"], res["reason"]), (REFUSED, "bad_ticket"))
        self.assertFalse(Command.objects.exists())
        self.assertFalse(TicketUse.objects.exists())

    def test_an_expired_ticket_is_bad(self):
        old = tickets.mint_page(app_id="dash", install_pk=self.app.pk, generation=self.app.generation,
                                session_key=self.sk, user_id=self.admin.pk, principal_class="admin", key="heater",
                                control="mode", value="eco", request_id="r1",
                                now=timezone.now().timestamp() - tickets.TTL - 2)
        self.assertEqual(self.command(ticket=old)["reason"], "bad_ticket")

    def test_a_ticket_of_an_older_generation_is_bad(self):
        ticket = self.mint()
        rotate(self.app)
        self.assertEqual(self.command(ticket=ticket)["reason"], "bad_ticket")

    def test_a_ticket_is_spent_once(self):
        ticket = self.mint()
        self.assertEqual(self.command(ticket=ticket)["state"], ACCEPTED)
        Command.objects.all().delete()  # even with its request id forgotten, the ticket stays spent
        res = self.command(ticket=ticket)
        self.assertEqual(res["state"], REFUSED)
        self.assertEqual(TicketUse.objects.count(), 1)

    def test_a_signed_out_session_is_bad_ticket_and_spends_nothing(self):
        ticket = self.mint()
        from django.contrib.sessions.models import Session

        Session.objects.filter(session_key=self.sk).delete()
        self.assertEqual(self.command(ticket=ticket)["reason"], "bad_ticket")
        self.assertFalse(TicketUse.objects.exists())
        self.assertFalse(Command.objects.exists())

    def test_a_demoted_or_deactivated_admin_or_changed_password_is_bad_ticket(self):
        for change in ("is_staff", "is_active", "password"):
            with self.subTest(change):
                user = get_user_model().objects.create_user(f"u_{change}", is_staff=True, password="pw-1")
                self.sk = session_for(user)
                ticket = tickets.mint_page(app_id="dash", install_pk=self.app.pk, generation=self.app.generation,
                                           session_key=self.sk, user_id=user.pk, principal_class="admin",
                                           key="heater", control="mode", value="eco", request_id=f"r-{change}")
                if change == "password":
                    user.set_password("pw-2")
                else:
                    setattr(user, change, False)
                user.save()
                res = self.command(ticket=ticket, request_id=f"r-{change}")
                self.assertEqual(res["reason"], "bad_ticket")


class ReplayTests(ConsumerBase):
    """R4: one transaction for the replay lookup, the ticket, the spend and the result."""

    def test_a_lost_response_retried_with_the_same_ticket_returns_the_original(self):
        ticket = self.mint()
        first = self.command(ticket=ticket)
        again = self.command(ticket=ticket)
        self.assertEqual(again["command_id"], first["command_id"])
        self.assertEqual((again["replayed"], again["request_id"]), (True, "r1"))
        self.assertEqual(TicketUse.objects.count(), 1)
        self.assertEqual(Command.objects.count(), 1)

    def test_a_recorded_refusal_is_replayed_and_spends_one_ticket(self):
        self.approval.delete()  # control_not_approved: recorded
        ticket = self.mint()
        first = self.command(ticket=ticket)
        self.assertEqual((first["state"], first["reason"]), (REFUSED, "control_not_approved"))
        self.assertTrue(first["command_id"])
        approve(self.heater, self.admin)
        again = self.command(ticket=ticket)
        self.assertEqual((again["command_id"], again["reason"], again["replayed"]),
                         (first["command_id"], "control_not_approved", True))
        self.assertEqual(TicketUse.objects.count(), 1)

    def test_the_same_id_with_another_payload_is_request_id_reused_and_not_recorded(self):
        self.command()
        res = self.command(value="electric")
        self.assertEqual((res["state"], res["reason"], res["request_id"]), (REFUSED, "request_id_reused", "r1"))
        self.assertEqual(Command.objects.count(), 1)

    def test_a_bad_ticket_does_not_reserve_the_request_id(self):
        self.assertEqual(self.command(ticket="bdhpt1.x")["reason"], "bad_ticket")
        self.assertEqual(self.command()["state"], ACCEPTED)

    def test_a_rollback_after_the_spend_leaves_the_ticket_usable(self):
        ticket = self.mint()
        with mock.patch.object(CommandRequest.objects, "create", side_effect=RuntimeError("boom")):
            resp = self.call("command", {"key": "heater", "control": "mode", "value": "eco", "request_id": "r1",
                                         "ticket": ticket})
        self.assertEqual(resp.status_code, 500)
        self.assertFalse(Command.objects.exists())
        self.assertFalse(TicketUse.objects.exists())
        self.assertEqual(self.command(ticket=ticket)["state"], ACCEPTED)

    def test_every_result_but_a_refusal_carries_a_command_id(self):
        res = self.command()
        cmd = self.cmd(res)
        for state in ("accepted", "dispatched", "sent", "observed", "failed", "timed_out"):
            cmd.state = state
            out = results.wire(cmd)
            self.assertTrue(isinstance(out["command_id"], str) and uuid.UUID(out["command_id"]))
        stand_in = pipeline.unrecorded("bad_ticket")
        self.assertIsNone(results.wire(stand_in)["command_id"])
        stand_in.state = ACCEPTED
        with self.assertRaises(AssertionError):
            results.wire(stand_in)


class MatrixTests(ConsumerBase):
    """R3: every op, with and without a ticket, for visible, hidden and missing keys."""

    def setUp(self):
        super().setUp()
        self.other = consumer_install("other", perms=(READ,))
        for sensor, value in (("mode_setting", "eco"), ("setpoint", 50.0)):
            CurrentValue.objects.update_or_create(appliance=self.heater, sensor=sensor,
                                                  defaults={"value": value, "observed_at": timezone.now(),
                                                            "source": "esphome"})

    def payloads(self, key):
        now = timezone.now().timestamp()
        return {
            "state": {"key": key},
            "history": {"key": key, "sensor": "setpoint", "since": now - 3600, "until": now},
            "next_allowed": {"key": key, "control": "mode"},
            "open_commands": {"key": key},
        }

    def test_hidden_and_missing_keys_answer_identically(self):
        hidden = consumer_install("nosee", perms=("alerts",))
        for op, payload in self.payloads("heater").items():
            with self.subTest(op):
                missing = self.error(op, self.payloads("nope")[op], hidden)
                self.assertEqual(self.error(op, payload, hidden), missing)
                self.assertEqual(missing[1]["code"], "not_found")
        hidden_cmd = self.command(install=hidden, ticket=self.mint(install=hidden))
        missing_cmd = self.command(install=hidden, key="nope",
                                   ticket=self.mint(key="nope", install=hidden))
        self.assertEqual({k: v for k, v in hidden_cmd.items() if k != "at"},
                         {k: v for k, v in missing_cmd.items() if k != "at"})
        self.assertEqual(hidden_cmd["reason"], "not_granted")

    def test_a_ticket_on_a_read_op_is_invalid_and_never_verified(self):
        with mock.patch.object(tickets, "verify") as verify:
            for op, payload in self.payloads("heater").items():
                with self.subTest(op):
                    self.assertEqual(self.error(op, {**payload, "ticket": self.mint()})[1]["code"], "invalid")
            self.assertEqual(self.error("command_status", {"id": str(uuid.uuid4()), "ticket": "x"})[1]["code"],
                             "invalid")
        verify.assert_not_called()

    def test_shape_errors_come_first_for_hidden_and_missing_alike(self):
        hidden = consumer_install("nosee", perms=("alerts",))
        for key in ("heater", "nope"):
            self.assertEqual(self.error("history", {"key": key, "sensor": "Bad!", "since": 0, "until": 1}, hidden)
                             [1]["code"], "invalid")

    def test_reads_with_grants(self):
        state = self.ok("state", {"key": "heater"})["appliances"][0]
        self.assertEqual((state["key"], state["type"], state["values"]["mode_setting"]), ("heater", TYPE, "eco"))
        self.assertEqual(self.ok("state", {})["appliances"][0]["key"], "heater")
        self.assertEqual(self.ok("state", {}, self.other)["appliances"][0]["key"], "heater")
        self.assertEqual(self.error("history", self.payloads("heater")["history"], self.app)[1]["code"],
                         "not_found")  # control reads, but isn't history
        self.assertEqual(self.ok("next_allowed", {"key": "heater", "control": "mode"}), {"next_allowed_at": None})
        self.assertEqual(self.error("next_allowed", {"key": "heater", "control": "nope"})[1]["code"], "not_found")

    def test_history_limits(self):
        hist = consumer_install("hist", perms=(HISTORY,))
        now = timezone.now().timestamp()
        with mock.patch("appliance_history.store.series_values", return_value=[]):
            self.assertEqual(self.ok("history", self.payloads("heater")["history"], hist)["points"], [])
            for bad in ({"since": now, "until": now - 1}, {"since": now - 32 * 86400, "until": now},
                        {"since": now - 60, "until": now, "step": 10}):
                with self.subTest(bad):
                    self.assertEqual(self.error("history", {"key": "heater", "sensor": "setpoint", **bad}, hist)
                                     [1]["code"], "invalid")
            self.assertEqual(self.error("history", {"key": "heater", "sensor": "nope", "since": now - 60,
                                                    "until": now}, hist)[1]["code"], "not_found")

    def test_open_commands_and_status_are_the_submitting_installs_only(self):
        res = self.command()
        mine = self.ok("open_commands", {"key": "heater"})["commands"]
        self.assertEqual([c["command_id"] for c in mine], [res["command_id"]])
        self.assertEqual(self.ok("open_commands", {"key": "heater"}, self.other)["commands"], [])
        self.assertEqual(self.ok("command_status", {"id": res["command_id"]})["state"], ACCEPTED)
        self.assertEqual(self.error("command_status", {"id": res["command_id"]}, self.other),
                         self.error("command_status", {"id": str(uuid.uuid4())}, self.other))

    def test_status_after_a_reinstall_of_the_same_app_is_not_found(self):
        res = self.command()
        rotate(self.app, pending=False)  # another generation: the old one's commands aren't this one's
        self.assertEqual(self.error("command_status", {"id": res["command_id"]})[1]["code"], "not_found")


class OwnBindingTests(ConsumerBase):
    """S13: a connector reads and commands its own appliances (not history), with no grant."""

    def test_own_binding_reads_and_commands_but_has_no_history(self):
        conn = self.install
        self.assertEqual(self.ok("state", {"key": "heater"}, conn)["appliances"][0]["key"], "heater")
        self.assertEqual(self.ok("next_allowed", {"key": "heater", "control": "mode"}, conn),
                         {"next_allowed_at": None})
        now = timezone.now().timestamp()
        self.assertEqual(self.error("history", {"key": "heater", "sensor": "setpoint", "since": now - 60,
                                                "until": now}, conn)[1]["code"], "not_found")
        sk = session_for(self.admin)
        ticket = tickets.mint_page(app_id=conn.app_id, install_pk=conn.pk, generation=conn.generation,
                                   session_key=sk, user_id=self.admin.pk, principal_class="admin", key="heater",
                                   control="mode", value="eco", request_id="own")
        res = self.command(install=conn, ticket=ticket, request_id="own")
        self.assertEqual(res["state"], ACCEPTED)

    def test_own_binding_commands_still_need_allow_control(self):
        self.approval.delete()
        conn = self.install
        ticket = tickets.mint_page(app_id=conn.app_id, install_pk=conn.pk, generation=conn.generation,
                                   session_key=self.sk, user_id=self.admin.pk, principal_class="admin",
                                   key="heater", control="mode", value="eco", request_id="own")
        self.assertEqual(self.command(install=conn, ticket=ticket, request_id="own")["reason"],
                         "control_not_approved")


def rotate(install, pending=True):
    """A token rotation through the one writer (``tokens.switch_generation``) under the identity locks."""
    from django.db import transaction

    with transaction.atomic():
        row = bindings.lock_identity(install.pk)
        new = tokens.next_generation(row.app_id, row.generation, image=tokens.build_of(row))
        tokens.switch_generation(row, new, pending=pending)
    install.refresh_from_db()
    return install


class FinalCheckTests(ConsumerBase):
    """H2/H3: the final check re-validates the principal and the install; zero writes when it fails."""

    def accepted(self):
        res = self.command()
        self.assertEqual(res["state"], ACCEPTED)
        return res

    def assertRefusedUnsent(self, res, reason="authority_changed"):
        attempt = self.dispatch(res)
        cmd = self.cmd(res)
        self.assertEqual((cmd.state, cmd.reason), (REFUSED, reason))
        if attempt is not None:
            self.assertEqual(attempt.outcome, NOT_SENT)
        self.assertEqual(self.transport.writes, [])

    def test_sign_out_after_accept(self):
        res = self.accepted()
        from django.contrib.sessions.models import Session

        Session.objects.filter(session_key=self.sk).delete()
        self.assertRefusedUnsent(res)

    def test_password_change_demotion_and_deactivation_after_accept_change_no_epoch(self):
        for change in ("password", "is_staff", "is_active"):
            with self.subTest(change):
                self.transport.writes.clear()
                self.admin.refresh_from_db()
                self.admin.is_staff = self.admin.is_active = True
                self.admin.save()
                self.sk = session_for(self.admin)
                res = self.command(request_id=f"r-{change}", value="eco" if change != "is_staff" else "electric")
                self.assertEqual(res["state"], ACCEPTED, res)
                before = epoch.current(self.heater.pk)
                if change == "password":
                    self.admin.set_password("new-pw")
                else:
                    setattr(self.admin, change, False)
                self.admin.save()
                self.assertEqual(epoch.current(self.heater.pk), before)
                self.assertRefusedUnsent(res)

    def test_a_bad_hash_session_is_left_as_it_was(self):
        from django.contrib.sessions.models import Session

        res = self.accepted()
        self.admin.set_password("new-pw")
        self.admin.save()
        data = Session.objects.get(session_key=self.sk).session_data
        self.assertRefusedUnsent(res)
        self.assertEqual(Session.objects.get(session_key=self.sk).session_data, data)

    def test_a_token_rotation_before_the_final_check_refuses(self):
        res = self.accepted()
        rotate(self.app)
        self.assertRefusedUnsent(res)

    def test_a_rotation_of_the_connector_refuses_its_own_command(self):
        conn = self.install
        ticket = tickets.mint_page(app_id=conn.app_id, install_pk=conn.pk, generation=conn.generation,
                                   session_key=self.sk, user_id=self.admin.pk, principal_class="admin",
                                   key="heater", control="mode", value="eco", request_id="own")
        res = self.command(install=conn, ticket=ticket, request_id="own")
        before = epoch.current(self.heater.pk)
        rotate(conn)
        self.assertNotEqual(epoch.current(self.heater.pk), before)
        self.assertRefusedUnsent(res)

    def test_a_grant_revoked_after_accept_refuses(self):
        res = self.accepted()
        services.set_permissions("dash", [])
        self.assertRefusedUnsent(res)

    def test_the_principal_bounds_the_send_deadline(self):
        res = self.accepted()
        from django.contrib.sessions.models import Session

        from appliances.control.transport import NotSent

        Session.objects.filter(session_key=self.sk).update(expire_date=timezone.now() + timedelta(seconds=1))
        seen = []

        def late(appliance_pk, ticket, translated, send_by_ts, wait=1.0):
            seen.append(send_by_ts)
            raise NotSent("deadline")

        with mock.patch.object(self.transport, "send", side_effect=late):
            attempt = self.dispatch(res)
        self.assertLessEqual(seen[0], (timezone.now() + timedelta(seconds=2)).timestamp())
        self.assertEqual((attempt.outcome, attempt.reason), (NOT_SENT, "authority_changed"))
        self.assertEqual(self.cmd(res).reason, "authority_changed")


class BumpTests(ConsumerBase):
    """Epoch bumps per trigger: A1 (covered by X's grant) and A2 (not), both on connector A; B1 on B."""

    def setUp(self):
        super().setUp()
        self.a1 = self.heater
        self.b_conn = make_install("conn_b", manifest=manifest(id="conn_b", kind="connector",
                                                                 appliance_types=[TYPE], permissions=["appliances.report"]),
                                   requested=["appliances.report"])
        self.b1 = appliance(self.b_conn, key="b1", name="B heater")
        AuthEpoch.objects.get_or_create(appliance=self.b1)

    def epochs(self):
        return {a.key: epoch.current(a.pk)[1] for a in Appliance.objects.all()}

    def test_a_control_grant_change_bumps_what_either_set_covers(self):
        before = self.epochs()
        services.set_permissions("dash", [])
        after = self.epochs()
        self.assertEqual({k for k in after if after[k] != before[k]}, {"heater", "b1"})  # both water heaters

    def test_a_change_that_does_not_touch_control_bumps_nothing(self):
        app = consumer_install("reader", perms=(READ, "alerts"))
        before = self.epochs()
        services.set_permissions("reader", [READ])
        self.assertEqual(self.epochs(), before)
        self.assertTrue(app)

    def test_a_rotation_bumps_the_commandable_set_only(self):
        before = self.epochs()
        rotate(self.b_conn)
        after = self.epochs()
        self.assertEqual({k for k in after if after[k] != before[k]}, {"b1"})

    def test_a_queued_command_on_a_bumped_appliance_is_refused_and_one_elsewhere_dispatches(self):
        res = self.command()
        rotate(self.b_conn)
        self.assertEqual(self.dispatch(res).outcome, SENT)  # heater untouched
        res2 = self.command(request_id="r2", value="electric")
        rotate(self.install)
        self.dispatch(res2)
        self.assertEqual((self.cmd(res2).state, self.cmd(res2).reason), (REFUSED, "authority_changed"))
        self.assertEqual(len(self.transport.writes), 1)

    def test_a_sharing_change_bumps_the_target_side_and_the_callers_open_guest_targets(self):
        GuestShares.objects.update_or_create(pk=1, defaults={"apps": ["conn_b"]})
        before = self.epochs()
        guest_access.save_all([], expected_revision=GuestShares.objects.get(pk=1).revision, by="test")
        after = self.epochs()
        self.assertEqual({k for k in after if after[k] != before[k]}, {"b1"})

    def test_unsharing_a_caller_bumps_its_open_guest_targets(self):
        # The caller side alone: "dash" is no connector, so the only bump is its open guest command's target.
        res = self.command()
        Command.objects.filter(pk=self.cmd(res).pk).update(principal_class="guest")
        GuestShares.objects.update_or_create(pk=1, defaults={"apps": ["dash"]})
        before = self.epochs()
        guest_access.save_all([], expected_revision=GuestShares.objects.get(pk=1).revision, by="test")
        after = self.epochs()
        self.assertEqual({k for k in after if after[k] != before[k]}, {"heater"})

    def test_session_and_user_changes_bump_nothing(self):
        before = self.epochs()
        self.admin.set_password("x")
        self.admin.is_staff = False
        self.admin.save()
        from django.contrib.sessions.models import Session

        Session.objects.all().delete()
        self.assertEqual(self.epochs(), before)


def guest_mode(test):
    """For the rest of ``test``: ``water_heater/1``'s mode control is guest-allowed (no base control is
    today; M5's "Guests can feed" is the first), so the guest path is reached past ``guest_not_allowed``."""
    import dataclasses

    from appliances.control import common

    real = common.contract_of

    def contract_of(appliance):
        c = real(appliance)
        if c is None or c.id != TYPE:
            return c
        mode = dataclasses.replace(c.controls["mode"], guest=True, rate={"guest": "30/h", "admin": "6/h"})
        return dataclasses.replace(c, controls={**c.controls, "mode": mode})

    for module in (pipeline, consumer, access):
        patcher = mock.patch.object(module, "contract_of", contract_of)
        patcher.start()
        test.addCleanup(patcher.stop)


class GuestTests(ConsumerBase):
    """H4: a guest ticket is always narrowed to guest-shared connectors and normal targets, decided from
    locked rows; the caller's own eligibility is checked too."""

    def setUp(self):
        super().setUp()
        guest_mode(self)
        AppInstall.objects.filter(pk=self.app.pk).update(
            runtime=AppInstall.CONTAINER, manifest_fetched_at=timezone.now(), manifest_image=TEST_IMAGE,
            version="1.2.0")
        AppInstall.objects.filter(pk=self.install.pk).update(version="1.2.0")
        self.app.refresh_from_db()
        views = {a.app_id: {"app_id": a.app_id, "status": "installed", "installed_version": a.version,
                            "image": a.manifest_image, "upgrade_stage": None}
                 for a in AppInstall.objects.all()}
        patcher = mock.patch.object(guest_access, "views_uncached", return_value=views)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.gsk = session_for(None)

    def share(self, *apps):
        GuestShares.objects.update_or_create(pk=1, defaults={"apps": sorted(apps)})

    def guest_command(self, request_id="g1", value="eco", **kw):
        ticket = self.mint(value=value, request_id=request_id, sk=self.gsk, user=None)
        return self.command(ticket=ticket, value=value, request_id=request_id, **kw)

    def test_a_guest_ticket_needs_the_target_connector_shared(self):
        self.share("dash")  # the caller is capped: the target isn't a guest target
        res = self.guest_command()
        self.assertEqual((res["state"], res["reason"], res["command_id"]), (REFUSED, "not_granted", None))
        self.assertFalse(TicketUse.objects.exists())

    def test_a_guest_ticket_needs_the_caller_eligible(self):
        self.share("rheem_hpwh")
        res = self.guest_command()
        self.assertEqual((res["state"], res["reason"]), (REFUSED, "not_shared"))
        self.assertTrue(res["command_id"])  # recorded under its request id
        self.assertEqual(TicketUse.objects.count(), 1)

    def test_shared_both_sides_is_accepted_then_an_unshare_refuses_with_zero_writes(self):
        self.share("dash", "rheem_hpwh")
        res = self.guest_command()
        self.assertEqual(res["state"], ACCEPTED, res)
        self.share("dash")  # the target's connector unshared (a direct row write: no bump)
        attempt = self.dispatch(res)
        self.assertEqual(attempt.outcome, NOT_SENT)
        self.assertEqual(self.cmd(res).reason, "not_shared")
        self.assertEqual(self.transport.writes, [])

    def test_the_callers_unshare_after_accept_refuses_at_the_final_check(self):
        self.share("dash", "rheem_hpwh")
        res = self.guest_command()
        self.assertEqual(res["state"], ACCEPTED, res)
        self.share("rheem_hpwh")
        self.dispatch(res)
        self.assertEqual(self.cmd(res).reason, "not_shared")
        self.assertEqual(self.transport.writes, [])

    def test_a_cached_yes_does_not_count(self):
        self.share()
        with mock.patch.object(guest_access, "guest_can_use", return_value=True), \
                mock.patch.object(guest_access, "catalog_guest_can_use", return_value=True):
            res = self.guest_command()
        self.assertEqual((res["state"], res["reason"]), (REFUSED, "not_shared"))

    def test_a_guest_ticket_for_a_non_guest_control_is_refused(self):
        self.share("dash", "rheem_hpwh")
        ticket = self.mint(control="setpoint", value=50, request_id="g2", sk=self.gsk, user=None)
        res = self.command(control="setpoint", value=50, request_id="g2", ticket=ticket)
        self.assertEqual((res["state"], res["reason"]), (REFUSED, "guest_not_allowed"))

    def test_a_sensitive_target_is_not_granted_for_a_guest_ticket(self):
        self.share("dash", "rheem_hpwh")
        with mock.patch.object(access, "normal", return_value=False):
            res = self.guest_command()
        self.assertEqual((res["state"], res["reason"]), (REFUSED, "not_granted"))

    def test_a_guest_usable_connector_does_not_see_or_command_its_own_sensitive_appliance(self):
        conn = self.install
        self.share("rheem_hpwh")
        with mock.patch.object(access, "guest_target", return_value=False):
            self.assertEqual(self.error("state", {"key": "heater"}, conn)[1]["code"], "not_found")
            ticket = tickets.mint_page(app_id=conn.app_id, install_pk=conn.pk, generation=conn.generation,
                                       session_key=self.sk, user_id=self.admin.pk, principal_class="admin",
                                       key="heater", control="mode", value="eco", request_id="own")
            self.assertEqual(self.command(install=conn, ticket=ticket, request_id="own")["reason"], "not_granted")
        self.assertEqual(self.ok("state", {"key": "heater"}, conn)["appliances"][0]["key"], "heater")


class PushTests(ConsumerBase):
    """R5/H5: a result goes to the submitting install, signed with its generation's token only."""

    def setUp(self):
        super().setUp()
        self.sent = []

        class Resp:
            status_code = 200

            def close(self):
                pass

        def send(install, token, method, path, payload, timeout=None):
            self.sent.append((install.app_id, token, path, payload))
            return Resp()

        patcher = mock.patch("broker.remote.send_pinned_token", side_effect=send)
        patcher.start()
        self.addCleanup(patcher.stop)

    def push(self, res):
        cmd = self.cmd(res)
        return events_bridge.push_pinned(cmd.install_id, cmd.install_gen,
                                         {"topic": f"{push.TOPIC}{cmd.pk}", "data": results.wire(cmd), "time": 0})

    def test_pinned_to_the_generation_it_was_submitted_with(self):
        from bdh_sdk.identity import app_token

        res = self.command()
        self.assertTrue(self.push(res))
        self.assertEqual(self.sent[0][1], app_token(settings.SECRET_KEY, "dash", self.app.generation))
        self.assertEqual(self.sent[0][2], "/_bdh/events")
        self.assertEqual(set(self.sent[0][3]["data"]), {"command_id", "state", "reason", "at", "value_observed"})

    def test_nothing_is_sent_while_a_rotation_is_pending_or_after_it(self):
        res = self.command()
        rotate(self.app, pending=True)
        self.assertFalse(self.push(res))
        tokens.confirm_token(self.app, self.app.generation)
        self.assertFalse(self.push(res))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.ok("open_commands", {"key": "heater"})["commands"], [])  # another generation's

    def test_a_pending_token_change_alone_stops_the_push(self):
        res = self.command()
        AppInstall.objects.filter(pk=self.app.pk).update(settings_pending=True)  # same generation, pending
        self.assertFalse(self.push(res))
        self.assertEqual(self.sent, [])

    def test_the_push_is_addressed_by_install_and_generation_never_by_app_id(self):
        res = self.command()
        cmd = self.cmd(res)
        AppInstall.objects.filter(pk=self.app.pk).delete()
        again = consumer_install()  # the same app id again: a new install
        with mock.patch.object(events_bridge, "send_to_install") as queued:
            push._queue(cmd.pk)
        queued.assert_called_once()
        self.assertEqual(queued.call_args.args[:2], (cmd.install_id, cmd.install_gen))
        self.assertNotEqual(queued.call_args.args[0], again.pk)
        self.assertFalse(events_bridge.push_pinned(*queued.call_args.args[:2], {"topic": "t", "data": {}, "time": 0}))
        self.assertEqual(self.sent, [])

    def test_an_uninstalled_or_reinstalled_install_gets_nothing(self):
        res = self.command()
        AppInstall.objects.filter(pk=self.app.pk).delete()
        consumer_install()  # the same app id again: a new install
        self.assertFalse(self.push(res))
        self.assertEqual(self.sent, [])

    def test_hub_ui_commands_are_not_pushed(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.submit(value="eco")
        self.assertEqual(self.pushed, [])

    def test_the_push_never_confirms_a_token(self):
        res = self.command()
        with mock.patch.object(tokens, "confirm_token") as confirm:
            self.push(res)
        confirm.assert_not_called()

    def test_every_state_writer_pushes(self):
        import inspect

        src = inspect.getsource(pipeline.settle) + inspect.getsource(pipeline.final_check)
        self.assertEqual(src.count("push.changed("), 2)
        for fn in (pipeline._refuse, pipeline.supersede):
            self.assertIn("settle(", inspect.getsource(fn))


class RpcTests(ConsumerBase):
    def test_the_six_ops_are_registered_and_rate_limited(self):
        from broker import ratelimit, rpc

        for op in ("state", "history", "command", "next_allowed", "open_commands", "command_status"):
            self.assertIn(f"appliances.{op}", rpc.OPS)
            self.assertIn(f"appliances.{op}", ratelimit.SLOW)
        self.assertIn("appliances.command", rpc.AUDITED)

    def test_over_the_limit_is_rate_limited_with_retry_after(self):
        for _ in range(10):
            self.call("state", {"key": "heater"})
        status, err = self.error("state", {"key": "heater"})
        self.assertEqual((status, err["code"]), (429, "rate_limited"))
        self.assertGreater(err["retry_after"], 0)
