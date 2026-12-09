"""M5 H2 §9.11, hosting the real-broker cases of §9.5 (sweep, start-up, demotion), §9.7, §9.8 and §9.10.

The real broker RPC endpoints, pipeline and ``ExecuteTransport``; a PetKit-style connector whose ``ap.preflight``
and ``ap.report`` are the SDK's own client calls to the hub's ``/_broker/rpc/`` (``h2_seam``). Only the
supervisor's HTTP hop to the app process is a loopback (its failure modes: ``test_m5_execute``). Every case
counts the vendor writes; each guard has a negative control that removes it and shows the case failing.
"""
import threading
import time
import uuid
from datetime import timedelta
from unittest import mock

from bdh_sdk import appliances as ap
from bdh_sdk.appliance_contracts import NUM, ControlDef, Extension, SensorDef
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.db import connection, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from appliances import bindings, registry
from appliances.control import common, consumer, epoch, execute_path, observe, pipeline, policy, quiesce, results
from appliances.models import Appliance, AttemptEvidence, Binding, Command, CommandAttempt, ControlOverride
from broker.models import AppInstall

from . import h2_rig, h2_seam
from .test_m5_registry import DIGEST_A, EXT_ID, FEEDER, OpsMixin, ext, feeder_manifest

#: PetKit's extension with a guest-usable state control (the feeder's light): drives guest commands, which
#: are the ones a local override stops (an admin's command clears an override instead).
LIGHT = ControlDef(type="bool", kind="state", label="Light", guest=True,
                   observe={"sensor": "petkit_light", "equals": "value", "within": 30})
GUEST_LIGHT = Extension(EXT_ID, "PetKit feeder", extends=FEEDER, owner="petkit", minor=1,
                        sensors={"petkit_desiccant_days": SensorDef(NUM), "petkit_light": SensorDef("bool")},
                        controls={"petkit_light": LIGHT})


def _atomic_delete_commands():
    with transaction.atomic():
        Command.objects.all().delete()


class SeamBase(OpsMixin, TransactionTestCase):
    extension = None

    def setUp(self):
        # Not OpsMixin.setUp: the connector is a container from the start (its binding records the build
        # and token generation the connector then signs its RPCs with), as a real install is.
        h2_rig.container_setup(self, self.extension)
        self.register()
        feeder = self.connect()
        h2_rig.execute_ready(self, self.install, feeder, self.admin)
        self.feeder = Appliance.objects.get(pk=feeder.pk)
        self.seam = h2_seam.Seam(self, self.install)
        self.vendor = self.seam.vendor

    def feed(self, value=1, **kw):
        cmd = h2_seam.accept_feed(self.feeder, self.admin, value, **kw)
        self.assertEqual(cmd.state, common.ACCEPTED, cmd.reason)
        self.assertEqual(cmd.transport, common.EXECUTE)
        return cmd

    def guest_command(self, value=True):
        """A guest's accepted ``petkit_light`` command as accept records it (the guest's own sharing checks
        are the consumer suite's; here only what the permit boundary re-checks matters)."""
        now = timezone.now()
        gen, ep = epoch.current(self.feeder.pk)
        return Command.objects.create(
            command_id=uuid.uuid4(), correlation_id=uuid.uuid4(), appliance_id=self.feeder.pk, binding_id=gen,
            contract=EXT_ID, control="petkit_light", value=value, kind="state", principal_class=common.GUEST,
            via="page", origin="ui", binding_gen=gen, auth_epoch=ep, transport=common.EXECUTE,
            state=common.ACCEPTED, authority=h2_rig.authority(self.feeder), issued_at=now,
            send_by=now + timedelta(seconds=30), observe_by=now + timedelta(seconds=60))

    def parked(self, cmd, change):
        """Hand ``cmd`` off, park the connector in its vendor reads (before preflight), ``change()`` the
        world, let it go. Returns the command's (state, reason, attempt outcome)."""
        self.vendor.park()
        self.seam.send_async(cmd)
        self.assertTrue(self.vendor.parked.is_set(), "the connector never reached its vendor read")
        self.assertEqual(h2_seam.states(cmd)[2], common.SENDING)  # handed off: the change is after B
        change()
        self.seam.join()
        return h2_seam.states(cmd)

    def assert_no_write(self, cmd):
        self.assertEqual(self.vendor.writes, [])
        self.assertEqual(self.seam.permits(cmd), 0)


# -- §9.11: the seam's main paths ------------------------------------------------------------------------

