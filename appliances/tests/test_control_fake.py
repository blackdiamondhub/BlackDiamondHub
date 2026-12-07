"""M3 control against the fake board (plan §8.2): a real source worker (``worker.Runner``, aioesphomeapi)
connected to ``bdh_fake_esphome``'s ``econet_hpwh`` profile on 127.0.0.1, the in-hub transport, the write
gate and the readback. Nothing here can reach a real device: the fake listens on loopback only, and the
test runner refuses any other ESPHome host (``hub.test_runner``).

Skipped when ``bdh_fake_esphome`` isn't installed (``requirements-test.txt``), except under
``BDH_REQUIRE_FAKE_DEVICE=1`` (CI), where its absence fails the run instead.
"""
import os
import time
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import close_old_connections
from django.test import TransactionTestCase, override_settings, tag
from django.utils import timezone

from bdh_sdk import appliances as ap

from appliances import connector, worker
from appliances.control import observe, pipeline
from appliances.control.common import DISPATCHED, OBSERVED, REFUSED, SENT, TIMED_OUT
from appliances.control.transport import InHubEsphome
from appliances.models import AuthEpoch, Command, CommandAttempt, ControlOverride, Intent
from broker import tokens
from broker.models import AppInstall

from .base import appliance, approved_mapping, supervisor_runs_admitted
from .test_control import CTRL_ROLES, CTRL_SPEC, approve, control_connector, heater_cmd

try:
    from bdh_fake_esphome import FakeDevice, ThreadedFakeServer, load_profile
except ImportError:  # pragma: no cover - CI installs it and sets BDH_REQUIRE_FAKE_DEVICE
    if os.environ.get("BDH_REQUIRE_FAKE_DEVICE") == "1":
        raise
    FakeDevice = None

PRESET_MODE = {"Off": "off", "Eco Mode": "eco", "Heat Pump": "heat_pump", "High Demand": "high_demand",
               "Electric": "electric"}
WAIT = 15  # seconds: an upper bound on a loopback round trip, never a pacing delay


def decode(snapshot, source):
    """What rheem_hpwh decodes from the board, for the controls only (the connector isn't running here)."""
    values = {}
    heater = snapshot.states.get("water_heater")
    if heater is not None:
        values["setpoint"] = heater.attributes.get("temperature")
        values["mode_setting"] = PRESET_MODE.get(heater.attributes.get("preset"))
    vacation = snapshot.states.get("vacation")
    if vacation is not None:
        values["vacation_on"] = vacation.state == "Permanent"
    return ap.Decoded(values=values, observed_at=max(rs.observed_at for rs in snapshot.states.values()))


