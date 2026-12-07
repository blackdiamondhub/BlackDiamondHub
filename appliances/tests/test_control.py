"""M3 control (plan §5, §6, §8.1–8.2): the pipeline with a stub transport (no device), the handoff,
the write gate, rate limits, readback and words. The fake-device pass is ``test_control_fake``."""
import asyncio
import dataclasses
import math
import re
import threading
import uuid
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from bdh_sdk import appliances as ap

from appliances import bindings, connector, worker
from appliances.control import common, epoch, gate, observe, pipeline, policy, rate, results
from appliances.control.common import (ACCEPTED, DISPATCHED, FAILED, NOT_SENT, OBSERVED, REFUSED, SENT,
                                       TIMED_OUT, UNCERTAIN)
from appliances.control.transport import (InHubEsphome, NotSent, Sent, Transport, Translated,
                                          check_on_board, climate_grid, on_grid)
from appliances.models import (ActiveSignal, AuthEpoch, Command, CommandAttempt, CommandRequest, ControlApproval,
                               ControlOverride, CurrentValue, Intent, Mapping)
from broker import tokens
from broker.models import AppInstall
from broker.tests.base import make_install, manifest

from .base import SPEC, TYPE, appliance, approved_mapping, signal, supervisor_runs_admitted

IMAGE = "ghcr.io/blackdiamondhub/rheem-hpwh@sha256:" + "c" * 64
FAKE = "127.0.0.1:16053"

CTRL_SPEC = dict(SPEC, roles=dict(
    SPEC["roles"],
    water_heater={"domain": "climate", "match": "water_heater", "required": False, "help": "", "command": True},
    vacation={"domain": "select", "match": "vacation", "required": False, "help": "", "command": True},
))
CTRL_ROLES = {"upper_temp": {"ha_entity": "sensor.hpwh_upper", "esphome_object_id": "upper_tank_temperature"},
              "water_heater": {"ha_entity": "water_heater.hpwh", "esphome_object_id": "water_heater"},
              "vacation": {"ha_entity": "select.hpwh_vacation", "esphome_object_id": "vacation"}}


class Info:
    """An aioesphomeapi entity info, as the fake ``econet_hpwh`` board describes its climate and select."""

    def __init__(self, **kw):
        self.__dict__.update(kw)


class Mode:
    def __init__(self, name):
        self.name = name


CLIMATE = Info(visual_min_temperature=43.33333, visual_max_temperature=60.0, visual_target_temperature_step=1.0,
               supported_modes=[Mode("OFF"), Mode("AUTO")],
               supported_custom_presets=["Eco Mode", "Electric", "Heat Pump", "High Demand", "Off"])
SELECT = Info(options=["Off", "Permanent"])


def heater_cmd(control, value):
    if control == "mode":
        preset = {"off": "Off", "eco": "Eco Mode", "heat_pump": "Heat Pump", "high_demand": "High Demand",
                  "electric": "Electric"}[value]
        return ap.ClimateCmd("water_heater", preset=preset)
    if control == "setpoint":
        return ap.ClimateCmd("water_heater", target_c=float(value))
    return ap.SelectCmd("vacation", "Permanent" if value else "Off")


class StubTransport(Transport):
    """The in-hub transport's two points without a device: records every write it is asked to make."""

    name = common.INHUB

    def __init__(self):
        self.writes = []
        self.raise_on_send = None
        self.session, self.seq = 1, 10
        self.before_send = None

    def snapshot(self, appliance_pk, ticket):
        return ap.Snapshot("esphome", {"upper_temp": ap.RoleState(51.0, {}, 1.7e9)}, ())

    def prepare(self, appliance_pk, ticket, commands, now_ts):
        if len(commands) != 1:
            raise NotSent("invalid_translation")
        info = CLIMATE if commands[0].kind == "climate" else SELECT
        check_on_board(commands[0], info)
        return Translated(commands[0].role, commands[0], self.session)

    def send(self, appliance_pk, ticket, translated, send_by_ts, wait=1.0):
        if self.before_send:
            self.before_send()
        if self.raise_on_send is not None:
            raise self.raise_on_send
        self.writes.append(translated.command)
        return Sent(self.session, self.seq, FAKE)


def control_connector():
    m = manifest(id="rheem_hpwh", name="Rheem", kind="connector", appliance_types=[TYPE], tiles=[], hooks=[],
                 settings=[], settings_pages=[], permissions=["appliances.report"])
    return make_install("rheem_hpwh", manifest=m, runtime=AppInstall.CONTAINER, manifest_fetched_at=timezone.now(),
                        manifest_image=IMAGE, publisher="blackdiamondhub", admitted_image=IMAGE)


def approve(heater, by=None):
    mapping = Mapping.objects.get(appliance=heater)
    return ControlApproval.objects.create(
        appliance_id=heater.pk, binding_id=bindings.active(heater).pk, mapping_version=mapping.version,
        spec_digest=common.spec_digest(mapping.spec), roles=common.command_roles(mapping.spec),
        approved_by_id=getattr(by, "pk", None), approved_at=timezone.now())


@override_settings(BDH_DEVICE_WRITE_HOSTS=FAKE)
class ControlBase(TestCase):
    def setUp(self):
        supervisor_runs_admitted(self, spec=CTRL_SPEC)
        self.install = control_connector()
        self.heater = appliance(self.install)
        AuthEpoch.objects.get_or_create(appliance=self.heater)
        approved_mapping(self.heater, host="127.0.0.1", spec=CTRL_SPEC, roles=CTRL_ROLES)
        self.admin = get_user_model().objects.create_user("stefan", is_staff=True, first_name="Stefan")
        self.approval = approve(self.heater, self.admin)
        self.transport = StubTransport()
        self.baseline = {}  # the link session's last reported values (worker.Runner.reported)
        patcher = mock.patch.object(connector, "translate", side_effect=self._translate)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _translate(self, appliance, install, control, value, snapshot, spec, image):
        row = AppInstall.objects.get(pk=install.pk)
        connector._record((row.admitted_image, tokens.fingerprint(tokens.token_for(row))))
        return [heater_cmd(control, value)]

    def submit(self, control="mode", value="high_demand", **kw):
        kw.setdefault("user", self.admin)
        return pipeline.accept(self.heater, control, value, **kw)

    def send(self, cmd):
        return pipeline.dispatch(cmd.pk, self.transport)

    def fresh(self, cmd):
        return Command.objects.get(pk=cmd.pk)

    def reading(self, values, fence=None, at=None):
        t = bindings.ticket(self.heater)
        observe.on_readings(t, ap.Decoded(values=values, observed_at=at), fence or {"water_heater": (1, 11)},
                            at, baseline=self.baseline)