class EndToEndTests(SeamBase):
    def test_accepted_then_the_bound_report_is_fed(self):
        cmd = self.feed()
        attempt = self.seam.send(cmd)
        self.assertEqual(self.vendor.writes, [1])
        self.assertEqual(h2_seam.states(cmd), (common.OBSERVED, "", common.SENT))
        self.assertEqual(Command.objects.get(pk=cmd.pk).permit_attempt, attempt.pk)
        self.assertEqual(len(self.seam.broker.preflights()), 1)
        self.assertEqual(AttemptEvidence.objects.filter(attempt_id=attempt.pk).count(), 1)
        self.assertEqual(self.seam.loop.calls[0]["command"].attempt_id, str(attempt.pk))

    def test_a_connector_refusal_is_not_sent(self):
        self.seam.connector.refuse = "offline"
        cmd = self.feed()
        self.seam.send(cmd)
        self.assertEqual(self.vendor.writes, [])
        self.assertEqual(h2_seam.states(cmd), (common.REFUSED, "offline", common.NOT_SENT))

    def test_a_crash_mid_write_is_uncertain_and_never_resent(self):
        self.seam.connector.crash = True
        cmd = self.feed()
        self.seam.send(cmd)
        self.assertEqual(self.vendor.writes, [1])
        self.assertEqual(h2_seam.states(cmd), (common.ACCEPTED, "", common.UNCERTAIN))
        self.assertIsNone(self.seam.send(cmd))  # a second dispatch never claims it again
        pipeline.sweep(timezone.now() + timedelta(minutes=10))
        observe.expire(timezone.now() + timedelta(minutes=10))
        self.assertEqual(self.vendor.writes, [1])
        self.assertEqual(h2_seam.states(cmd)[0], common.TIMED_OUT)  # "Not confirmed", never "Fed"

    def test_another_build_running_is_not_sent(self):
        """The container runs another digest than the fence names: the runtime answers 403 before any
        handler runs (``BDH_IMAGE_DIGEST``)."""
        self.seam.loop.running = "sha256:" + "f" * 64
        cmd = self.feed()
        self.seam.send(cmd)
        self.assertEqual(self.vendor.writes, [])
        self.assertEqual(self.vendor.reads, 0)
        self.assertEqual(h2_seam.states(cmd), (common.REFUSED, "fence_mismatch", common.NOT_SENT))

    def test_negative_control_the_right_build_is_sent(self):
        self.seam.loop.running = DIGEST_A.rpartition("@")[2]
        cmd = self.feed()
        self.seam.send(cmd)
        self.assertEqual(self.vendor.writes, [1])

    def test_accepted_without_a_permit_never_becomes_dispatched(self):
        """A connector that skips ``ap.preflight`` and writes anyway: recorded, never "Fed"."""
        vendor = self.vendor

        class NoPreflight:
            def execute(self, cmd):
                vendor.write(cmd.value)
                ap.report(cmd.key, {"online": True, "last_fed_at": time.time(), "last_fed_portions": 1},
                          command=cmd, sampled_at=time.time())
                return ap.Accepted()

        self.seam.loop.connector = NoPreflight()
        cmd = self.feed()
        self.seam.send(cmd)
        self.assertEqual(h2_seam.states(cmd), (common.ACCEPTED, "", common.UNCERTAIN))
        c = Command.objects.get(pk=cmd.pk)
        self.assertIsNone(c.dispatched_at)
        self.assertIsNone(c.permit_attempt)
        observe.expire(timezone.now() + timedelta(minutes=10))
        self.assertEqual(h2_seam.states(cmd)[0], common.TIMED_OUT)  # its evidence never counts

    def test_the_same_scenarios_on_the_sdk_fake_hub_give_the_same_answers(self):
        """``bdh_sdk.testing.FakeAppliances`` (what app tests use) ends the same three paths the same way."""
        from bdh_sdk.testing.appliances import install_fake_appliances

        hub_answers = {"fed": (common.OBSERVED, 1), "refused": (common.REFUSED, 0), "crash": (common.TIMED_OUT, 1)}
        for case, (state, writes) in hub_answers.items():
            with self.subTest(case), install_fake_appliances(app_id="petkit") as fake:
                fake.add("feeder", FEEDER, "Kitchen feeder", values={"online": True})
                vendor = h2_seam.Vendor()
                pk = h2_seam.PetKit(vendor, refuse="offline" if case == "refused" else None, crash=case == "crash")
                fake.serve(lambda ref, cmd, _pk=pk: _pk.execute(cmd))
                res = fake.confirm("feeder", "feed", 1)
                if res["command_id"] is not None:
                    fake.advance(600)
                    res = fake.status(res["command_id"]).to_dict()
                self.assertEqual((res["state"], len(vendor.writes)), (state, writes))