def until(what, check, timeout=WAIT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        got = check()
        if got:
            return got
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


class FakeBoardRig(TransactionTestCase):
    """The fake board, a source worker on it, the in-hub transport and an approved heater (no tests)."""

    def setUp(self):
        if FakeDevice is None:
            self.skipTest("bdh_fake_esphome isn't installed")
        # The board applies only when the test releases it (no timing), and reconnects wait.
        self.device = FakeDevice(load_profile("econet_hpwh"), latency=600)
        self.server = ThreadedFakeServer(self.device).start()
        self.addCleanup(self.server.stop)
        self.assertEqual(self.server.host, "127.0.0.1")
        self.gate = f"127.0.0.1:{self.server.port}"
        self.enterContext(override_settings(BDH_DEVICE_WRITE_HOSTS=self.gate))
        for name, value in (("DEBOUNCE", 0.02), ("BACKOFF", (600,)), ("HEARTBEAT", 600)):
            self.enterContext(mock.patch.object(worker, name, value))

        supervisor_runs_admitted(self, spec=CTRL_SPEC)
        self.install = control_connector()
        self.heater = appliance(self.install)
        AuthEpoch.objects.get_or_create(appliance=self.heater)
        approved_mapping(self.heater, host="127.0.0.1", esphome_port=self.server.port, ha_instance="",
                         spec=CTRL_SPEC, roles=CTRL_ROLES)
        self.admin = get_user_model().objects.create_user("stefan", is_staff=True, first_name="Stefan")
        approve(self.heater, self.admin)
        self.enterContext(mock.patch.object(connector, "translate", side_effect=self._translate))

        self.readings = []
        real = observe.on_readings

        def seen(ticket, decoded, fence, now_ts=None, **kw):
            real(ticket, decoded, fence, now_ts, **kw)
            self.readings.append(dict(decoded.values))

        self.enterContext(mock.patch.object(observe, "on_readings", side_effect=seen))

        self.runner = None
        self.addCleanup(self._stop_runner)
        self._start_runner()
        self.transport = InHubEsphome(lambda pk: self.runner if pk == self.heater.pk else None)

    def _start_runner(self):
        """A source worker for the heater, connected and past the board's first dump."""
        n = len(self.readings)
        mapping = next(iter(worker.Manager().wanted().values()))
        self.runner = worker.Runner(mapping, decode_apply=self._decode, write_status=lambda status, evaluate: None)
        self.runner.start()
        until("the board's first dump", lambda: self.runner.loop is not None and self.runner.call(
            lambda: self.runner.command_info("water_heater")[0] is not None) and len(self.readings) > n)

    def _stop_runner(self):
        if self.runner is None:
            return
        self.runner.stop()
        if self.runner.thread is not None:
            self.runner.thread.join(10)
        close_old_connections()

    def _decode(self, snapshot, source):
        return decode(snapshot, source)

    def _translate(self, appliance, install, control, value, snapshot, spec, image):
        row = AppInstall.objects.get(pk=install.pk)
        connector._record((row.admitted_image, tokens.fingerprint(tokens.token_for(row))))
        return [heater_cmd(control, value)]

    def command(self, control, value):
        cmd = pipeline.accept(self.heater, control, value, user=self.admin)
        self.assertEqual(cmd.state, "accepted", cmd.reason)
        return pipeline.dispatch(cmd.pk, self.transport), cmd

    def writes(self):
        return self.server.commands()

    def state(self, cmd):
        return Command.objects.get(pk=cmd.pk)

    def release(self):
        """The board applies what it received (its MCU relay finishing): a barrier, not a wait."""
        n = len(self.readings)
        released = self.server.call(self.device.release_pending)
        self.assertEqual(released, 1)
        until("the board's push", lambda: len(self.readings) > n)


@tag("fake_device")
class FakeBoardControlTests(FakeBoardRig):
    # -- the happy path -------------------------------------------------------------------------------

    def test_a_mode_change_is_written_once_and_read_back(self):
        attempt, cmd = self.command("mode", "eco")
        self.assertEqual(attempt.outcome, SENT)
        self.assertEqual(self.state(cmd).state, DISPATCHED)
        log = until("the board to log it", self.writes)
        self.assertEqual(len(log), 1)
        self.assertEqual((log[0]["object_id"], log[0]["fields"].get("custom_preset"), log[0]["outcome"]),
                         ("water_heater", "Eco Mode", "pending"))
        self.release()
        cmd = until("observed", lambda: (c := self.state(cmd)).state == OBSERVED and c)
        self.assertEqual(cmd.value_observed, "eco")
        self.assertEqual([c["outcome"] for c in self.writes()], ["applied"])

    def test_a_setpoint_lands_on_the_board_grid_and_still_reads_back(self):
        """49 °C -> 120 °F stored -> 48.89 °C reported: within the contract's 0.5 °C tolerance."""
        _, cmd = self.command("setpoint", 49)
        self.release()
        cmd = until("observed", lambda: (c := self.state(cmd)).state == OBSERVED and c)
        self.assertAlmostEqual(cmd.value_observed, 48.89, places=1)
        self.assertEqual(len(self.writes()), 1)

    def test_vacation_is_a_select(self):
        _, cmd = self.command("vacation", True)
        self.assertEqual(self.writes()[0]["fields"].get("state"), "Permanent")
        self.release()
        self.assertEqual(until("observed", lambda: (c := self.state(cmd)).state == OBSERVED and c).value_observed,
                         True)

    # -- negative controls ----------------------------------------------------------------------------

    def test_the_gate_checks_the_live_peer_and_writes_nothing_else(self):
        """The gate is open, but for another port: the handoff refuses at the socket's real peer."""
        with override_settings(BDH_DEVICE_WRITE_HOSTS=f"127.0.0.1:{self.server.port + 1}"):
            attempt, cmd = self.command("mode", "eco")
        self.assertEqual(attempt.reason, "writes_disabled")
        self.assertEqual((self.state(cmd).state, self.state(cmd).reason), (REFUSED, "writes_disabled"))
        self.assertEqual(self.writes(), [])

    def test_a_closed_gate_writes_nothing(self):
        with override_settings(BDH_DEVICE_WRITE_HOSTS=""):
            cmd = pipeline.accept(self.heater, "mode", "eco", user=self.admin)
            if cmd.state == "accepted":
                pipeline.dispatch(cmd.pk, self.transport)
        self.assertEqual((self.state(cmd).state, self.state(cmd).reason), (REFUSED, "writes_disabled"))
        self.assertEqual(self.writes(), [])
        self.assertFalse(CommandAttempt.objects.filter(outcome=SENT).exists())

    def test_a_link_lost_after_the_send_is_dispatched_then_timed_out_and_never_resent(self):
        self.server.call(setattr, self.device, "disconnect_after_receive", {"apply": False})
        attempt, cmd = self.command("mode", "eco")
        self.assertEqual(attempt.outcome, SENT)
        until("the link to drop", lambda: self.runner.call(lambda: self.runner.client is None))
        self.assertEqual(self.state(cmd).state, DISPATCHED)
        observe.expire(self.state(cmd).observe_by + timezone.timedelta(minutes=5))
        self.assertEqual(self.state(cmd).state, TIMED_OUT)
        pipeline.sweep()
        self.assertEqual([c["outcome"] for c in self.writes()], ["dropped"])
        self.assertEqual(CommandAttempt.objects.filter(command_id=cmd.pk).count(), 1)

    def test_a_stalled_board_logs_the_command_and_a_late_apply_is_not_an_override(self):
        self.server.call(self.device.stall, 600)
        attempt, cmd = self.command("mode", "eco")
        self.assertEqual(attempt.outcome, SENT)  # the bytes left; the board just isn't answering
        log = until("the board to log it on receipt", self.writes)
        self.assertEqual([c["outcome"] for c in log], ["pending"])
        observe.expire(self.state(cmd).observe_by + timezone.timedelta(minutes=5))
        self.assertEqual(self.state(cmd).state, TIMED_OUT)
        self.assertTrue(Intent.objects.filter(command_id=cmd.pk, ended_at__isnull=False).exists())
        self.server.call(self.device.unstall)
        self.release()
        until("the late reading", lambda: any(r.get("mode_setting") == "eco" for r in self.readings))
        self.assertEqual(self.state(cmd).state, TIMED_OUT)
        self.assertFalse(ControlOverride.objects.exists())

    # -- a restarted link (findings 2 and 3) ----------------------------------------------------------

    def test_a_command_checked_on_one_link_is_never_written_on_its_replacement(self):
        """The Runner is replaced under the same ticket between the translate stage and the send. The
        replacement may even share the session number; the write must go over the checked link or none."""
        real = self.transport.prepare

        def prepare(*args, **kwargs):
            translated = real(*args, **kwargs)
            self._stop_runner()
            self._start_runner()  # same mapping, same ticket
            return translated

        with mock.patch.object(self.transport, "prepare", side_effect=prepare):
            attempt, cmd = self.command("mode", "eco")
        self.assertEqual((attempt.outcome, attempt.reason), ("not_sent", "source_unavailable"))
        self.assertEqual((self.state(cmd).state, self.state(cmd).reason), (REFUSED, "source_unavailable"))
        self.assertEqual(self.writes(), [])

    def test_a_dispatched_command_is_read_back_by_the_replacement_link(self):
        """Sent on one link, applied while the hub was reconnecting: the new link's first dump shows it."""
        attempt, cmd = self.command("mode", "eco")
        self.assertEqual(attempt.outcome, SENT)
        until("the board to log it", self.writes)
        self._stop_runner()
        self.assertEqual(self.server.call(self.device.release_pending), 1)  # applied with no hub connected
        self._start_runner()
        cmd = until("observed", lambda: (c := self.state(cmd)).state == OBSERVED and c)
        self.assertEqual(cmd.value_observed, "eco")
        self.assertEqual([c["outcome"] for c in self.writes()], ["applied"])
        self.assertFalse(ControlOverride.objects.exists())

    def test_a_dispatched_command_is_read_back_after_the_wall_clock_stepped_back(self):
        """Sent before a restart, and the wall clock is earlier after it (NTP stepped it back): the
        new process's session must still be later than the one the command was sent on."""
        attempt, cmd = self.command("mode", "eco")
        self.assertEqual(attempt.outcome, SENT)
        until("the board to log it", self.writes)
        self._stop_runner()
        self.assertEqual(self.server.call(self.device.release_pending), 1)
        # The send happened "an hour later" than this process's clock now reads.
        ahead = time.time_ns() + 3600 * 10**9
        CommandAttempt.objects.filter(pk=attempt.pk).update(link_session=ahead)
        with mock.patch.object(worker, "_last_session", 0):  # a new process
            self._start_runner()
            self.assertGreater(self.runner.session_no, ahead)
            cmd = until("observed", lambda: (c := self.state(cmd)).state == OBSERVED and c)
        self.assertEqual(cmd.value_observed, "eco")

    # -- external changes -----------------------------------------------------------------------------
    def test_a_change_at_the_panel_against_the_intent_raises_the_override(self):
        _, cmd = self.command("mode", "eco")
        self.release()
        until("observed", lambda: self.state(cmd).state == OBSERVED)
        n = len(self.readings)
        self.server.call(self.device.panel_set, "water_heater", preset="Heat Pump")
        until("the panel change", lambda: len(self.readings) > n)
        override = until("the override", lambda: ControlOverride.objects.filter(cleared_at__isnull=True).first())
        self.assertEqual((override.control, override.value_reported, override.value_intended),
                         ("mode", "heat_pump", "eco"))
        self.assertEqual(len(self.writes()), 1)  # the hub never fights the panel


class FakeBoardIsLoopbackOnlyTests(TransactionTestCase):
    """Negative control for the test runner's guard: an ESPHome client for any other host can't be made."""

    def test_the_default_client_refuses_a_lan_host(self):
        with self.assertRaises(Exception) as got:
            worker._default_client_factory("192.0.2.28", 6053, None)
        self.assertIn("loopback", str(got.exception))