class PipelineTests(ControlBase):
    def test_accept_dispatch_observe(self):
        cmd = self.submit()
        self.assertEqual((cmd.state, cmd.reason), (ACCEPTED, ""))
        self.assertTrue(Intent.objects.filter(command=cmd, ended_at__isnull=True).exists())
        attempt = self.send(cmd)
        self.assertEqual(attempt.outcome, SENT)
        self.assertEqual(self.fresh(cmd).state, DISPATCHED)
        self.assertEqual(self.transport.writes, [ap.ClimateCmd("water_heater", preset="High Demand")])
        self.reading({"mode_setting": "high_demand"}, at=timezone.now().timestamp())
        done = self.fresh(cmd)
        self.assertEqual((done.state, done.value_observed), (OBSERVED, "high_demand"))

    def test_a_command_is_sent_once(self):
        cmd = self.submit()
        self.send(cmd)
        self.assertIsNone(self.send(cmd))
        self.assertEqual(len(self.transport.writes), 1)
        self.assertEqual(CommandAttempt.objects.count(), 1)

    def test_the_write_permit_is_taken_once(self):
        cmd = self.submit()
        Command.objects.filter(pk=cmd.pk).update(permit_attempt=uuid.uuid4(), permitted_at=timezone.now())
        attempt = self.send(cmd)
        self.assertEqual((attempt.outcome, attempt.reason), (NOT_SENT, "already_permitted"))
        self.assertEqual(self.transport.writes, [])

    def test_gate_closed_refuses_and_writes_nothing(self):
        with override_settings(BDH_DEVICE_WRITE_HOSTS=""):
            cmd = self.submit()
        self.assertEqual((cmd.state, cmd.reason), (REFUSED, "writes_disabled"))
        self.assertEqual(self.transport.writes, [])
        self.assertFalse(Intent.objects.exists())

    def test_gate_closing_after_accept_refuses_at_the_claim(self):
        cmd = self.submit()
        with override_settings(BDH_DEVICE_WRITE_HOSTS=""):
            self.assertIsNone(self.send(cmd))
        self.assertEqual((self.fresh(cmd).state, self.fresh(cmd).reason), (REFUSED, "writes_disabled"))
        self.assertEqual(self.transport.writes, [])
        self.assertFalse(CommandAttempt.objects.exists())  # no reservation taken

    def test_no_approval_refuses(self):
        self.approval.delete()
        cmd = self.submit()
        self.assertEqual((cmd.state, cmd.reason), (REFUSED, "control_not_approved"))

    def test_a_changed_spec_needs_the_approval_renewed(self):
        Mapping.objects.filter(appliance=self.heater).update(version=2)
        self.assertEqual(policy.approval_state(self.heater.pk), "renew")
        self.assertEqual(self.submit().reason, "control_not_approved")

    def assertCommandsThrough(self, publisher):
        """r2 ruling: the target's publisher isn't checked; its admitted build and the approval are."""
        AppInstall.objects.filter(pk=self.install.pk).update(publisher=publisher)
        cmd = self.submit()
        self.assertEqual((cmd.state, cmd.reason), (ACCEPTED, ""))
        self.assertEqual(self.send(cmd).outcome, SENT)
        self.assertEqual(self.fresh(cmd).state, DISPATCHED)
        self.assertEqual(len(self.transport.writes), 1)

    def test_an_admitted_third_party_connector_can_be_commanded(self):
        self.assertCommandsThrough("someoneelse")

    def test_an_admitted_connector_with_no_publisher_can_be_commanded(self):
        self.assertCommandsThrough("")

    def test_a_connector_not_running_its_admitted_build_is_not_admitted(self):
        AppInstall.objects.filter(pk=self.install.pk).update(admitted_image="ghcr.io/x/y@sha256:" + "e" * 64)
        self.assertEqual(self.submit().reason, "not_admitted")

    def test_authority_changed_between_accept_and_claim(self):
        cmd = self.submit()
        from appliances.control import epoch

        epoch.bump(self.heater.pk)
        self.assertIsNone(self.send(cmd))
        self.assertEqual(self.fresh(cmd).reason, "authority_changed")
        self.assertEqual(self.transport.writes, [])

    def test_revocation_landing_before_the_final_check_wins(self):
        cmd = self.submit()

        def revoke():
            raise AssertionError("must not be asked to send")

        real = pipeline.final_check

        def revoke_then_check(*a, **kw):
            ControlApproval.objects.update(revoked_at=timezone.now(), revoked_by_id=self.admin.pk)
            return real(*a, **kw)

        self.transport.before_send = revoke
        with mock.patch.object(pipeline, "final_check", side_effect=revoke_then_check):
            attempt = self.send(cmd)
        self.assertEqual((attempt.outcome, attempt.reason), (NOT_SENT, "control_not_approved"))
        self.assertEqual(self.fresh(cmd).state, REFUSED)

    def test_send_that_may_have_left_is_uncertain_then_timed_out_never_refused(self):
        cmd = self.submit()
        self.transport.raise_on_send = OSError("connection reset mid-write")
        with self.assertLogs("appliances.control.pipeline", "ERROR"):
            attempt = self.send(cmd)
        self.assertEqual(attempt.outcome, UNCERTAIN)
        self.assertEqual(self.fresh(cmd).state, ACCEPTED)
        later = self.fresh(cmd).observe_by + common.OBSERVE_GRACE + timedelta(seconds=1)
        observe.expire(later)
        self.assertEqual(self.fresh(cmd).state, TIMED_OUT)
        self.assertIsNone(self.send(cmd))

    def test_not_sent_on_the_link_refuses_and_frees_the_reservation(self):
        cmd = self.submit()
        self.transport.raise_on_send = NotSent("send_error")
        attempt = self.send(cmd)
        self.assertEqual((attempt.outcome, self.fresh(cmd).state, self.fresh(cmd).reason),
                         (NOT_SENT, REFUSED, "send_error"))
        self.assertTrue(rate.caps(self.heater.pk, "mode", None, common.contract_of(self.heater), timezone.now())[0])

    def test_off_grid_setpoint_is_invalid_translation(self):
        cmd = self.submit("setpoint", 55.5)
        self.assertIsNone(self.send(cmd))
        self.assertEqual(self.fresh(cmd).reason, "invalid_translation")
        self.assertEqual(self.transport.writes, [])

    def test_two_device_commands_are_refused(self):
        cmd = self.submit()
        with mock.patch.object(connector, "translate", return_value=[heater_cmd("mode", "eco")] * 2):
            self.assertIsNone(self.send(cmd))
        self.assertEqual(self.fresh(cmd).reason, "invalid_translation")
        self.assertFalse(CommandAttempt.objects.exists())

    def test_connector_refusal_and_missing_translate(self):
        cmd = self.submit()
        with mock.patch.object(connector, "translate", side_effect=connector.ConnectorMissing("404")):
            self.send(cmd)
        self.assertEqual(self.fresh(cmd).reason, "no_connector")
        cmd = self.submit("setpoint", 50)
        with mock.patch.object(connector, "translate", side_effect=ap.CommandError("not_ready", "x")):
            self.send(cmd)
        self.assertEqual(self.fresh(cmd).reason, "not_ready")

    def test_newest_wins(self):
        first = self.submit("setpoint", 50)
        self.send(first)
        second = self.submit("setpoint", 52)
        self.send(second)
        self.assertEqual((self.fresh(first).state, self.fresh(first).reason), (FAILED, "superseded"))
        self.assertEqual(self.fresh(second).state, DISPATCHED)

    def test_startup_sweep_makes_in_flight_attempts_uncertain_and_never_resends(self):
        cmd = self.submit()
        with mock.patch.object(pipeline, "final_check", return_value=None):
            self.send(cmd)
        self.assertEqual(CommandAttempt.objects.get().outcome, common.CLAIMED)
        self.assertEqual(pipeline.startup_sweep(), 1)
        self.assertEqual(CommandAttempt.objects.get().outcome, UNCERTAIN)
        self.assertIsNone(self.send(cmd))
        self.assertEqual(self.transport.writes, [])

    def test_guest_cant_change_the_heater(self):
        cmd = pipeline.accept(self.heater, "mode", "eco", principal_class=common.GUEST, via="page")
        self.assertEqual((cmd.state, cmd.reason), (REFUSED, "guest_not_allowed"))

    def test_invalid_value_and_unknown_control(self):
        self.assertEqual(self.submit("mode", "turbo").reason, "invalid_value")
        self.assertEqual(self.submit("fan", 1).reason, "unknown_control")

    def test_a_non_staff_user_is_bad_ticket(self):
        user = get_user_model().objects.create_user("guest")
        self.assertEqual(self.submit(user=user).reason, "bad_ticket")