# -- §9.7: the permit boundary, through the real broker ------------------------------------------------

class OverrideTests(SeamBase):
    """r3 finding 1: a local override doesn't move the epoch; preflight's full write policy still refuses."""

    extension = GUEST_LIGHT

    def override(self):
        ControlOverride.objects.create(appliance_id=self.feeder.pk, control="petkit_light", value_reported=False,
                                       value_intended=True, since=timezone.now())

    def test_an_override_installed_after_the_handoff_gets_no_permit(self):
        cmd = self.guest_command()
        before = epoch.current(self.feeder.pk)
        self.assertEqual(self.parked(cmd, self.override), (common.REFUSED, "local_override", common.NOT_SENT))
        self.assertEqual(epoch.current(self.feeder.pk), before)  # the epoch didn't move: only the policy saw it
        self.assert_no_write(cmd)
        self.assertEqual(self.seam.connector.preflight_answers, ["authority_changed"])

    def test_negative_control_without_the_write_policy_in_execute_check_it_gets_a_permit(self):
        cmd = self.guest_command()
        real = policy.failures

        def no_override(c, ctl, **kw):
            return [r for r in real(c, ctl, **kw) if r != "local_override"]

        self.vendor.park()
        self.seam.send_async(cmd)
        self.override()
        with mock.patch.object(policy, "failures", side_effect=no_override):
            self.seam.join()
        self.assertEqual(self.vendor.writes, [True])
        self.assertEqual(self.seam.permits(cmd), 1)


