"""M3 control under real concurrency (plan §8.1): barriers in the translate stage, between the claim and
the final check, and inside the final check (txn B), with a stub transport that records every write.

- A revocation either commits before txn B (``refused(authority_changed)``, nothing written) or waits for
  txn B's epoch share lock and lands after the write; never both.
- 25 concurrent forced submits on one appliance: exactly 20 writes (the appliance cap, by send time).
- A reading that arrives while txn B is open waits for it and then counts; one from before the send
  never does.
- A write whose recording failed is uncertain, keeps its permit and is never sent again.
"""
import threading
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import DatabaseError, close_old_connections, connection
from django.test import TransactionTestCase, override_settings

from bdh_sdk import appliances as ap

from appliances import bindings, connector
from appliances.control import epoch, observe, pipeline, policy
from appliances.control.common import ACCEPTED, DISPATCHED, NOT_SENT, OBSERVED, REFUSED, SENT, UNCERTAIN
from appliances.models import AuthEpoch, Command, CommandAttempt, ControlApproval
from broker import tokens
from broker.models import AppInstall

from .base import appliance, approved_mapping, supervisor_runs_admitted
from .test_control import CTRL_ROLES, CTRL_SPEC, FAKE, StubTransport, approve, control_connector, heater_cmd

WAIT = 10  # seconds: an upper bound for a thread to reach a barrier, never a pacing delay