class RequestIdTests(ControlBase):
    def test_the_same_request_id_gives_the_same_command(self):
        a = self.submit(request_id="r1")
        b = self.submit(request_id="r1")
        self.assertEqual(a.pk, b.pk)
        self.assertEqual(Command.objects.count(), 1)

    def test_a_reused_request_id_for_another_payload_is_refused(self):
        self.submit(request_id="r1")
        other = self.submit("mode", "eco", request_id="r1")
        self.assertEqual((other.state, other.reason, other.command_id), (REFUSED, "request_id_reused", None))
        self.assertEqual(Command.objects.count(), 1)

    def test_scope_is_per_user(self):
        other = get_user_model().objects.create_user("anna", is_staff=True)
        self.assertNotEqual(self.submit(request_id="r1").pk, self.submit(request_id="r1", user=other).pk)

    def test_a_replayed_accept_carries_the_marker_and_the_original_command(self):
        # SDK 0.66 client.command settles a retry after a maybe-sent attempt only on replayed + same id.
        first = results.to_dict(self.submit(request_id="r1"), self.heater)
        self.assertEqual((first["request_id"], first["replayed"]), ("r1", False))
        again = results.to_dict(self.submit(request_id="r1"), self.heater)
        self.assertEqual((again["request_id"], again["replayed"]), ("r1", True))
        self.assertEqual((again["command_id"], again["state"]), (first["command_id"], ACCEPTED))
        self.assertEqual(Command.objects.count(), 1)

    def test_a_replayed_refusal_is_the_original_refusal_not_a_fresh_check(self):
        ControlApproval.objects.update(revoked_at=timezone.now())
        first = results.to_dict(self.submit(request_id="r2"), self.heater)
        self.assertEqual((first["state"], first["reason"], first["replayed"]), (REFUSED, "control_not_approved", False))
        self.assertTrue(CommandRequest.objects.filter(scope=f"ui:{self.admin.pk}", request_id="r2").exists())
        approve(self.heater, self.admin)  # a fresh check would now accept it
        again = results.to_dict(self.submit(request_id="r2"), self.heater)
        self.assertEqual((again["state"], again["reason"], again["command_id"], again["request_id"], again["replayed"]),
                         (REFUSED, "control_not_approved", first["command_id"], "r2", True))
        self.assertEqual(Command.objects.count(), 1)
        self.assertFalse(Intent.objects.exists())

    def test_a_reused_id_and_an_unscoped_command_are_never_marked_replayed(self):
        self.submit(request_id="r3")
        reused = results.to_dict(self.submit("mode", "eco", request_id="r3"), self.heater)
        self.assertEqual((reused["reason"], reused["replayed"]), ("request_id_reused", False))
        plain = results.to_dict(self.submit("mode", "eco"), self.heater)
        self.assertNotIn("replayed", plain)
        self.assertNotIn("request_id", plain)