class PermitBoundaryTests(SeamBase):
    extension = GUEST_LIGHT

    def refused(self, change):
        cmd = self.feed()
        state, reason, outcome = self.parked(cmd, change)
        self.assert_no_write(cmd)
        self.assertEqual((state, outcome), (common.REFUSED, common.NOT_SENT))
        return reason

    def test_the_admin_stops_control(self):
        self.assertEqual(self.refused(lambda: policy.revoke(self.feeder.pk, self.admin)), "authority_changed")

    def test_a_same_id_authority_change(self):
        """The same extension id re-approved for the running build with a control added: same id, a new
        authority digest. No permit (and the old approval doesn't cover it either)."""
        wider = Extension(EXT_ID, "PetKit feeder", extends=FEEDER, owner="petkit", minor=2,
                          sensors=dict(GUEST_LIGHT.sensors),
                          controls={"petkit_light": LIGHT,
                                    "petkit_reset": ControlDef(type="bool", kind="action", label="Reset",
                                                               observe=None)})

        def widen():
            m = feeder_manifest(extensions=[ext(wider)])
            AppInstall.objects.filter(pk=self.install.pk).update(manifest=m)
            registry.approve("petkit", DIGEST_A, m, self.admin)
            registry.record("petkit", DIGEST_A, m)

        before = h2_rig.authority(self.feeder)
        reason = self.refused(widen)
        self.assertNotEqual(h2_rig.authority(self.feeder), before)
        self.assertEqual(execute_path.effective_contract(self.feeder).id, EXT_ID)  # the same id
        self.assertIn(reason, ("authority_changed", "control_not_approved"))

    def test_the_digest_alone_refuses_a_same_id_authority_change(self):
        """Mutation m07: the same widening with the write policy blind to it (it would also say
        ``control_not_approved``). Only the authority-digest check at preflight stands between the attempt
        and a permit, and it must refuse."""
        wider = Extension(EXT_ID, "PetKit feeder", extends=FEEDER, owner="petkit", minor=2,
                          sensors=dict(GUEST_LIGHT.sensors),
                          controls={"petkit_light": LIGHT,
                                    "petkit_reset": ControlDef(type="bool", kind="action", label="Reset",
                                                               observe=None)})

        def widen():
            m = feeder_manifest(extensions=[ext(wider)])
            AppInstall.objects.filter(pk=self.install.pk).update(manifest=m)
            registry.approve("petkit", DIGEST_A, m, self.admin)
            registry.record("petkit", DIGEST_A, m)

        cmd = self.feed()
        with mock.patch.object(policy, "failures", return_value=[]):
            state, reason, outcome = self.parked(cmd, widen)
        self.assert_no_write(cmd)
        self.assertEqual((state, reason, outcome), (common.REFUSED, "authority_changed", common.NOT_SENT))

    def test_an_attempt_claimed_for_another_build_gets_no_permit(self):
        """Mutation m11: the attempt's recorded build differs from the build the binding holds now, and
        nothing else changed. Only the image check at preflight refuses it."""
        from .test_m5_registry import DIGEST_B

        cmd = self.feed()
        self.parked(cmd, lambda: CommandAttempt.objects.filter(command_id=cmd.pk).update(image=DIGEST_B))
        self.assert_no_write(cmd)
        self.assertEqual(self.seam.connector.preflight_answers, ["authority_changed"])

    def test_a_rebind(self):
        def rebind():
            bindings.end(Appliance.objects.get(pk=self.feeder.pk), "test")
            self.register()
            self.connect()

        self.assertIn(self.refused(rebind), ("authority_changed", "connector_changed", "no_connector"))

    def test_a_transport_that_is_now_inhub(self):
        def inhub():
            for where in ("appliances.control.execute_path.transport_for", "appliances.control.common.transport_for"):
                p = mock.patch(where, return_value=common.INHUB)
                p.start()
                self.addCleanup(p.stop)

        self.assertEqual(self.refused(inhub), "authority_changed")

    def test_a_build_swapped_under_the_attempt(self):
        """A token minted for another build: the install now runs DIGEST_B; the attempt was claimed for A."""
        from .test_m5_registry import DIGEST_B

        def swap():
            AppInstall.objects.filter(pk=self.install.pk).update(manifest_image=DIGEST_B, admitted_image=DIGEST_B)

        cmd = self.feed()
        self.parked(cmd, swap)
        self.assert_no_write(cmd)

    def test_a_disabled_connector(self):
        def disable():
            AppInstall.objects.filter(pk=self.install.pk).update(enabled=False)

        cmd = self.feed()
        self.parked(cmd, disable)
        self.assert_no_write(cmd)

    def test_every_other_policy_reason(self):
        for reason in ("bad_ticket", "control_not_approved", "writes_disabled", "not_admitted", "not_bound",
                       "no_connector", "guest_not_allowed", "needs_screen", "deadline", "connector_changed"):
            with self.subTest(reason):
                self.vendor.writes.clear()
                _atomic_delete_commands()
                real = policy.failures

                def failing(c, ctl, _r=reason, **kw):
                    return real(c, ctl, **kw) + [_r]

                def change():
                    p = mock.patch.object(policy, "failures", side_effect=failing)
                    p.start()
                    self.addCleanup(p.stop)
                    self._p = p

                cmd = self.feed()
                state, _why, outcome = self.parked(cmd, change)
                self._p.stop()
                self.assert_no_write(cmd)
                self.assertEqual((state, outcome), (common.REFUSED, common.NOT_SENT))

    def test_negative_control_nothing_changed_gets_the_permit(self):
        cmd = self.feed()
        self.assertEqual(self.parked(cmd, lambda: None), (common.OBSERVED, "", common.SENT))
        self.assertEqual(self.vendor.writes, [1])


# -- §9.5 r4: the periodic sweep, start-up recovery, direct hub-screen demotion --------------------------

class SweepTests(SeamBase):
    def test_three_sweeps_while_parked_then_exactly_one_write(self):
        cmd = self.feed()

        def sweeps():
            for _ in range(3):
                pipeline.sweep()

        self.assertEqual(self.parked(cmd, sweeps), (common.OBSERVED, "", common.SENT))
        self.assertEqual(self.vendor.writes, [1])
        self.assertEqual(self.seam.permits(cmd), 1)

    def test_negative_control_the_old_every_sweep_recovers_sending_rule(self):
        cmd = self.feed()

        def old_rule():
            with mock.patch.object(execute_path, "BOOT", "a-dead-boot"):
                execute_path.startup_recover()

        self.parked(cmd, old_rule)
        self.assertEqual(self.vendor.writes, [])
        self.assertEqual(self.seam.connector.preflight_answers, ["stale_attempt"])

    def test_past_send_by_the_sweep_ends_it_by_whether_a_permit_was_issued(self):
        cmd, _att = h2_rig.sending(self.install, self.feeder, send_in=timedelta(seconds=-60))
        CommandAttempt.objects.filter(command_id=cmd.pk).update(boot=execute_path.BOOT)
        execute_path.sweep()
        self.assertEqual(h2_seam.states(cmd), (common.REFUSED, "deadline", common.NOT_SENT))
        cmd2, att2 = h2_rig.sending(self.install, self.feeder, send_in=timedelta(seconds=-60))
        Command.objects.filter(pk=cmd2.pk).update(permit_attempt=att2.pk, permitted_at=timezone.now())
        execute_path.sweep()
        self.assertEqual(h2_seam.states(cmd2), (common.ACCEPTED, "", common.UNCERTAIN))