def in_thread(fn, *args, **kwargs):
    out = {}

    def run():
        try:
            out["result"] = fn(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - handed back to the test
            out["error"] = exc
        finally:
            connection.close()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, out


def joined(t, out):
    t.join(WAIT)
    assert not t.is_alive(), "the thread didn't finish"
    if "error" in out:
        raise out["error"]
    return out.get("result")


@override_settings(BDH_DEVICE_WRITE_HOSTS=FAKE)
class RaceBase(TransactionTestCase):
    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("needs real concurrent transactions")
        supervisor_runs_admitted(self, spec=CTRL_SPEC)
        self.install = control_connector()
        self.heater = appliance(self.install)
        AuthEpoch.objects.get_or_create(appliance=self.heater)
        approved_mapping(self.heater, host="127.0.0.1", spec=CTRL_SPEC, roles=CTRL_ROLES)
        self.admin = get_user_model().objects.create_user("stefan", is_staff=True, first_name="Stefan")
        approve(self.heater, self.admin)
        self.transport = StubTransport()
        self.in_translate = None  # set to (reached, go) to hold the translate stage
        patcher = mock.patch.object(connector, "translate", side_effect=self._translate)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(close_old_connections)

    def _translate(self, appliance, install, control, value, snapshot, spec, image):
        if self.in_translate is not None:
            reached, go = self.in_translate
            reached.set()
            assert go.wait(WAIT)
        row = AppInstall.objects.get(pk=install.pk)
        connector._record((row.admitted_image, tokens.fingerprint(tokens.token_for(row))))
        return [heater_cmd(control, value)]

    def submit(self, control="mode", value="eco", **kw):
        kw.setdefault("user", self.admin)
        cmd = pipeline.accept(self.heater, control, value, **kw)
        self.assertEqual(cmd.state, ACCEPTED, cmd.reason)
        return cmd

    def fresh(self, cmd):
        return Command.objects.get(pk=cmd.pk)


class RevocationRaceTests(RaceBase):
    def test_a_revocation_during_the_translate_stage_wins_and_nothing_is_written(self):
        cmd = self.submit()
        reached, go = threading.Event(), threading.Event()
        self.in_translate = (reached, go)
        t = in_thread(pipeline.dispatch, cmd.pk, self.transport)
        self.assertTrue(reached.wait(WAIT))
        self.assertTrue(policy.revoke(self.heater.pk, self.admin))
        go.set()
        joined(*t)
        self.assertEqual((self.fresh(cmd).state, self.fresh(cmd).reason), (REFUSED, "authority_changed"))
        self.assertEqual(self.transport.writes, [])
        self.assertFalse(CommandAttempt.objects.filter(command_id=cmd.pk).exists())

    def test_a_revocation_between_the_claim_and_txn_b_wins_and_nothing_is_written(self):
        cmd = self.submit()
        reached, go = threading.Event(), threading.Event()
        real = pipeline.final_check

        def held(*args, **kwargs):
            reached.set()
            assert go.wait(WAIT)
            return real(*args, **kwargs)

        with mock.patch.object(pipeline, "final_check", side_effect=held):
            t = in_thread(pipeline.dispatch, cmd.pk, self.transport)
            self.assertTrue(reached.wait(WAIT))
            self.assertTrue(policy.revoke(self.heater.pk, self.admin))
            go.set()
            attempt = joined(*t)
        self.assertEqual((attempt.outcome, attempt.reason), (NOT_SENT, "authority_changed"))
        self.assertEqual((self.fresh(cmd).state, self.fresh(cmd).reason), (REFUSED, "authority_changed"))
        self.assertEqual(self.transport.writes, [])

    def test_a_revocation_during_txn_b_waits_and_lands_after_the_write(self):
        cmd = self.submit()
        before = epoch.current(self.heater.pk)
        reached, go = threading.Event(), threading.Event()

        def hold():
            reached.set()
            assert go.wait(WAIT)

        self.transport.before_send = hold
        t = in_thread(pipeline.dispatch, cmd.pk, self.transport)
        self.assertTrue(reached.wait(WAIT))
        r = in_thread(policy.revoke, self.heater.pk, self.admin)
        r[0].join(0.5)
        self.assertTrue(r[0].is_alive(), "the revocation waits for txn B's share lock on the epoch row")
        self.assertEqual(epoch.current(self.heater.pk), before)
        go.set()
        attempt = joined(*t)
        self.assertTrue(joined(*r))
        self.assertEqual(attempt.outcome, SENT)
        self.assertEqual(self.fresh(cmd).state, DISPATCHED)
        self.assertEqual(len(self.transport.writes), 1)
        self.assertEqual(epoch.current(self.heater.pk), (before[0], before[1] + 1))
        self.assertFalse(ControlApproval.objects.filter(revoked_at__isnull=True).exists())
        # The next command is refused at accept: nothing more is written.
        self.assertEqual(pipeline.accept(self.heater, "mode", "off", user=self.admin).reason, "control_not_approved")
        self.assertEqual(len(self.transport.writes), 1)

    def test_a_bump_rolled_back_leaves_the_epoch_unchanged(self):
        from django.db import transaction

        before = epoch.current(self.heater.pk)
        with self.assertRaises(RuntimeError), transaction.atomic():
            policy.revoke(self.heater.pk, self.admin)
            raise RuntimeError("rolled back")
        self.assertEqual(epoch.current(self.heater.pk), before)
        self.assertTrue(ControlApproval.objects.filter(revoked_at__isnull=True).exists())

    def test_re_approving_bumps_and_replaces(self):
        before = epoch.current(self.heater.pk)
        cmd = self.submit()
        policy.approve(self.heater.pk, self.admin)
        self.assertEqual(epoch.current(self.heater.pk)[1], before[1] + 1)
        self.assertEqual(ControlApproval.objects.filter(revoked_at__isnull=True).count(), 1)
        self.assertIsNone(pipeline.dispatch(cmd.pk, self.transport))
        self.assertEqual((self.fresh(cmd).state, self.fresh(cmd).reason), (REFUSED, "authority_changed"))
        self.assertEqual(self.transport.writes, [])


class CapRaceTests(RaceBase):
    def test_25_concurrent_forced_submits_write_exactly_20(self):
        """Forced admin commands skip the per-control quotas, so only the appliance cap (20/h) applies.
        Newest-wins is off here: it would end some early commands before their final check, and this
        test is about the cap alone."""
        values = [("mode", "eco"), ("setpoint", 50), ("vacation", True), ("mode", "heat_pump"), ("setpoint", 55)]
        start = threading.Barrier(25)

        def one(control, value):
            close_old_connections()
            start.wait(WAIT)
            cmd = pipeline.accept(self.heater, control, value, user=self.admin, force=True)
            if cmd.state == ACCEPTED:
                pipeline.dispatch(cmd.pk, self.transport)
            return cmd.pk

        with mock.patch.object(pipeline, "supersede"):
            threads = [in_thread(one, *values[i % len(values)]) for i in range(25)]
            pks = [joined(*t) for t in threads]
        self.assertEqual(len(set(pks)), 25)
        self.assertEqual(CommandAttempt.objects.filter(outcome=SENT).count(), 20)
        self.assertEqual(len(self.transport.writes), 20)
        refused = Command.objects.filter(state=REFUSED).values_list("reason", flat=True)
        self.assertEqual(sorted(refused), ["cap_reached"] * 5)


class ReadbackRaceTests(RaceBase):
    def test_a_frame_arriving_while_txn_b_is_open_waits_and_then_counts(self):
        cmd = self.submit()
        self.transport.session, self.transport.seq = 1, 10
        reading = {}

        def frame_now():
            # The board pushes its new state at once; the worker matches it on its own connection.
            t = bindings.ticket(self.heater)
            reading["thread"] = in_thread(observe.on_readings, t, ap.Decoded(values={"mode_setting": "eco"}),
                                          {"water_heater": (1, 11)})
            reading["thread"][0].join(0.3)
            reading["blocked"] = reading["thread"][0].is_alive()

        self.transport.before_send = frame_now
        attempt = pipeline.dispatch(cmd.pk, self.transport)
        joined(*reading["thread"])
        self.assertTrue(reading["blocked"], "the reading waits for txn B (the appliance lock)")
        self.assertEqual(attempt.outcome, SENT)
        cmd = self.fresh(cmd)
        self.assertEqual((cmd.state, cmd.value_observed), (OBSERVED, "eco"))

    def test_a_frame_from_before_the_send_never_counts(self):
        cmd = self.submit()
        pipeline.dispatch(cmd.pk, self.transport)
        t = bindings.ticket(self.heater)
        observe.on_readings(t, ap.Decoded(values={"mode_setting": "eco"}), {"water_heater": (1, 10)})
        self.assertEqual(self.fresh(cmd).state, DISPATCHED)


class LostRecordTests(RaceBase):
    def test_a_write_whose_record_failed_is_uncertain_and_never_sent_again(self):
        cmd = self.submit()
        real = pipeline._attempt

        def failing(attempt, outcome, reason="", **fields):
            if outcome == SENT:
                raise DatabaseError("connection lost")
            return real(attempt, outcome, reason, **fields)

        with mock.patch.object(pipeline, "_attempt", side_effect=failing):
            attempt = pipeline.dispatch(cmd.pk, self.transport)
        self.assertEqual(attempt.outcome, UNCERTAIN)
        cmd = self.fresh(cmd)
        self.assertEqual(cmd.permit_attempt, attempt.pk)
        self.assertNotEqual(cmd.state, REFUSED)
        self.assertEqual(len(self.transport.writes), 1)
        self.assertIsNone(pipeline.dispatch(cmd.pk, self.transport))
        pipeline.startup_sweep()
        pipeline.sweep()
        self.assertEqual(len(self.transport.writes), 1)
        # A later frame on the role shows the value: observed.
        t = bindings.ticket(self.heater)
        observe.on_readings(t, ap.Decoded(values={"mode_setting": "eco"}), {"water_heater": (2, 1)})
        self.assertEqual(self.fresh(cmd).state, OBSERVED)