class EpochRowTests(ControlBase):
    """S15: every appliance has its epoch row, or no command on it can pass (a missing row reads as
    authority_changed)."""

    def test_a_new_appliance_gets_its_epoch_row_when_it_is_made(self):
        other = appliance(self.install, key="cellar", name="Cellar")
        self.assertEqual(epoch.current(other.pk)[1], 0)
        self.assertTrue(epoch.usable(epoch.current(other.pk)))

    def test_one_an_older_image_made_gets_its_row_at_approval_then_commands_pass(self):
        # A rollback: the previous image made this appliance, with no epoch row, and 0009 won't run again.
        AuthEpoch.objects.filter(appliance=self.heater).delete()
        ControlApproval.objects.all().delete()
        self.assertEqual(self.submit("mode", "eco").reason, "authority_changed")
        policy.approve(self.heater.pk, self.admin)
        self.assertEqual(epoch.current(self.heater.pk)[1], 0)
        self.assertEqual(self.submit("mode", "eco").state, ACCEPTED)

    def test_approval_never_resets_an_existing_epoch(self):
        # Start well above 0: a reset to 0 followed by the bump would read 1, not 6.
        AuthEpoch.objects.filter(appliance=self.heater).update(auth_epoch=5)
        policy.approve(self.heater.pk, self.admin)  # replaces the live approval: one bump, never a reset
        self.assertEqual(epoch.current(self.heater.pk)[1], 6)


class RateTests(ControlBase):
    def test_admin_quota_then_force(self):
        for _ in range(6):
            self.assertEqual(self.submit("mode", "eco").state, ACCEPTED)
        limited = self.submit("mode", "eco")
        self.assertEqual(limited.reason, "rate_limited")
        ok, nxt = rate.class_quota(self.heater.pk, "mode", common.contract_of(self.heater).controls["mode"],
                                   common.ADMIN, timezone.now())
        self.assertFalse(ok)
        self.assertIsNotNone(nxt)
        self.assertEqual(self.submit("mode", "eco", force=True).state, ACCEPTED)

    def _attempt(self, outcome, sent_ago=None, claimed_ago=0, send_by_ago=None):
        now = timezone.now()
        cmd = Command.objects.create(
            command_id=uuid.uuid4(), correlation_id=uuid.uuid4(), appliance_id=self.heater.pk, contract=TYPE,
            control="setpoint", value=50, kind="state", principal_class="admin", via="screen", origin="ui",
            binding_gen=0, auth_epoch=0, state=TIMED_OUT, issued_at=now, send_by=now, settled_at=now)
        return CommandAttempt.objects.create(
            attempt_id=uuid.uuid4(), command=cmd, n=1, binding_id=0, mapping_version=1, transport=common.INHUB,
            outcome=outcome, claimed_at=now - timedelta(minutes=claimed_ago),
            send_by=now - timedelta(minutes=send_by_ago if send_by_ago is not None else claimed_ago),
            sent_at=(now - timedelta(minutes=sent_ago)) if sent_ago is not None else None)

    def _cap_ok(self):
        return rate.caps(self.heater.pk, "mode", None, common.contract_of(self.heater), timezone.now())[0]

    def test_the_appliance_cap_counts_physical_sends_by_send_time(self):
        for _ in range(19):
            self._attempt(SENT, sent_ago=5)
        self.assertTrue(self._cap_ok())
        self._attempt(SENT, sent_ago=59, claimed_ago=61)  # claimed outside the hour, sent inside it
        self.assertFalse(self._cap_ok())
        cmd = self.submit("vacation", True, force=True)
        self.assertEqual(cmd.reason, "cap_reached")

    def test_not_sent_never_counts_and_outstanding_always_does(self):
        for _ in range(19):
            self._attempt(SENT, sent_ago=5)
        self._attempt(NOT_SENT, claimed_ago=1)
        self.assertTrue(self._cap_ok())
        self._attempt(common.CLAIMED, claimed_ago=120)
        self.assertFalse(self._cap_ok())

    def test_uncertain_counts_until_its_latest_send_leaves_the_window(self):
        for _ in range(19):
            self._attempt(SENT, sent_ago=5)
        self._attempt(UNCERTAIN, claimed_ago=59, send_by_ago=59)
        self.assertFalse(self._cap_ok())
        CommandAttempt.objects.filter(outcome=UNCERTAIN).update(send_by=timezone.now() - timedelta(minutes=61))
        self.assertTrue(self._cap_ok())

    def test_own_reservation_doesnt_block_its_final_check(self):
        for _ in range(19):
            self._attempt(SENT, sent_ago=5)
        cmd = self.submit("vacation", True)
        self.assertEqual(self.send(cmd).outcome, SENT)


