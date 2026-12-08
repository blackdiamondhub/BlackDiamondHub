"""M5 H2 §9.1 (transport), §9.2 (``policy.failures``), §9.3 (approval state) and §9.6 (one claim).

Real triggers (an epoch bump, a revoke, a paused hub, a disabled connector), never a patched reason list.
The seam (``test_seam_e2e``) carries these through a real broker; here each rule is pinned on its own.
"""
import threading
import uuid
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from appliances import bindings
from appliances.control import common, epoch, execute_path, gate, pipeline, policy, quiesce
from appliances.models import Appliance, Command, CommandAttempt, ControlApproval, ControlOverride, Mapping
from broker.models import AppInstall

from . import h2_rig, h2_seam
from .test_m5_registry import DIGEST_B, EXT_ID
from .test_seam_e2e import GUEST_LIGHT, SeamBase


def _command(feeder, *, control="feed", value=1, principal_class=common.ADMIN, via="screen", confirmed=True,
             user_id=None, send_in=timedelta(seconds=30), transport=common.EXECUTE, authority=None, **kw):
    """An unsaved command as accept would record it now (``policy.failures`` takes unsaved ones)."""
    now = timezone.now()
    gen, ep = epoch.current(feeder.pk)
    kw.setdefault("binding_id", gen)
    return Command(
        command_id=uuid.uuid4(), correlation_id=uuid.uuid4(), appliance_id=feeder.pk,
        contract=EXT_ID, control=control, value=value, kind="action", principal_class=principal_class, via=via,
        origin="ui", binding_gen=gen, auth_epoch=ep, transport=transport, state=common.ACCEPTED,
        authority=h2_rig.authority(feeder) if authority is None else authority,
        confirmation_id=uuid.uuid4() if confirmed else None, user_id=user_id, issued_at=now,
        send_by=now + send_in, observe_by=now + send_in + timedelta(seconds=180), **kw)


def _ctl(feeder, control):
    return execute_path.effective_contract(feeder).controls.get(control)


# -- §9.1 transport ----------------------------------------------------------------------------------------

class TransportTests(SeamBase):
    def test_the_four_cases(self):
        registered = self.feeder
        self.assertEqual(common.transport_for(registered), common.EXECUTE)
        self.assertEqual(common.transport_for(registered.pk), common.EXECUTE)  # by pk, from the row
        plain = Appliance.objects.create(key="hp9", type="heat_pump/1", name="HP 9")
        self.assertIsNone(common.transport_for(plain))  # neither registered nor mapped
        mapped = Appliance.objects.create(key="heater9", type="water_heater/1",
                                          name="Heater 9")
        Mapping.objects.create(appliance_id=mapped.pk, version=1, esphome_host="192.0.2.28",
                               approved_at=timezone.now())
        self.assertEqual(common.transport_for(mapped), common.INHUB)
        Mapping.objects.create(appliance_id=registered.pk, version=1, esphome_host="192.0.2.29",
                               approved_at=timezone.now())
        self.assertIsNone(common.transport_for(registered))  # both at once fails closed
        self.assertIsNone(common.transport_for(10 ** 9))  # gone

    def _map_the_feeder(self):
        Mapping.objects.create(appliance_id=self.feeder.pk, version=1, esphome_host="192.0.2.29",
                               approved_at=timezone.now())

    def test_stored_and_derived_disagree_at_the_claim(self):
        cmd = self.feed()
        self._map_the_feeder()
        self.assertIsNone(self.seam.send(cmd))
        self.assertEqual(h2_seam.states(cmd), (common.REFUSED, "authority_changed", None))
        self.assert_no_write(cmd)

    def test_stored_and_derived_disagree_at_the_handoff(self):
        cmd = self.feed()
        real = execute_path.handoff

        def map_then_handoff(*a, **kw):
            self._map_the_feeder()
            return real(*a, **kw)

        with mock.patch.object(execute_path, "handoff", side_effect=map_then_handoff):
            self.seam.send(cmd)
        self.assertEqual(h2_seam.states(cmd), (common.REFUSED, "authority_changed", common.NOT_SENT))
        self.assert_no_write(cmd)

    def test_stored_and_derived_disagree_at_preflight(self):
        cmd = self.feed()
        state, reason, outcome = self.parked(cmd, self._map_the_feeder)
        self.assertEqual((state, reason, outcome), (common.REFUSED, "authority_changed", common.NOT_SENT))
        self.assert_no_write(cmd)
        self.assertEqual(self.seam.connector.preflight_answers, ["authority_changed"])

    def test_a_stored_inhub_command_on_an_execute_appliance(self):
        """The row says in-hub, the rule says execute: no transport sends it."""
        cmd = self.feed()
        Command.objects.filter(pk=cmd.pk).update(transport=common.INHUB)
        self.assertIsNone(self.seam.send(cmd))  # the execute transport doesn't take an in-hub row
        self.assertIn("authority_changed", policy.failures(Command.objects.get(pk=cmd.pk), _ctl(self.feeder, "feed"),
                                                           transport=common.EXECUTE))
        self.assert_no_write(cmd)

    def test_negative_control_agreeing_transports_send_once(self):
        cmd = self.feed()
        self.seam.send(cmd)
        self.assertEqual(self.vendor.writes, [1])


