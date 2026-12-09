"""M5 H2 §9.4 (finding 1): approving a widened build carries forward the live "Allow control" approvals of
that app's appliances, only on the admission it belongs to, atomically with it.

Classes of bug: a carry committed for an admission that didn't happen (HELD, MISMATCH); a carry of what
the admin didn't see (a revoke or rebind since the page, or inside the transaction); a carry that widens
an approval it shouldn't (revoked, stale, in-hub, another app's).
"""
import dataclasses
from unittest import mock

from django.db import transaction
from django.utils import timezone

from appliances import approval, bindings, registry
from appliances.control import common, execute_path, policy
from appliances.models import Appliance, ContractApproval, ControlApproval
from broker.models import AppInstall
from broker.tests.base import make_install
from hub_settings.test_types_approval import (HoldFixture, card_text, ctl, feeder_ext, m)

from .test_m5_registry import DIGEST_A, DIGEST_B, DIGEST_C, FEEDER

#: Build B: one new control ("Extra"), so the feeder's authority widens under the same extension id.
WIDER = lambda: m(feeder_ext(petkit_extra=ctl(type="bool", kind="action", label="Extra")))  # noqa: E731


def _connect(appliance):
    Appliance.objects.filter(pk=appliance.pk).update(approved_at=timezone.now())


class CarryFixture(HoldFixture):
    def setUp(self):
        super().setUp()
        registry.approve("petkit", DIGEST_A, self.install.manifest, self.admin)
        self.kitchen = Appliance.objects.get(key="kitchen")
        _connect(self.kitchen)
        policy.approve(self.kitchen.pk, self.admin)
        self.approval = policy.live_approval(self.kitchen.pk)
        self.assertEqual(self.approval.transport, common.EXECUTE)
        self.old = self.approval.spec_digest

    def approval_row(self, pk=None):
        return ControlApproval.objects.get(pk=pk or self.approval.pk)

    def b_approved(self):
        return ContractApproval.objects.filter(image_digest=DIGEST_B.rpartition("@")[2]).exists()

    def assert_untouched(self):
        row = self.approval_row()
        self.assertEqual((row.spec_digest, row.controls, row.revoked_at), (self.old, self.approval.controls, None))
        self.assertFalse(self.b_approved())
        self.assertEqual(self.row().admitted_image, DIGEST_A)


class CarryTests(CarryFixture):
    def test_web_approve_keeps_allow_control_and_gains_the_new_control(self):
        self.run_b(WIDER())
        shown = self.page()
        text = card_text(shown.content.decode())
        self.assertIn("Kitchen already has Allow control and keeps it under the new rules.", text)
        self.approve_post()
        self.assertEqual(self.row().admitted_image, DIGEST_B)
        row = self.approval_row()
        self.assertIsNone(row.revoked_at)  # the same approval, no second click
        self.assertIn("petkit_extra", row.controls)
        self.assertNotEqual(row.spec_digest, self.old)
        self.assertEqual(row.spec_digest, policy.effective_authority(Appliance.objects.get(pk=self.kitchen.pk))[1])
        self.assertEqual(policy.approval_state(self.kitchen.pk), "ok")

    def test_cli_approve_keeps_allow_control(self):
        self.run_b(WIDER())
        self.cli()
        self.assertEqual(self.row().admitted_image, DIGEST_B)
        self.assertEqual(policy.approval_state(self.kitchen.pk), "ok")
        self.assertIn("petkit_extra", self.approval_row().controls)

    def test_held_admission_carries_nothing(self):
        self.run_b(WIDER())
        seen = self.page().context["types"]["token"]
        real, real_write = registry.admission, registry.approve_exact
        written = []

        def write(*a, **kw):
            written.append(1)
            return real_write(*a, **kw)

        def held(*a, **kw):  # admission's own verdict, after the write: "no" (the publisher listing failed)
            v = real(*a, **kw)
            return dataclasses.replace(v, ok=False, reason="publisher listing failed") if written else v

        with mock.patch.object(registry, "admission", side_effect=held), \
                mock.patch.object(registry, "approve_exact", side_effect=write):
            _, outcome = approval.approve(self.row(), self.admin, seen=seen)
        self.assertEqual(outcome, bindings.HELD)
        self.assert_untouched()

    def test_mismatched_admission_carries_nothing(self):
        self.run_b(WIDER())
        seen = self.page().context["types"]["token"]
        real = registry.approve_exact

        def write_then_swap(app_id, image, writes, by):
            real(app_id, image, writes, by)
            AppInstall.objects.filter(pk=self.install.pk).update(manifest_image=DIGEST_C)

        with mock.patch.object(registry, "approve_exact", side_effect=write_then_swap):
            _, outcome = approval.approve(self.row(), self.admin, seen=seen)
        self.assertEqual(outcome, bindings.MISMATCH)
        self.assert_untouched()

    def test_a_revoke_between_the_page_and_the_post_changes_it(self):
        self.run_b(WIDER())
        seen = self.page().context["types"]["token"]
        policy.revoke(self.kitchen.pk, self.admin)
        _, outcome = approval.approve(self.row(), self.admin, seen=seen)
        self.assertEqual(outcome, approval.CHANGED)
        row = self.approval_row()
        self.assertIsNotNone(row.revoked_at)  # stays revoked
        self.assertEqual(row.spec_digest, self.old)
        self.assertFalse(self.b_approved())
        self.assertEqual(self.row().admitted_image, DIGEST_A)

    def test_a_rebind_between_the_page_and_the_post_changes_it(self):
        self.run_b(WIDER())
        seen = self.page().context["types"]["token"]
        bindings.end(Appliance.objects.get(pk=self.kitchen.pk), "test")
        _, outcome = approval.approve(self.row(), self.admin, seen=seen)
        self.assertEqual(outcome, approval.CHANGED)
        self.assertEqual(self.approval_row().spec_digest, self.old)
        self.assertFalse(self.b_approved())

    def test_a_revoke_inside_the_transaction_rolls_everything_back(self):
        """Between admission's token check and the conditional UPDATE (a mid-transaction hook)."""
        self.run_b(WIDER())
        seen = self.page().context["types"]["token"]
        real = approval.carry_forward

        def revoke_then_carry(snap, who, now=None):
            ControlApproval.objects.filter(pk=self.approval.pk).update(revoked_at=timezone.now())
            return real(snap, who, now)

        with mock.patch.object(approval, "carry_forward", side_effect=revoke_then_carry):
            _, outcome = approval.approve(self.row(), self.admin, seen=seen)
        self.assertEqual(outcome, approval.CHANGED)
        self.assert_untouched()  # the revoke made inside it rolled back with it, and nothing else committed

    def test_the_carry_set_is_in_the_token(self):
        self.run_b(WIDER())
        snap = self.snap()
        self.assertEqual([c[0] for c in snap.carry], [self.kitchen.pk])
        self.assertNotEqual(snap.token, dataclasses.replace(snap, carry=()).token)
        more = dataclasses.replace(snap, carry=tuple((*c[:6], (*c[6], "petkit_more")) for c in snap.carry))
        self.assertNotEqual(snap.token, more.token)  # an added control changes it

    def test_negative_control_without_the_carry_the_approval_needs_renewing(self):
        self.run_b(WIDER())
        with mock.patch.object(approval, "_carry", return_value=()):
            self.approve_post()
        self.assertEqual(self.row().admitted_image, DIGEST_B)
        self.assertEqual(policy.approval_state(self.kitchen.pk), "renew")