class ObserveTests(ControlBase):
    def test_a_reading_from_before_the_send_doesnt_count(self):
        cmd = self.submit()
        self.send(cmd)
        self.reading({"mode_setting": "high_demand"}, fence={"water_heater": (1, 10)})  # seq == seq_at_send
        self.assertEqual(self.fresh(cmd).state, DISPATCHED)
        self.reading({"mode_setting": "high_demand"}, fence={"water_heater": (2, 1)})  # a later session
        self.assertEqual(self.fresh(cmd).state, OBSERVED)

    def test_a_reading_after_observe_by_doesnt_count(self):
        cmd = self.submit()
        self.send(cmd)
        late = (self.fresh(cmd).observe_by + common.OBSERVE_GRACE + timedelta(seconds=1)).timestamp()
        self.reading({"mode_setting": "high_demand"}, at=late)
        self.assertEqual(self.fresh(cmd).state, DISPATCHED)

    def test_another_binding_doesnt_count(self):
        cmd = self.submit()
        self.send(cmd)
        CommandAttempt.objects.update(binding_id=-1)
        self.reading({"mode_setting": "high_demand"})
        self.assertEqual(self.fresh(cmd).state, DISPATCHED)

    def test_setpoint_within_tolerance_is_observed(self):
        cmd = self.submit("setpoint", 49)
        self.send(cmd)
        self.reading({"setpoint": 48.88889})
        self.assertEqual(self.fresh(cmd).state, OBSERVED)

    def test_another_value_after_settling_is_not_applied(self):
        cmd = self.submit("mode", "electric")
        self.send(cmd)
        sent = CommandAttempt.objects.get().sent_at
        self.reading({"mode_setting": "eco"}, at=(sent + common.SETTLE + timedelta(seconds=1)).timestamp())
        self.assertEqual(self.fresh(cmd).state, DISPATCHED)
        observe.expire(self.fresh(cmd).observe_by + common.OBSERVE_GRACE + timedelta(seconds=1))
        done = self.fresh(cmd)
        self.assertEqual((done.state, done.reason, done.value_observed), (FAILED, "not_applied", "eco"))
        self.assertFalse(Intent.objects.filter(ended_at__isnull=True).exists())

    def test_no_reading_times_out(self):
        cmd = self.submit()
        self.send(cmd)
        observe.expire(self.fresh(cmd).observe_by + common.OBSERVE_GRACE + timedelta(seconds=1))
        self.assertEqual(self.fresh(cmd).state, TIMED_OUT)

    def test_a_change_at_the_heater_raises_the_override_and_an_admin_change_clears_it(self):
        cmd = self.submit("mode", "high_demand")
        self.send(cmd)
        self.reading({"mode_setting": "high_demand"})
        self.reading({"mode_setting": "electric"}, at=timezone.now().timestamp() + 5)
        o = ControlOverride.objects.get(cleared_at__isnull=True)
        self.assertEqual((o.value_reported, o.value_intended), ("electric", "high_demand"))
        guest = pipeline.accept(self.heater, "mode", "eco", principal_class=common.HUB, via="hub", origin="hub")
        self.assertEqual(guest.reason, "local_override")
        self.submit("mode", "high_demand")
        self.assertFalse(ControlOverride.objects.filter(cleared_at__isnull=True).exists())

    def test_three_failures_raise_control_failed(self):
        for _ in range(3):
            cmd = self.submit("setpoint", 50, force=True)
            self.send(cmd)
            observe.expire(self.fresh(cmd).observe_by + common.OBSERVE_GRACE + timedelta(seconds=1))
        cond = observe.failed_condition(self.heater)
        self.assertEqual(cond.family, ap.CONTROL_FAILED)
        self.assertIn("couldn't set", cond.headline)

    def test_an_uncertain_send_shows_checking_and_ends_set_never_sent(self):
        cmd = self.submit()
        self.transport.raise_on_send = RuntimeError("socket reset mid-write")
        self.assertEqual(self.send(cmd).outcome, common.UNCERTAIN)
        got = results.to_dict(self.fresh(cmd))
        self.assertEqual((got["words"], got["tone"], got["final"]), ("Checking", "pending", False))
        self.reading({"mode_setting": "high_demand"}, fence={"water_heater": (2, 1)})
        got = results.to_dict(self.fresh(cmd), self.heater)
        self.assertEqual((got["state"], got["words"], got["tone"]), (OBSERVED, "Set", "good"))

    # -- which frame a reading came from (finding 3) ------------------------------------------------

    def test_a_frame_taken_before_observe_by_and_delivered_in_the_grace_counts(self):
        cmd = self.submit()
        self.send(cmd)
        by = self.fresh(cmd).observe_by
        taken, delivered = (by - timedelta(seconds=1)).timestamp(), (by + timedelta(seconds=3)).timestamp()
        self.reading({"mode_setting": "high_demand"}, fence={"water_heater": (1, 11, taken)}, at=delivered)
        cmd = self.fresh(cmd)
        self.assertEqual(cmd.state, OBSERVED)
        self.assertEqual(cmd.observed_at.timestamp(), taken)

    def test_a_frame_taken_after_observe_by_never_counts_even_inside_the_grace(self):
        cmd = self.submit()
        self.send(cmd)
        by = self.fresh(cmd).observe_by
        taken = (by + timedelta(seconds=2)).timestamp()
        self.reading({"mode_setting": "high_demand"}, fence={"water_heater": (1, 11, taken)}, at=taken + 1)
        self.assertEqual(self.fresh(cmd).state, DISPATCHED)
        observe.expire(by + common.OBSERVE_GRACE + timedelta(seconds=1))
        self.assertEqual(self.fresh(cmd).state, TIMED_OUT)

    def test_a_cached_frame_is_not_made_new_by_a_fresh_frame_of_another_role(self):
        """The heater's frame (the old value) arrived 0.1 s after the send, before the board settled; a
        tank-temperature frame 15 s later makes the snapshot new, not the heater's value: no mismatch."""
        cmd = self.submit("mode", "electric")
        self.send(cmd)
        sent = CommandAttempt.objects.get().sent_at.timestamp()
        self.reading({"mode_setting": "eco", "upper_temp": 52.0},
                     fence={"water_heater": (1, 11, sent + 0.1), "upper_temp": (1, 12, sent + 15)}, at=sent + 15)
        self.assertIsNone(self.fresh(cmd).value_observed)
        observe.expire(self.fresh(cmd).observe_by + common.OBSERVE_GRACE + timedelta(seconds=1))
        done = self.fresh(cmd)
        self.assertEqual((done.state, done.reason), (TIMED_OUT, ""))

    def test_a_settled_heater_frame_with_another_value_is_not_applied(self):
        cmd = self.submit("mode", "electric")
        self.send(cmd)
        sent = CommandAttempt.objects.get().sent_at.timestamp()
        self.reading({"mode_setting": "eco"}, fence={"water_heater": (1, 11, sent + 11)}, at=sent + 11)
        observe.expire(self.fresh(cmd).observe_by + common.OBSERVE_GRACE + timedelta(seconds=1))
        self.assertEqual((self.fresh(cmd).state, self.fresh(cmd).reason), (FAILED, "not_applied"))