# -- §9.2 policy.failures: every reason, from the real trigger ----------------------------------------------

class FailuresTests(SeamBase):
    extension = GUEST_LIGHT

    def reasons(self, cmd, ctl=None):
        """``ctl``: the control as read before the trigger (a build no longer admitted has no effective
        contract, so the control would read unknown; ``execute_check`` adds ``authority_changed`` too)."""
        with transaction.atomic():
            return policy.failures(cmd, ctl or _ctl(self.feeder, cmd.control), transport=common.EXECUTE)

    def test_a_good_command_has_none(self):
        self.assertEqual(self.reasons(_command(self.feeder)), [])

    def test_every_reason_from_its_trigger(self):
        people = get_user_model()
        gone = people.objects.create_user("gone", is_staff=True, is_active=False)
        demoted = people.objects.create_user("demoted", is_staff=False)
        cases = [
            ("authority_changed", lambda: _bump(self.feeder), {}),
            ("bad_ticket", None, {"user_id": gone.pk}),
            ("bad_ticket", None, {"user_id": demoted.pk}),
            ("unknown_control", None, {"control": "nope"}),
            ("guest_not_allowed", None, {"principal_class": common.GUEST, "via": "page"}),
            ("needs_screen", None, {"confirmed": False}),
            ("control_not_approved", lambda: policy.revoke(self.feeder.pk, self.admin), {}),
            ("control_not_approved", None, {"authority": "0" * 64}),  # another authority than the approval's
            ("writes_disabled", lambda: quiesce.pause("test"), {}),
            ("local_override", lambda: _override(self.feeder),
             {"control": "petkit_light", "value": True, "principal_class": common.GUEST, "via": "page"}),
            ("connector_changed", None, {"binding_id": 10 ** 9}),
            ("not_bound", lambda: AppInstall.objects.filter(pk=self.install.pk).update(enabled=False), {}),
            ("not_admitted", lambda: AppInstall.objects.filter(pk=self.install.pk).update(admitted_image=DIGEST_B),
             {}),
            ("deadline", None, {"send_in": timedelta(seconds=-1)}),
            ("no_connector", lambda: bindings.end(Appliance.objects.get(pk=self.feeder.pk), "test"), {}),
        ]
        ctls = {n: _ctl(self.feeder, n) for n in ("feed", "petkit_light")}
        for reason, trigger, fields in cases:
            with self.subTest(reason, fields=sorted(fields)):
                cmd = _command(self.feeder, **fields)
                undo = _snapshot(self)
                if trigger is not None:
                    with transaction.atomic():
                        trigger()
                got = self.reasons(cmd, ctls.get(cmd.control))
                self.assertIn(reason, got)
                undo()

    def test_negative_control_a_closed_gate_refuses_inhub_and_not_execute(self):
        """The ESPHome write gate (``BDH_DEVICE_WRITE_HOSTS``) is the in-hub transport's; a connector
        appliance's authority is its contract plus the admin's approval."""
        cmd = _command(self.feeder)
        with mock.patch.object(gate, "is_open", return_value=False):
            self.assertNotIn("writes_disabled", self.reasons(cmd))
            with transaction.atomic():
                inhub = policy.failures(cmd, _ctl(self.feeder, "feed"), transport=common.INHUB)
        self.assertIn("writes_disabled", inhub)
        self.assertIn("source_unavailable", inhub)  # and it has no ESPHome mapping

    def test_paused_refuses_execute_and_not_inhub_rules(self):
        quiesce.pause("test")
        self.addCleanup(quiesce.resume)
        self.assertIn("writes_disabled", self.reasons(_command(self.feeder)))
        with mock.patch.object(gate, "is_open", return_value=True), transaction.atomic():
            inhub = policy.failures(_command(self.feeder), _ctl(self.feeder, "feed"), transport=common.INHUB)
        self.assertNotIn("writes_disabled", inhub)  # §11 pauses connector control only


