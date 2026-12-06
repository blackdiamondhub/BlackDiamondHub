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
import uuid
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import DatabaseError, close_old_connections, connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from bdh_sdk import appliances as ap

from appliances import bindings, connector
from appliances.control import epoch, observe, pipeline, policy
from appliances.control.transport import NotSent
from appliances.control.common import ACCEPTED, DISPATCHED, NOT_SENT, OBSERVED, REFUSED, SENT, UNCERTAIN
from appliances.models import AuthEpoch, Command, CommandAttempt, CommandRequest, ControlApproval, Intent
from broker import tokens
from broker.models import AppInstall

from .base import appliance, approved_mapping, supervisor_runs_admitted
from .lockorder import recording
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

class ClaimRaceTests(RaceBase):
    """One in-hub claim per command, ever, and ``refused`` only while nothing may have left (finding 1).
    A second dispatcher that passed the unlocked pre-check before the first one claimed must not claim,
    write, or refuse the command, whatever happened to the first one's txn B."""

    def _second_held(self, fail_with=None):
        """A translate patch: the first call (the second dispatcher, started first) waits at ``go``,
        then fails with ``fail_with`` if given; later calls pass straight through."""
        reached, go, calls = threading.Event(), threading.Event(), []
        real = self._translate

        def translate(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                reached.set()
                assert go.wait(WAIT)
                if fail_with is not None:
                    raise fail_with
            return real(*args, **kwargs)

        return mock.patch.object(connector, "translate", side_effect=translate), reached, go

    def _lost_sent_record(self, on_repair):
        """Txn B writes, then recording ``sent`` fails (it rolls back): ``on_repair`` runs in the window
        before the repair transaction, with no lock held."""
        real_attempt, real_log = pipeline._attempt, pipeline.log.exception
        fired = []

        def failing(attempt, outcome, reason="", **fields):
            if outcome == SENT and not fired:
                raise DatabaseError("connection lost")
            return real_attempt(attempt, outcome, reason, **fields)

        def logged(msg, *args, **kwargs):
            real_log(msg, *args, **kwargs)
            if "recording it failed" in msg and not fired:
                fired.append(1)
                on_repair()

        return (mock.patch.object(pipeline, "_attempt", side_effect=failing),
                mock.patch.object(pipeline.log, "exception", side_effect=logged))

    def test_two_dispatchers_past_the_pre_check_make_one_claim_and_one_write(self):
        cmd = self.submit()
        both = threading.Barrier(2)
        real = self._translate
        claims, go = [], threading.Event()
        real_final = pipeline.final_check

        def translate(*args, **kwargs):
            both.wait(WAIT)  # both are past the pre-check (no attempt yet)
            return real(*args, **kwargs)

        def final(*args, **kwargs):
            claims.append(1)
            assert go.wait(WAIT)
            return real_final(*args, **kwargs)

        with mock.patch.object(connector, "translate", side_effect=translate), \
                mock.patch.object(pipeline, "final_check", side_effect=final):
            threads = [in_thread(pipeline.dispatch, cmd.pk, self.transport) for _ in range(2)]
            for _ in range(int(WAIT / 0.05)):  # until both claimed, or one returned without a claim
                if len(claims) == 2 or any(not th.is_alive() for th, _out in threads):
                    break
                threading.Event().wait(0.05)
            go.set()
            results = [joined(*th) for th in threads]
        self.assertEqual(len(claims), 1, "a second dispatcher claimed the same command")
        self.assertEqual(CommandAttempt.objects.filter(command_id=cmd.pk).count(), 1)
        self.assertEqual(len(self.transport.writes), 1)
        self.assertEqual(sorted(r is None for r in results), [False, True])
        self.assertEqual(self.fresh(cmd).state, DISPATCHED)

    def test_a_rolled_back_txn_b_after_the_write_lets_no_second_dispatcher_write(self):
        cmd = self.submit()
        patch, reached, go = self._second_held()
        second = {}

        def window():
            go.set()  # the second dispatcher now claims, if it can, while the permit is NULL
            second["result"] = joined(*second["thread"])

        fail_sent, hook = self._lost_sent_record(window)
        with patch, fail_sent, hook:
            second["thread"] = in_thread(pipeline.dispatch, cmd.pk, self.transport)
            self.assertTrue(reached.wait(WAIT))
            attempt = pipeline.dispatch(cmd.pk, self.transport)
        self.assertEqual(len(self.transport.writes), 1)
        self.assertIsNone(second["result"])
        self.assertEqual(attempt.outcome, UNCERTAIN)
        cmd = self.fresh(cmd)
        self.assertEqual((cmd.permit_attempt, cmd.state), (attempt.pk, ACCEPTED))
        self.assertEqual(CommandAttempt.objects.filter(command_id=cmd.pk).count(), 1)

    def test_a_translation_failure_while_a_sent_claim_is_unrecorded_refuses_nothing(self):
        cmd = self.submit()
        patch, reached, go = self._second_held(fail_with=NotSent("invalid_translation"))
        second = {}

        def window():
            go.set()
            second["result"] = joined(*second["thread"])

        fail_sent, hook = self._lost_sent_record(window)
        with patch, fail_sent, hook:
            second["thread"] = in_thread(pipeline.dispatch, cmd.pk, self.transport)
            self.assertTrue(reached.wait(WAIT))
            attempt = pipeline.dispatch(cmd.pk, self.transport)
        self.assertIsNone(second["result"])
        self.assertEqual(len(self.transport.writes), 1)
        cmd = self.fresh(cmd)
        self.assertNotEqual(cmd.state, REFUSED, "refused after a write")
        self.assertEqual((attempt.outcome, cmd.permit_attempt), (UNCERTAIN, attempt.pk))

    def test_a_send_error_whose_uncertain_record_fails_is_still_repaired(self):
        cmd = self.submit()
        self.transport.raise_on_send = RuntimeError("socket reset mid-write")
        real = pipeline._attempt

        def failing(attempt, outcome, reason="", **fields):
            if outcome == UNCERTAIN:
                raise DatabaseError("connection lost")
            return real(attempt, outcome, reason, **fields)

        with mock.patch.object(pipeline, "_attempt", side_effect=failing):
            attempt = pipeline.dispatch(cmd.pk, self.transport)
        self.assertEqual(attempt.outcome, UNCERTAIN)
        cmd = self.fresh(cmd)
        self.assertEqual((cmd.permit_attempt, cmd.state), (attempt.pk, ACCEPTED))
        self.transport.raise_on_send = None
        self.assertIsNone(pipeline.dispatch(cmd.pk, self.transport))
        self.assertEqual(self.transport.writes, [])


class IdempotentAcceptRaceTests(RaceBase):
    """Two submits with one (scope, request_id) at once: one command and one request row; a second
    payload under the same id is ``request_id_reused`` and stores nothing (finding 9)."""

    def _race(self, second_value):
        reached, go = threading.Event(), threading.Event()
        real = pipeline.rate.caps
        calls = []

        def held(*args, **kwargs):  # the first accept, holding the appliance lock
            calls.append(1)
            if len(calls) == 1:
                reached.set()
                assert go.wait(WAIT)
            return real(*args, **kwargs)

        with mock.patch.object(pipeline.rate, "caps", side_effect=held):
            a = in_thread(pipeline.accept, self.heater, "mode", "eco", user=self.admin, request_id="r-1")
            self.assertTrue(reached.wait(WAIT))
            b = in_thread(pipeline.accept, self.heater, "mode", second_value, user=self.admin, request_id="r-1")
            b[0].join(0.3)
            self.assertTrue(b[0].is_alive(), "the second submit waits for the appliance lock")
            go.set()
            return joined(*a), joined(*b)

    def test_the_same_payload_gives_one_command(self):
        first, second = self._race("eco")
        self.assertEqual(first.state, ACCEPTED)
        self.assertEqual(second.pk, first.pk)
        self.assertEqual(Command.objects.count(), 1)
        self.assertEqual(CommandRequest.objects.count(), 1)

    def test_another_payload_is_request_id_reused(self):
        first, second = self._race("heat_pump")
        self.assertEqual(first.state, ACCEPTED)
        self.assertEqual((second.state, second.reason, second.command_id), (REFUSED, "request_id_reused", None))
        self.assertEqual(Command.objects.count(), 1)
        self.assertEqual(CommandRequest.objects.count(), 1)

    def test_without_the_lock_the_unique_request_row_still_gives_one_command(self):
        """Both pass the lookup before either inserts (the lock bypassed): the unique (scope, request_id)
        row makes the loser roll back and return the winner's command."""
        both = threading.Barrier(2)
        real = pipeline.CommandRequest.objects.filter

        def lookup(*args, **kwargs):
            got = real(*args, **kwargs)
            if kwargs.get("request_id") == "r-2":
                list(got)
                try:
                    both.wait(1)
                except threading.BrokenBarrierError:
                    pass  # the retry round: alone
            return got

        with mock.patch.object(pipeline, "_lock_appliance", side_effect=lambda pk: pipeline.Appliance.objects.get(pk=pk)), \
                mock.patch.object(pipeline.CommandRequest.objects, "filter", side_effect=lookup):
            threads = [in_thread(pipeline.accept, self.heater, "mode", "eco", user=self.admin, request_id="r-2")
                       for _ in range(2)]
            got = [joined(*th) for th in threads]
        self.assertEqual(got[0].pk, got[1].pk)
        self.assertEqual(Command.objects.count(), 1)
        self.assertEqual(CommandRequest.objects.count(), 1)

class PruneRaceTests(RaceBase):
    """The pruning sweep takes each appliance's lock first, like accept (which ends and creates intents
    under it): with an accept holding the lock, it skips that appliance at once instead of waiting or
    locking its rows out of order, and gets it on the next tick."""

    def _old_rows(self, heater):
        now = timezone.now()
        Command.objects.create(
            command_id=uuid.uuid4(), correlation_id=uuid.uuid4(), appliance_id=heater.pk, contract="water_heater/1",
            control="setpoint", value=50, kind="state", principal_class="admin", via="hub", origin="ui",
            binding_gen=1, auth_epoch=0, state=OBSERVED, issued_at=now - pipeline.KEEP_COMMANDS - timedelta(days=1),
            send_by=now, settled_at=now - pipeline.KEEP_COMMANDS)
        Intent.objects.create(appliance_id=heater.pk, control="setpoint", value=50, source="admin",
                              start=now - timedelta(days=2), until=now - timedelta(days=1))

    def _left(self, heater):
        """(old settled commands, expired intents not yet ended) left on ``heater``."""
        return (Command.objects.filter(appliance_id=heater.pk, state=OBSERVED).count(),
                Intent.objects.filter(appliance_id=heater.pk, control="setpoint", ended_at__isnull=True,
                                      until__lt=timezone.now()).count())

    def test_pruning_skips_the_appliance_an_accept_holds_and_gets_it_next_tick(self):
        other = appliance(self.install, key="other", name="Other heater")
        self._old_rows(self.heater)
        self._old_rows(other)
        reached, go = threading.Event(), threading.Event()
        real = pipeline.rate.caps

        def held(*args, **kwargs):  # inside accept, after it took the appliance lock
            reached.set()
            assert go.wait(WAIT)
            return real(*args, **kwargs)

        with mock.patch.object(pipeline.rate, "caps", side_effect=held):
            t = in_thread(pipeline.accept, self.heater, "mode", "eco", user=self.admin)
            self.assertTrue(reached.wait(WAIT))
            with recording(self) as rec:
                rec.op = "prune"
                done = in_thread(pipeline.prune)
                skipped = joined(*done)  # returns without waiting for the accept
            self.assertEqual(rec.violations(), [])
            self.assertEqual(skipped, [self.heater.pk])
            self.assertEqual(self._left(self.heater), (1, 1))
            self.assertEqual(self._left(other), (0, 0))
            go.set()
            cmd = joined(*t)
        self.assertEqual(cmd.state, ACCEPTED)
        self.assertEqual(pipeline.prune(), [])
        self.assertEqual(self._left(self.heater), (0, 0))
        self.assertTrue(Command.objects.filter(pk=cmd.pk, state=ACCEPTED).exists())

    def test_an_accept_started_while_pruning_holds_the_lock_waits_and_then_succeeds(self):
        self._old_rows(self.heater)
        reached, go = threading.Event(), threading.Event()
        real = pipeline._try_lock_appliance

        def held(pk):
            row = real(pk)
            reached.set()
            assert go.wait(WAIT)
            return row

        with mock.patch.object(pipeline, "_try_lock_appliance", side_effect=held):
            p = in_thread(pipeline.prune)
            self.assertTrue(reached.wait(WAIT))
            t = in_thread(pipeline.accept, self.heater, "setpoint", 55, user=self.admin)
            t[0].join(0.3)
            self.assertTrue(t[0].is_alive(), "the accept waits for the appliance lock")
            go.set()
            self.assertEqual(joined(*p), [])
            cmd = joined(*t)
        self.assertEqual(cmd.state, ACCEPTED, cmd.reason)
        self.assertEqual(self._left(self.heater), (0, 0))
        self.assertTrue(Intent.objects.filter(command_id=cmd.pk, ended_at__isnull=True).exists())