class ExternalChangeTests(ControlBase):
    """S10: a change at the heater (not by a hub command) is recorded as an ``external_change`` event,
    whether or not the control alerts; against an active intent it raises the override (alerting) or
    ends the intent quietly. A session's first reading is its baseline, never a change (finding 6)."""

    def setUp(self):
        super().setUp()
        cmd = self.submit("mode", "high_demand")
        self.send(cmd)
        self.reading({"mode_setting": "high_demand"})
        self.assertEqual(self.fresh(cmd).state, OBSERVED)
        self.intent = Intent.objects.get(command=cmd)

    def events(self):
        self.heater.refresh_from_db()
        return [e for e in self.heater.recent_events or [] if e["kind"] == observe.EXTERNAL_CHANGE]

    def later(self, values, seconds=5):
        self.reading(values, at=timezone.now().timestamp() + seconds)

    def quiet(self, name):
        """The contract with ``name`` not alerting (every water_heater/1 control alerts)."""
        real = observe.contract_of

        def contract_of(appliance):
            c = real(appliance)
            ctl = dataclasses.replace(c.controls[name], alert_external=False)
            return dataclasses.replace(c, controls={**c.controls, name: ctl})

        return mock.patch.object(observe, "contract_of", side_effect=contract_of)

    def test_a_reconnect_baseline_is_not_a_change(self):
        self.baseline.clear()  # a new link session
        self.later({"mode_setting": "electric"})
        self.assertFalse(ControlOverride.objects.exists())
        self.assertEqual(self.events(), [])
        self.assertIsNone(Intent.objects.get(pk=self.intent.pk).ended_at)

    def test_an_unrelated_update_carrying_a_cached_mismatch_is_not_a_change(self):
        self.baseline.clear()
        self.later({"mode_setting": "electric"})  # the baseline
        self.later({"mode_setting": "electric", "upper_temp": 52.5}, seconds=20)  # only the tank moved
        self.assertFalse(ControlOverride.objects.exists())
        self.assertEqual(self.events(), [])

    def test_a_change_on_an_alerting_control_raises_the_override_and_records_the_event(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.later({"mode_setting": "electric"})
        o = ControlOverride.objects.get(cleared_at__isnull=True)
        self.assertEqual((o.control, o.value_reported, o.value_intended), ("mode", "electric", "high_demand"))
        self.assertEqual([e["data"] for e in self.events()],
                         [{"changes": [{"control": "mode", "from": "high_demand", "to": "electric"}]}])

    def test_a_change_on_a_quiet_control_ends_the_intent_and_still_records_the_event(self):
        with self.quiet("mode"), self.captureOnCommitCallbacks(execute=True) as hooks:
            self.later({"mode_setting": "electric"})
        self.assertFalse(ControlOverride.objects.exists())
        self.assertEqual(Intent.objects.get(pk=self.intent.pk).ended_how, "external")
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(len(hooks), 1)  # the history write

    def test_a_change_with_no_intent_is_still_recorded(self):
        Intent.objects.update(ended_at=timezone.now(), ended_how="expired")
        self.later({"setpoint": 50.0})  # the baseline for the setpoint
        self.later({"setpoint": 55.0}, seconds=10)
        self.assertFalse(ControlOverride.objects.exists())
        self.assertEqual([e["data"]["changes"] for e in self.events()],
                         [[{"control": "setpoint", "from": 50.0, "to": 55.0}]])

    def test_the_hubs_own_change_is_not_external(self):
        cmd = self.submit("mode", "eco")
        self.send(cmd)
        self.later({"mode_setting": "eco"})
        self.assertEqual(self.fresh(cmd).state, OBSERVED)
        self.assertEqual(self.events(), [])

    def test_an_older_decode_finishing_late_never_rewinds_the_baseline(self):
        """Two flushes decode at once and the older finishes last: it is not matched, so the baseline
        stays at the newer reading and no change is invented (back, then forward again)."""
        Intent.objects.update(ended_at=timezone.now(), ended_how="expired")
        runner = worker.Runner(next(iter(worker.Manager().wanted().values())),
                               decode_apply=lambda decoded, source: decoded,
                               write_status=lambda status, evaluate: None)
        runner.reported = self.baseline  # high_demand, from setUp's readback
        t, s = timezone.now().timestamp(), worker.next_session()

        def flush(seq, mode, ago):
            decoded = ap.Decoded(values={"mode_setting": mode}, observed_at=t - ago)
            runner._decode_apply_observe(decoded, ap.ESPHOME, {"water_heater": (s, seq, t - ago)})

        with mock.patch("django.db.close_old_connections"):  # the test's transaction stays open
            flush(3, "electric", 1)   # newer: the panel changed it
            flush(2, "high_demand", 2)  # older, finished late
            flush(4, "electric", 0)   # nothing changed since 3
        self.assertEqual(self.baseline["mode_setting"], "electric")
        self.assertEqual([e["data"]["changes"] for e in self.events()],
                         [[{"control": "mode", "from": "high_demand", "to": "electric"}]])

    def test_an_older_decode_finishing_late_writes_nothing_on_the_real_apply_path(self):
        """The production decode-and-apply path (only the connector's decode RPC is stubbed): the newer
        decode applies, then the older one finishes. It is dropped before any write: no signal raised,
        no event appended, no value or baseline rewound, and no external change logged."""
        runner = worker.Runner(next(iter(worker.Manager().wanted().values())),
                               write_status=lambda status, evaluate: None)
        self.assertEqual(runner._decode_apply, runner._default_decode_apply)
        runner.reported = self.baseline
        t, s = timezone.now().timestamp(), worker.next_session()
        decodes = {
            "newer": ap.Decoded(values={"mode_setting": "electric"}, observed_at=t - 1),
            "older": ap.Decoded(values={"mode_setting": "high_demand"}, observed_at=t - 2,
                                events=(ap.Event("alarm", t - 2, {"code": "E7"}),),
                                signals=(ap.Signal.from_dict(signal("E7", ap.VENDOR_ALARM, ap.CHECK)),)),
        }

        def state():
            self.heater.refresh_from_db()
            return (sorted(CurrentValue.objects.values_list("sensor", "value", "observed_at")),
                    sorted(ActiveSignal.objects.values_list("code", flat=True)),
                    list(self.heater.recent_events or []), dict(self.baseline))

        def decode(appliance, snap, **kw):  # the connector answers (recorded as the real RPC does)
            row = AppInstall.objects.get(pk=self.install.pk)
            connector._record((row.admitted_image, tokens.fingerprint(tokens.token_for(row))))
            return decodes[snap]

        with mock.patch.object(connector, "decode", side_effect=decode), \
                mock.patch("django.db.close_old_connections"):  # the test's transaction stays open
            runner._decode_apply_observe("newer", ap.ESPHOME, {"water_heater": (s, 3, t - 1)})
            after_newer = state()
            runner._decode_apply_observe("older", ap.ESPHOME, {"water_heater": (s, 2, t - 2)})
        self.assertEqual(after_newer[3]["mode_setting"], "electric")
        self.assertEqual(state(), after_newer)
        self.assertFalse(ActiveSignal.objects.filter(code="E7").exists())
        self.assertEqual(len(self.events()), 1)  # only the newer decode's change


class SessionTests(SimpleTestCase):
    def test_a_session_is_later_than_the_last_persisted_one_when_the_clock_went_back(self):
        with mock.patch.object(worker, "_last_session", 0), \
                mock.patch.object(worker.time, "time_ns", return_value=1_000):
            self.assertEqual(worker.next_session(5_000), 5_001)
            self.assertEqual(worker.next_session(5_000), 5_002)
            self.assertEqual(worker.next_session(), 5_003)

    def test_a_fence_mark_is_its_newest_frame(self):
        self.assertEqual(worker.fence_mark({"a": (7, 3, 1.0), "b": (7, 9), "c": (6, 50, 2.0)}), (7, 9))
        self.assertEqual(worker.fence_mark({}), (0, 0))


class HandoffTests(SimpleTestCase):
    """InHubEsphome's handoff with a real event loop and a runner double (no database)."""

    class Runner:
        def __init__(self, loop):
            self.loop = loop
            self.ticket = (1, 2, 3, 1, IMAGE)
            self.writes = []

        async def handoff(self, h):
            with h.lock:
                if h.abandoned:
                    return
                self.writes.append(h.translated.command)
                h.result = Sent(1, 5, FAKE)

    def setUp(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)
        self.runner = self.Runner(self.loop)
        self.transport = InHubEsphome(lambda pk: self.runner)  # looked up at each call
        self.translated = Translated("water_heater", heater_cmd("mode", "eco"), 1, self.runner)

    def _stop(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        self.loop.close()

    def test_sent(self):
        got = self.transport.send(1, self.runner.ticket, self.translated, 9e9)
        self.assertEqual(got.seq, 5)
        self.assertEqual(len(self.runner.writes), 1)

    def test_a_blocked_loop_times_out_and_never_sends_later(self):
        release = threading.Event()
        self.loop.call_soon_threadsafe(release.wait, 5)  # blocks the loop
        with self.assertRaises(NotSent) as got:
            self.transport.send(1, self.runner.ticket, self.translated, 9e9, wait=0.2)
        self.assertEqual(got.exception.reason, "handoff_timeout")
        release.set()
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0), self.loop).result(5)
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0.05), self.loop).result(5)
        self.assertEqual(self.runner.writes, [])

    def test_a_replaced_runner_writes_nothing(self):
        """The command was checked against one Runner; another one now serves the same ticket (a
        restart), possibly at the same session number: nothing is handed to it (finding 2)."""
        old = self.runner
        self.runner = self.Runner(self.loop)
        with self.assertRaises(NotSent) as got:
            self.transport.send(1, self.runner.ticket, self.translated, 9e9)
        self.assertEqual(got.exception.reason, "source_unavailable")
        self.assertEqual((old.writes, self.runner.writes), ([], []))

    def test_another_binding_has_no_link(self):
        with self.assertRaises(NotSent) as got:
            self.transport.send(1, (1, 9, 3, 1, IMAGE), self.translated, 9e9)
        self.assertEqual(got.exception.reason, "source_unavailable")