def _bump(feeder):
    epoch.ensure(feeder.pk)
    epoch.bump(feeder.pk)


def _override(feeder):
    ControlOverride.objects.create(appliance_id=feeder.pk, control="petkit_light", value_reported=False,
                                   value_intended=True, since=timezone.now())


def _snapshot(test):
    """Undo for one subtest's trigger: restores the install, the approval, the binding and the pause."""
    install = AppInstall.objects.get(pk=test.install.pk)
    approvals = list(ControlApproval.objects.filter(appliance_id=test.feeder.pk).values("pk", "revoked_at",
                                                                                         "revoked_by_id"))

    def undo():
        AppInstall.objects.filter(pk=install.pk).update(enabled=install.enabled, admitted_image=install.admitted_image)
        for a in approvals:
            ControlApproval.objects.filter(pk=a["pk"]).update(revoked_at=a["revoked_at"],
                                                              revoked_by_id=a["revoked_by_id"])
        ControlOverride.objects.all().delete()
        quiesce.resume()

    return undo


# -- §9.3 approval state -----------------------------------------------------------------------------------

class ApprovalStateTests(SeamBase):
    def state(self):
        return policy.approval_state(self.feeder.pk)

    def test_ok_after_allow_control(self):
        self.assertEqual(self.state(), "ok")
        a = policy.live_approval(self.feeder.pk)
        self.assertEqual((a.transport, a.controls, a.spec_digest),
                         (common.EXECUTE, ["feed"], h2_rig.authority(self.feeder)))

    def test_a_rebind_renews(self):
        bindings.end(Appliance.objects.get(pk=self.feeder.pk), "test")
        self.register()
        self.connect()
        self.assertEqual(self.state(), "renew")

    def test_an_authority_digest_change_renews(self):
        ControlApproval.objects.filter(appliance_id=self.feeder.pk).update(spec_digest="0" * 64)
        self.assertEqual(self.state(), "renew")

    def test_a_control_missing_from_the_approval_renews_for_it(self):
        ControlApproval.objects.filter(appliance_id=self.feeder.pk).update(controls=[])
        a = policy.live_approval(self.feeder.pk)
        b = bindings.capture(self.install, self.feeder.key).binding
        self.assertFalse(policy.execute_approval_ok(a, self.feeder.pk, b, control="feed"))
        self.assertTrue(policy.execute_approval_ok(a, self.feeder.pk, b))  # the approval itself still stands

    def test_sensor_only_asks_for_nothing(self):
        """A connector appliance with no controls: no "Allow control" row, nothing to approve or renew."""
        from bdh_sdk import appliance_contracts as contracts

        from appliances import views

        bare = contracts.Contract("pet_feeder/1", "Pet feeder", sensors={})
        with mock.patch.object(execute_path, "effective_contract", return_value=bare):
            self.assertIsNone(views._control_row(Appliance.objects.get(pk=self.feeder.pk)))
            policy.revoke(self.feeder.pk, self.admin)
            with transaction.atomic(), self.assertRaises(policy.NotApprovable):
                policy.approve(self.feeder.pk, self.admin)

    def test_inhub_and_execute_approvals_dont_cross(self):
        ControlApproval.objects.filter(appliance_id=self.feeder.pk).update(transport=common.INHUB)
        self.assertEqual(self.state(), "renew")  # an in-hub approval never allows connector control
        self.assertEqual(policy.approval_state(self.feeder.pk, transport=common.INHUB), "renew")
        ControlApproval.objects.filter(appliance_id=self.feeder.pk).update(transport=common.EXECUTE)
        self.assertEqual(policy.approval_state(self.feeder.pk, transport=common.INHUB), "renew")  # nor the reverse
        self.assertEqual(self.state(), "ok")


# -- §9.6 one claim per command, whatever the transport --------------------------------------------------