class StartupTests(SeamBase):
    def test_an_earlier_boot_is_recovered_and_this_boot_left_alone(self):
        cmd, att = h2_rig.sending(self.install, self.feeder)
        CommandAttempt.objects.filter(pk=att.pk).update(boot="old")
        cmd2, att2 = h2_rig.sending(self.install, self.feeder)
        CommandAttempt.objects.filter(pk=att2.pk).update(boot=execute_path.BOOT)
        pipeline.startup_sweep()
        self.assertEqual(h2_seam.states(cmd), (common.REFUSED, "hub_unreachable", common.NOT_SENT))
        self.assertEqual(h2_seam.states(cmd2), (common.ACCEPTED, "", common.SENDING))

    def test_restart_with_stored_evidence_settles_fed_without_a_second_report(self):
        """r3 finding 2: evidence committed while ``sending``, the ack never recorded (the hub died before
        txn C). The next boot's start-up recovery settles it from the stored evidence."""
        cmd = self.feed()
        with mock.patch.object(execute_path, "record", return_value=None):
            self.seam.send(cmd)
        self.assertEqual(h2_seam.states(cmd), (common.ACCEPTED, "", common.SENDING))
        self.assertEqual(AttemptEvidence.objects.filter(command_id=cmd.pk).count(), 1)
        reports = len(self.seam.broker.calls)
        with mock.patch.object(execute_path, "BOOT", "the-next-boot"):
            pipeline.startup_sweep()
        self.assertEqual(h2_seam.states(cmd), (common.OBSERVED, "", common.UNCERTAIN))
        self.assertEqual(len(self.seam.broker.calls), reports)  # no second report
        self.assertEqual(self.vendor.writes, [1])

    def test_negative_control_without_evidence_it_times_out(self):
        self.seam.connector.evidence = False
        cmd = self.feed()
        with mock.patch.object(execute_path, "record", return_value=None):
            self.seam.send(cmd)
        with mock.patch.object(execute_path, "BOOT", "the-next-boot"):
            pipeline.startup_sweep()
        self.assertEqual(h2_seam.states(cmd), (common.ACCEPTED, "", common.UNCERTAIN))
        observe.expire(timezone.now() + timedelta(minutes=10))
        self.assertEqual(h2_seam.states(cmd)[0], common.TIMED_OUT)


class DemotionTests(SeamBase):
    """r4 finding 1: a direct hub-screen submit (``appliances/views.py``: via "screen", no install) keeps the
    user re-check in ``policy.failures`` through hand-off and preflight."""

    def demote(self, **fields):
        return lambda: get_user_model().objects.filter(pk=self.admin.pk).update(**fields)

    def test_demoted_after_handoff(self):
        cmd = self.feed()
        self.assertFalse(policy.covered_by_principal(cmd))
        self.assertEqual(self.parked(cmd, self.demote(is_staff=False)),
                         (common.REFUSED, "bad_ticket", common.NOT_SENT))
        self.assert_no_write(cmd)

    def test_deactivated_after_handoff(self):
        cmd = self.feed()
        self.assertEqual(self.parked(cmd, self.demote(is_active=False)),
                         (common.REFUSED, "bad_ticket", common.NOT_SENT))
        self.assert_no_write(cmd)

    def test_demoted_before_handoff(self):
        cmd = self.feed()
        self.demote(is_staff=False)()
        self.seam.send(cmd)
        self.assertEqual(h2_seam.states(cmd)[:2], (common.REFUSED, "bad_ticket"))
        self.assertEqual(self.vendor.writes, [])
        self.assertEqual(self.vendor.reads, 0)

    def test_negative_control_the_r3_rule_lets_a_demoted_admin_write(self):
        """r3 exempted every via="screen" command from the user re-check while FinalPrincipal covered only
        an install's: a direct hub-screen feed then went out after its admin was demoted."""
        cmd = self.feed()
        with mock.patch.object(policy, "covered_by_principal", side_effect=lambda c: c.via in ("page", "screen")), \
                mock.patch.object(consumer.FinalPrincipal, "for_command", return_value=None):
            self.parked(cmd, self.demote(is_staff=False))
        self.assertEqual(self.vendor.writes, [1])

    def test_failures_and_final_principal_share_one_rule(self):
        import inspect

        self.assertIn("covered_by_principal(", inspect.getsource(policy.failures))
        self.assertIn("covered_by_principal(", inspect.getsource(consumer.FinalPrincipal.for_command))