class GateTests(SimpleTestCase):
    def test_exact_pairs(self):
        self.assertEqual(gate.parse("127.0.0.1:6053, [::1]:6054"), frozenset({("127.0.0.1", 6053), ("::1", 6054)}))
        self.assertEqual(gate.parse(""), frozenset())

    def test_wildcards_and_ranges_close_the_gate(self):
        for raw in ("*", "*:6053", "192.0.2.0/24:6053", "127.0.0.1", "127.0.0.1:0", "127.0.0.1:x",
                    "127.0.0.1:6053-6060", "no-such-host.invalid:6053"):
            with self.subTest(raw=raw), override_settings(BDH_DEVICE_WRITE_HOSTS=raw), \
                    self.assertLogs("appliances.control.gate", "ERROR"):
                self.assertFalse(gate.is_open())
                self.assertEqual(gate.describe(), "off")

    @override_settings(BDH_DEVICE_WRITE_HOSTS="127.0.0.1:6053")
    def test_allows_the_peer_only(self):
        self.assertTrue(gate.allows(("127.0.0.1", 6053)))
        self.assertTrue(gate.allows(("::ffff:127.0.0.1", 6053, 0, 0)))
        self.assertFalse(gate.allows(("127.0.0.1", 6054)))
        self.assertFalse(gate.allows(("127.0.0.2", 6053)))
        self.assertFalse(gate.allows(None))
        self.assertEqual(gate.describe(), "on (1 host)")

    def test_off_by_default(self):
        self.assertEqual(gate.describe(), "off")


def board_targets(info):
    """The board's grid spelled out (test-side only; the hub checks membership in constant space)."""
    lo, hi, step = climate_grid(info)
    k = math.floor(lo / step + 1e-3) + 1
    out = [lo]
    while k * step <= hi + 1e-3:
        if k * step > lo + 1e-3:
            out.append(round(k * step, 6))
        k += 1
    return out