class OneClaimTests(SeamBase):
    def race(self, cmd, n=2, errors=None):
        """``n`` dispatchers on one command, released together past the pre-lock checks. Returns the
        number of attempts; ``errors`` (a list) collects the dispatchers' exceptions, else none may raise."""
        barrier = threading.Barrier(n, timeout=10)
        calls = {"n": 0}
        lock = threading.Lock()
        real = bindings.capture

        def capture(*a, **kw):
            with lock:
                calls["n"] += 1
                first = calls["n"] <= n
            if first:
                barrier.wait()
            return real(*a, **kw)

        expect_errors = errors is not None
        errors = [] if errors is None else errors

        def run():
            try:
                pipeline.dispatch(cmd.pk, self.seam.transport)
            except Exception as exc:  # noqa: BLE001 - reported below
                errors.append(exc)
            finally:
                connection.close()

        with mock.patch.object(bindings, "capture", side_effect=capture):
            threads = [threading.Thread(target=run) for _ in range(n)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
        if not expect_errors:
            self.assertEqual(errors, [])
        return CommandAttempt.objects.filter(command_id=cmd.pk).count()

    def test_racing_dispatchers_claim_once(self):
        cmd = self.feed()
        self.assertEqual(self.race(cmd), 1)
        self.assertEqual(self.vendor.writes, [1])

    def test_an_inhub_retry_after_an_execute_attempt_is_refused(self):
        cmd = self.feed()
        self.seam.send(cmd)
        Command.objects.filter(pk=cmd.pk).update(state=common.ACCEPTED, settled_at=None)  # as if still open
        self.assertIsNone(pipeline.dispatch(cmd.pk, pipeline.transport_named(common.INHUB)))
        self.assertIsNone(pipeline.dispatch(cmd.pk))
        self.assertEqual(CommandAttempt.objects.filter(command_id=cmd.pk).count(), 1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            CommandAttempt.objects.create(attempt_id=uuid.uuid4(), command_id=cmd.pk, n=2, binding_id=cmd.binding_id,
                                          mapping_version=0, transport=common.EXECUTE, outcome=common.CLAIMED,
                                          claimed_at=timezone.now(), send_by=cmd.send_by)
        self.assertEqual(self.vendor.writes, [1])

    def test_negative_control_without_attempt_execute_once_still_one_send(self):
        """Drop the execute partial-unique constraint: the locked ``exists()`` check under the appliance
        lock still allows one claim (the constraint is the backstop, not the guard)."""
        with connection.cursor() as c:
            c.execute("DROP INDEX attempt_execute_once")  # a partial unique constraint is an index
        self.addCleanup(_restore_constraint)
        cmd = self.feed()
        self.assertEqual(self.race(cmd, n=3), 1)
        self.assertEqual(self.vendor.writes, [1])

    def test_negative_control_without_the_locked_check_both_reach_the_claim(self):
        """Proves the race reaches the claim together: with the locked ``exists()`` check and both execute
        constraints gone, the second dispatcher gets as far as inserting its claim, and only
        ``attempt_n_once`` (the last backstop) stops it."""
        with connection.cursor() as c:
            c.execute("DROP INDEX attempt_execute_once")  # a partial unique constraint is an index
            c.execute("ALTER TABLE appliances_commandattempt DROP CONSTRAINT attempt_execute_first")
        self.addCleanup(_restore_constraint, both=True)
        cmd = self.feed()

        class _NoAttempts:
            def exists(self):
                return False

        with mock.patch.object(Command, "attempts", new_callable=mock.PropertyMock,
                               return_value=_NoAttempts()), \
                mock.patch.object(execute_path, "handoff", return_value=None):
            errors = []
            n = self.race(cmd, errors=errors)
        self.assertEqual(n, 1)
        self.assertEqual(len(errors), 1)
        self.assertIn("attempt_n_once", str(errors[0]))


def _restore_constraint(both=False):
    with connection.cursor() as c:
        c.execute("DELETE FROM appliances_commandattempt")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS attempt_execute_once ON appliances_commandattempt (command_id) "
                  "WHERE transport = 'execute'")
        if both:
            c.execute("ALTER TABLE appliances_commandattempt ADD CONSTRAINT attempt_execute_first "
                      "CHECK (NOT (transport = 'execute') OR n = 1)")