class UntouchedTests(CarryFixture):
    """Only live, ``ok`` execute approvals of this app's appliances move."""

    def setUp(self):
        super().setUp()
        now = timezone.now()
        self.rows = {}
        for key, transport, digest, revoked in (("attic", common.EXECUTE, None, now),
                                                ("porch", common.EXECUTE, "0" * 64, None),
                                                ("garage", common.INHUB, None, None)):
            a = bindings.create_appliance(key, self.install, FEEDER, key.title(), local_id=key)
            _connect(a)
            b = bindings.capture(self.install, key)
            self.rows[key] = ControlApproval.objects.create(
                appliance_id=a.pk, binding_id=b.binding, mapping_version=0, spec_digest=digest or self.old,
                roles=[], approved_at=now, transport=transport, controls=list(self.approval.controls),
                revoked_at=revoked)
        other = make_install("other", manifest=self.install.manifest, runtime=AppInstall.CONTAINER,
                             manifest_fetched_at=now, manifest_image=DIGEST_A.replace("petkit", "other"),
                             admitted_image=DIGEST_A.replace("petkit", "other"))
        hall = bindings.create_appliance("hall", other, FEEDER, "Hall", local_id="hall")
        _connect(hall)
        self.rows["hall"] = ControlApproval.objects.create(
            appliance_id=hall.pk, binding_id=bindings.capture(other, "hall").binding, mapping_version=0,
            spec_digest=self.old, roles=[], approved_at=now, transport=common.EXECUTE,
            controls=list(self.approval.controls))

    def test_revoked_stale_inhub_and_other_app_approvals_stay_as_they_were(self):
        before = {k: (r.spec_digest, list(r.controls), r.revoked_at) for k, r in self.rows.items()}
        self.run_b(WIDER())
        self.assertEqual([c[0] for c in self.snap().carry], [self.kitchen.pk])
        self.approve_post()
        self.assertEqual(self.row().admitted_image, DIGEST_B)
        for key, row in self.rows.items():
            with self.subTest(key):
                row.refresh_from_db()
                self.assertEqual((row.spec_digest, list(row.controls), row.revoked_at), before[key])
        self.assertIn("petkit_extra", self.approval_row().controls)  # and the one that should, did


class EffectiveContractTests(CarryFixture):
    def test_the_carried_digest_is_the_admitted_effective_contracts(self):
        self.run_b(WIDER())
        self.approve_post()
        with transaction.atomic():
            contract = execute_path.effective_contract(Appliance.objects.get(pk=self.kitchen.pk))
        self.assertIn("petkit_extra", contract.controls)
        self.assertEqual(self.approval_row().spec_digest, common.authority_digest(contract))