# -- §9.8: an S14 redemption, then the principal ends while PetKit is in its vendor reads ---------------

class PrincipalTests(SeamBase):
    def s14(self):
        from django.middleware.csrf import CSRF_SESSION_KEY, _get_new_csrf_string
        from django.test import Client

        page = Client(enforce_csrf_checks=True)
        page.force_login(self.admin)
        session = page.session
        secret = _get_new_csrf_string()
        session[CSRF_SESSION_KEY] = secret
        session.save()
        hdr = {"HTTP_X_CSRFTOKEN": secret, "HTTP_ORIGIN": "http://testserver", "HTTP_SEC_FETCH_SITE": "same-origin"}
        resp = page.post("/_bdh/confirm/prepare", {"app_id": "petkit", "key": self.feeder.key, "control": "feed",
                                                   "value": 1, "request_id": uuid.uuid4().hex},
                         content_type="application/json", **hdr)
        self.assertEqual(resp.status_code, 200, resp.content)
        resp = page.post(resp.json()["redeem"], {}, content_type="application/json", **hdr)
        self.assertEqual(resp.status_code, 200, resp.content)
        cmd = Command.objects.get(pk=resp.json()["command_id"])
        self.assertEqual((cmd.via, cmd.install_id, cmd.confirmation_id is not None),
                         ("screen", self.install.pk, True))
        self.assertTrue(policy.covered_by_principal(cmd))
        return cmd

    def ended(self, change):
        cmd = self.s14()
        state, _reason, outcome = self.parked(cmd, change)
        self.assert_no_write(cmd)
        self.assertEqual((state, outcome), (common.REFUSED, common.NOT_SENT))

    def test_signed_out(self):
        self.ended(lambda: Session.objects.all().delete())

    def test_the_caller_app_is_reissued(self):
        """The calling install's token generation moved on (its grant re-issued): FinalPrincipal's caller
        check, under the install locks."""
        from django.db.models import F

        self.ended(lambda: AppInstall.objects.filter(pk=self.install.pk).update(generation=F("generation") + 1))

    def test_the_principal_ends_before_send_by(self):
        def shorten():
            Command.objects.filter(principal_until__isnull=False).update(
                principal_until=timezone.now() + timedelta(milliseconds=1))

        self.ended(shorten)

    def test_negative_control_still_signed_in_writes_once(self):
        cmd = self.s14()
        self.assertEqual(self.parked(cmd, lambda: None), (common.OBSERVED, "", common.SENT))
        self.assertEqual(self.vendor.writes, [1])

    def test_redeem_handoff_and_preflight_at_once_dont_deadlock(self):
        """Three threads on one appliance: a redeem, a hand-off and a preflight (each in the one lock order).
        A deadlock (or a lock wait past the timeout) fails the test."""
        first = self.feed()
        self.vendor.park()
        self.seam.send_async(first)  # parked before its preflight
        errors, done = [], []
        go = threading.Barrier(3, timeout=20)

        def run(fn):
            try:
                go.wait()
                fn()
                done.append(fn)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connection.close()

        # The redeem takes the principal's locks then the appliance's (its feed is then refused by the rate
        # limit: the locks are what's tested); the sweep takes the appliance's; the released connector's
        # preflight takes the principal's then the appliance's.
        threads = [threading.Thread(target=run, args=(f,), daemon=True) for f in (
            self.s14, pipeline.sweep, self.vendor.release)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertFalse(any(t.is_alive() for t in threads), "a thread is stuck: a lock-order deadlock")
        self.seam.join()
        self.assertEqual([e for e in errors if "deadlock" in str(e).lower()], [])


# -- §9.10: S16 evidence through the real broker -------------------------------------------------------

class EvidenceTests(SeamBase):
    def connector(self, fn):
        vendor, seam = self.vendor, self.seam

        class C:
            preflight_answers = []

            def execute(self, cmd):
                return fn(vendor, cmd)

        seam.loop.connector = C()

    @staticmethod
    def write_and_report(vendor, cmd, observed=None):
        refused = ap.preflight(cmd)
        if refused:
            return refused
        vendor.write(cmd.value)
        ap.report(cmd.key, {"online": True, "last_fed_at": time.time(), "last_fed_portions": cmd.value},
                  observed_at=observed, command=cmd,
                  sampled_at=time.time() if observed is None else observed)
        return None

    def test_a_lost_ack_with_evidence_is_fed(self):
        def lost(vendor, cmd):
            self.write_and_report(vendor, cmd)
            raise ConnectionError("the ack was lost")

        self.connector(lost)
        cmd = self.feed()
        self.seam.send(cmd)
        self.assertEqual(h2_seam.states(cmd), (common.OBSERVED, "", common.UNCERTAIN))

    def test_a_lost_ack_without_evidence_times_out_and_a_late_report_changes_nothing(self):
        def lost(vendor, cmd):
            refused = ap.preflight(cmd)
            if refused:
                return refused
            vendor.write(cmd.value)
            self.late = cmd
            raise ConnectionError("the ack was lost")

        self.connector(lost)
        cmd = self.feed()
        self.seam.send(cmd)
        observe.expire(timezone.now() + timedelta(minutes=10))
        self.assertEqual(h2_seam.states(cmd)[0], common.TIMED_OUT)
        settled = Command.objects.get(pk=cmd.pk).settled_at
        with ap.execute_scope(self.late):
            ap.report(self.late.key, {"online": True, "last_fed_at": time.time(), "last_fed_portions": 1},
                      command=self.late, sampled_at=time.time())
        c = Command.objects.get(pk=cmd.pk)
        self.assertEqual((c.state, c.settled_at), (common.TIMED_OUT, settled))
        self.assertEqual(AttemptEvidence.objects.filter(command_id=cmd.pk).count(), 1)  # kept as data only

    def test_a_refusal_with_evidence_is_fed_never_refused(self):
        def refused_after(vendor, cmd):
            self.write_and_report(vendor, cmd)
            return ap.Refused("device_refused")

        self.connector(refused_after)
        cmd = self.feed()
        self.seam.send(cmd)
        self.assertEqual(h2_seam.states(cmd), (common.OBSERVED, "", common.UNCERTAIN))

    def test_evidence_observed_before_the_claim_doesnt_count(self):
        self.connector(lambda v, c: self.write_and_report(v, c, observed=time.time() - 3600) or ap.Accepted())
        cmd = self.feed()
        self.seam.send(cmd)
        self.assertEqual(AttemptEvidence.objects.filter(command_id=cmd.pk).count(), 0)
        observe.expire(timezone.now() + timedelta(minutes=10))
        self.assertEqual(h2_seam.states(cmd)[0], common.TIMED_OUT)

    def test_an_ordinary_poll_and_an_unbound_feed_record_are_never_fed(self):
        def unbound(vendor, cmd):
            refused = ap.preflight(cmd)
            if refused:
                return refused
            vendor.write(cmd.value)
            # The next poll sees a feed of the same amount in the window, but nothing binds it to us.
            ap.report(cmd.key, {"online": True, "last_fed_at": time.time(), "last_fed_portions": cmd.value},
                      sampled_at=time.time())
            return ap.Accepted()

        self.connector(unbound)
        cmd = self.feed()
        self.seam.send(cmd)
        self.assertEqual(h2_seam.states(cmd), (common.DISPATCHED, "", common.SENT))
        observe.expire(timezone.now() + timedelta(minutes=10))
        self.assertEqual(h2_seam.states(cmd)[0], common.TIMED_OUT)  # "Not confirmed", never "Fed"

    def test_negative_control_evidence_stored_only_after_the_ack_loses_case_1(self):
        """The pre-S16 rule (evidence arriving before the ack is dropped): the report-then-ack PetKit path
        then never settles "Fed"."""
        with mock.patch.object(execute_path, "store_evidence", return_value=False):
            cmd = self.feed()
            self.seam.send(cmd)
        observe.expire(timezone.now() + timedelta(minutes=10))
        self.assertEqual(h2_seam.states(cmd)[0], common.TIMED_OUT)

    def test_a_report_racing_a_disconnect_is_never_fed_after_it(self):
        """r3 finding 2: the binding re-check, the evidence insert and reconciliation are one transaction
        under the appliance's lock, so "Fed" only when the report committed under the live binding."""
        for n in range(8):
            local = f"race{n}"
            self.register(local_id=local, name=f"Feeder {n}")
            feeder = self.connect(local_id=local)
            policy.approve(feeder.pk, self.admin)
            feeder = Appliance.objects.get(pk=feeder.pk)
            cmd, att = h2_rig.sending(self.install, feeder)
            Command.objects.filter(pk=cmd.pk).update(permit_attempt=att.pk, permitted_at=timezone.now())
            CommandAttempt.objects.filter(pk=att.pk).update(outcome=common.SENT, sent_at=timezone.now())
            cmd = Command.objects.get(pk=cmd.pk)
            env = execute_path.envelope(cmd, CommandAttempt.objects.get(pk=att.pk), feeder)
            go = threading.Barrier(2, timeout=20)

            def report():
                try:
                    go.wait()
                    with ap.execute_scope(env):
                        ap.report(env.key, {"online": True, "last_fed_at": time.time(), "last_fed_portions": 1},
                                  command=env, sampled_at=time.time())
                except Exception:  # noqa: BLE001 - refused: the binding ended first
                    pass
                finally:
                    connection.close()

            def disconnect():
                try:
                    go.wait()
                    bindings.end(Appliance.objects.get(pk=feeder.pk), "test")
                finally:
                    connection.close()

            ts = [threading.Thread(target=f, daemon=True) for f in (report, disconnect)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(30)
            ended = Binding.objects.get(pk=att.binding_id).until
            self.assertIsNotNone(ended)
            evidence = list(AttemptEvidence.objects.filter(attempt_id=att.pk))
            state = Command.objects.get(pk=cmd.pk).state
            self.assertEqual(state == common.OBSERVED, bool(evidence), n)
            for ev in evidence:
                self.assertLessEqual(ev.received_at, ended, n)


# -- §11 on the real seam --------------------------------------------------------------------------------

class QuiesceSeamTests(SeamBase):
    def test_parked_before_preflight_then_quiesced_is_not_sent_with_zero_writes(self):
        cmd = self.feed()
        self.addCleanup(quiesce.resume)
        counts = {}

        def pause():
            quiesce.pause("test")
            counts.update(quiesce.end_open())

        self.assertEqual(self.parked(cmd, pause), (common.REFUSED, "writes_disabled", common.NOT_SENT))
        self.assertEqual(counts["not_sent"], 1)
        self.assert_no_write(cmd)
        self.assertEqual(Command.objects.get(pk=cmd.pk).cause, quiesce.PAUSED)
        self.assertEqual(self.seam.connector.preflight_answers, ["stale_attempt"])
        self.assertIsNone(self.seam.send(cmd))  # no replay

    def test_a_permit_already_issued_makes_its_one_write_and_a_late_ack_cant_reopen(self):
        cmd = self.feed()
        self.addCleanup(quiesce.resume)
        real = h2_seam.Broker.preflight
        counts = {}

        def preflight_then_quiesce(broker, app_id, payload, timeout):
            out = real(broker, app_id, payload, timeout)
            quiesce.pause("test")
            counts.update(quiesce.end_open())
            return out

        with mock.patch.object(h2_seam.Broker, "preflight", preflight_then_quiesce):
            self.seam.send(cmd)
        self.assertEqual(counts["not_confirmed"], 1)
        self.assertEqual(self.vendor.writes, [1])  # quiesce can't recall an issued permit: exactly one write
        c = Command.objects.get(pk=cmd.pk)
        self.assertEqual((c.state, c.cause), (common.TIMED_OUT, quiesce.PAUSED))  # the ack didn't reopen it
        self.assertIsNone(c.dispatched_at)
        self.assertIsNone(self.seam.send(cmd))  # no replay

    def test_a_late_ack_after_expire_cant_reopen(self):
        cmd = self.feed()
        real = h2_seam.Broker.preflight

        def preflight_then_expire(broker, app_id, payload, timeout):
            out = real(broker, app_id, payload, timeout)
            pipeline.settle(cmd.pk, common.TIMED_OUT, "", timezone.now())
            return out

        with mock.patch.object(h2_seam.Broker, "preflight", preflight_then_expire):
            self.seam.send(cmd)
        c = Command.objects.get(pk=cmd.pk)
        self.assertEqual(c.state, common.TIMED_OUT)
        self.assertEqual(h2_seam.states(cmd)[2], common.SENT)  # only the attempt's outcome was recorded

    def test_while_paused_accept_refuses_and_the_reason_code_reaches_the_app(self):
        quiesce.pause("test")
        self.addCleanup(quiesce.resume)
        cmd = h2_seam.accept_feed(self.feeder, self.admin)
        self.assertEqual((cmd.state, cmd.reason, cmd.cause), (common.REFUSED, "writes_disabled", quiesce.PAUSED))
        self.assertEqual(results.wire_reason(cmd, 2), "paused")
        self.assertEqual(results.wire_reason(cmd, 1), "writes_disabled")