class GridTests(SimpleTestCase):
    def test_the_board_grid(self):
        grid = board_targets(CLIMATE)
        self.assertEqual(len(grid), 18)
        self.assertAlmostEqual(grid[0], 43.33333)
        self.assertEqual(grid[1:3], [44.0, 45.0])
        self.assertEqual(grid[-1], 60.0)
        g = climate_grid(CLIMATE)
        for target in grid:
            self.assertTrue(on_grid(target, g), target)
        for target in (43.0, 43.5, 44.5, 59.99, 60.5, 61.0):
            self.assertFalse(on_grid(target, g), target)

    def test_every_grid_value_reads_back_within_tolerance_rounded_or_truncated(self):
        ctl = common.contract_of(TYPE).controls["setpoint"]
        for target in board_targets(CLIMATE):
            f = target * 9 / 5 + 32
            for stored in (round(f), int(f)):
                stored = min(max(stored, 110), 140)
                back = round((stored - 32) * 5 / 9, 5)
                with self.subTest(target=target, stored=stored):
                    self.assertTrue(observe.matches(ctl, target, back), (target, back))

    def test_off_board_values(self):
        for cmd in (ap.ClimateCmd("water_heater", target_c=61.0), ap.ClimateCmd("water_heater", target_c=44.5),
                    ap.ClimateCmd("water_heater", preset="Turbo"), ap.SelectCmd("vacation", "Weekend")):
            with self.subTest(cmd=cmd), self.assertRaises(NotSent) as got:
                check_on_board(cmd, SELECT if cmd.kind == "select" else CLIMATE)
            self.assertEqual(got.exception.reason, "invalid_translation")
        with self.assertRaises(NotSent) as got:
            check_on_board(ap.SelectCmd("vacation", "Off"), None)
        self.assertEqual(got.exception.reason, "not_ready")

    def test_board_metadata_is_checked_in_constant_space(self):
        """A tiny step over a wide range used to spell out every grid point (memory in proportion to
        the board's metadata); now it is invalid metadata, and a valid grid costs the same at any size."""
        import tracemalloc

        cmd = ap.ClimateCmd("water_heater", target_c=50.0)
        tiny = Info(**dict(CLIMATE.__dict__, visual_min_temperature=0.0, visual_max_temperature=100.0,
                           visual_target_temperature_step=1e-4))
        tracemalloc.start()
        try:
            with self.assertRaises(NotSent) as got:
                check_on_board(cmd, tiny)
            _now, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(got.exception.reason, "invalid_translation")
        self.assertLess(peak, 64 * 1024)

    def test_non_finite_or_impossible_metadata_and_targets_are_refused(self):
        base = {"visual_min_temperature": 43.33333, "visual_max_temperature": 60.0,
                "visual_target_temperature_step": 1.0}
        bad = [("visual_min_temperature", math.nan), ("visual_max_temperature", math.inf),
               ("visual_target_temperature_step", math.nan), ("visual_target_temperature_step", math.inf),
               ("visual_target_temperature_step", -1.0), ("visual_target_temperature_step", 0.001),
               ("visual_max_temperature", 10.0), ("visual_max_temperature", 1e9), ("visual_min_temperature", "x")]
        for name, value in bad:
            info = Info(**dict(CLIMATE.__dict__, **{**base, name: value}))
            with self.subTest(**{name: value}), self.assertRaises(NotSent) as got:
                check_on_board(ap.ClimateCmd("water_heater", target_c=50.0), info)
            self.assertEqual(got.exception.reason, "invalid_translation")
        g = climate_grid(CLIMATE)
        for target in (math.nan, math.inf, -math.inf):
            self.assertFalse(on_grid(target, g), target)


class WordsTests(SimpleTestCase):
    HERE = Path(__file__).resolve().parent.parent / "control"

    def test_every_reason_the_hub_reports_has_words(self):
        found = set(policy.ORDER)
        for path in self.HERE.glob("*.py"):
            text = path.read_text()
            found |= set(re.findall(r'NotSent\("([a-z_]+)"', text))
            found |= set(re.findall(r'_refuse\([^)]*"([a-z_]+)"', text))
            found |= set(re.findall(r'reasons\.append\("([a-z_]+)"\)', text))
        found |= {"request_id_reused", "rate_limited", "superseded", "not_applied", "unknown_control",
                  "invalid_value"}
        missing = sorted(r for r in found if r not in ap.REASONS)
        self.assertEqual(missing, [])
        for r in sorted(found - set(ap.FAILED_REASONS)):
            ap.result_text("refused", r)

    def test_reason_order_is_total(self):
        self.assertEqual(policy.first(["cap_reached", "authority_changed", "writes_disabled"]), "authority_changed")
        self.assertEqual(policy.first(["deadline", "control_not_approved"]), "control_not_approved")
        for i, a in enumerate(policy.ORDER):
            for b in policy.ORDER[i + 1:]:
                self.assertEqual(policy.first([b, a]), a)

    def test_the_result_words_each_state_shows(self):
        """§7.1, row by row: (state, reason, past send_by) -> (words, tone, detail)."""
        now = timezone.now()
        rows = [
            ("accepted", None, False, ("Sending", "pending", "")),
            ("accepted", None, True, ("Checking", "pending", "Waiting to hear from the water heater")),
            ("dispatched", None, False, ("Sent", "good", "Waiting for the water heater")),
            ("timed_out", None, False, ("Not confirmed", "warn",
                                        "It may still change. This shows the water heater's next reading.")),
            ("refused", "writes_disabled", False, None),
        ]
        for state, reason, late, want in rows:
            cmd = mock.Mock(spec=["state", "reason", "send_by", "pk", "command_id", "control"], state=state,
                            reason=reason, send_by=now - timedelta(seconds=1) if late else now + timedelta(seconds=9),
                            pk=None, command_id=None, control="")
            got = results.to_dict(cmd, now=now)
            with self.subTest(state=state, late=late):
                if want is None:
                    self.assertNotIn(got["words"], ("Checking", "Sent", "Set"))
                    continue
                self.assertEqual((got["words"], got["tone"], got["detail"]), want)
                self.assertNotEqual(got["tone"] if got["words"] == "Checking" else "", "good")

    def test_value_words(self):
        heater = mock.Mock(type=TYPE)
        self.assertEqual(results.value_words(heater, "mode", "eco"), "Energy Saver")
        self.assertEqual(results.value_words(heater, "vacation", True), "Vacation On")
        with mock.patch("bdh_sdk.units.system", return_value="imperial"):
            self.assertEqual(results.value_words(heater, "setpoint", 48.88889), "120°F")
        with mock.patch("bdh_sdk.units.system", return_value="metric"):
            self.assertEqual(results.value_words(heater, "setpoint", 55), "55°C")
        contract = common.contract_of(TYPE)
        for value in contract.controls["mode"].values:
            self.assertIn(value, results.MODE_WORDS)
        for ctl in contract.controls.values():
            self.assertTrue(ctl.label)


class NeverTheRealHeaterTests(SimpleTestCase):
    """Plan §6.2: the Sun Peaks board's address and name never appear in test or rehearsal config."""

    def test_not_in_tests_or_the_runner(self):
        banned = ("192.168." + "10.28", "econet" + "-hpwh")
        root = Path(__file__).resolve().parents[2]
        paths = [*root.glob("appliances/tests/*.py"), *root.glob("*/tests/*.py"), root / "hub" / "test_runner.py",
                 *root.glob("docker/*compose*.yml"), *root.glob(".github/workflows/*.yml")]
        hits = [f"{p.relative_to(root)}: {b}" for p in paths if p.is_file() for b in banned if b in p.read_text()]
        self.assertEqual(hits, [])
