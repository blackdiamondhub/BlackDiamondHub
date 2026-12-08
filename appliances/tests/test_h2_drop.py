"""M5 H2 review r1-4: an admitted build that drops its extension.

The feeder's binding follows ``petkit.feeder/1``. Build B stops declaring it and the drop is approved for B:
the feeder then follows its base type (``pet_feeder/1``) with the base type's authority and caps, so a feed
is still sent (after the admin's "Allow control" at the new authority) and the extension's control isn't.
A build that drops it with no approval, or declares it unapproved, has no authority at all. Rolling back to
build A brings the extension's authority back, and forward again the base's: each build its own caps.
"""
import uuid
from unittest import mock

from bdh_sdk import appliance_contracts as contracts

from django.db import transaction

from appliances import bindings, registry
from appliances.control import common, execute_path, pipeline, policy
from appliances.models import Appliance
from broker import tokens
from broker.models import AppInstall

from . import h2_rig, h2_seam
from .base import supervisor_runs_admitted
from .test_m5_registry import DIGEST_A, DIGEST_B, DIGEST_C, FEEDER, feeder_manifest
from .test_seam_e2e import GUEST_LIGHT, SeamBase, _atomic_delete_commands


class DropTests(SeamBase):
    extension = GUEST_LIGHT

    def build(self, image, manifest, *, approve=True):
        """Admit ``image`` (declaring ``manifest``) for the connector; ``approve``: its approvals (a drop
        included) as the install page records them, and the admin's "Allow control" at the new authority."""
        AppInstall.objects.filter(pk=self.install.pk).update(manifest=manifest)
        self.install.refresh_from_db()
        if approve:
            # Admission as ``bindings`` runs it: judged and recorded while the old build is still the
            # admitted one (a drop is judged against what the bound appliances run under now), then the
            # admitted image moves. A narrowing drop needs no admin.
            self.assertTrue(registry.admission(self.install.app_id, image, manifest).ok)
            registry.record(self.install.app_id, image, manifest)
            self.new_token(image)
            h2_rig.execute_ready(self, self.install, self.feeder, self.admin, image=image)
        else:
            AppInstall.objects.filter(pk=self.install.pk).update(manifest_image=image, admitted_image=image)
            supervisor_runs_admitted(self, answer_mapping=False)
        self.install.refresh_from_db()
        self.seam.loop.running = image.rpartition("@")[2]
        _atomic_delete_commands()  # each build starts with an empty rate window

    def new_token(self, image):
        """A new build runs with a token minted for it, as admission mints one (``bindings``): the old
        build's token is refused for the new one."""
        with transaction.atomic():
            row = bindings.lock_identity(self.install.pk)
            tokens.switch_generation(row, tokens.next_generation(row.app_id, row.generation, image=image),
                                     pending=False)

    def feeder_now(self):
        return Appliance.objects.get(pk=self.feeder.pk)

    def light(self):
        return pipeline.accept(self.feeder_now(), "petkit_light", True, user=self.admin,
                               principal_class=common.ADMIN, via="screen", origin="ui",
                               confirmation_id=uuid.uuid4())

    def sent_feed(self):
        before = len(self.vendor.writes)
        cmd = h2_seam.accept_feed(self.feeder_now(), self.admin)
        if cmd.state == common.ACCEPTED:
            self.seam.send(cmd)
        return cmd, len(self.vendor.writes) - before

    def assert_extension_build(self):
        c = execute_path.effective_contract(self.feeder_now())
        self.assertIsNotNone(c)
        self.assertEqual(c.to_dict(), registry._effective(GUEST_LIGHT).to_dict())
        self.assertIn("petkit_light", c.controls)
        cmd, writes = self.sent_feed()
        self.assertEqual((cmd.state, writes), (common.ACCEPTED, 1), cmd.reason)
        self.assertEqual(self.light().state, common.ACCEPTED)

    def assert_base_build(self):
        c = execute_path.effective_contract(self.feeder_now())
        self.assertIsNotNone(c, "an approved drop must keep the base type's authority")
        self.assertEqual(c.to_dict(), contracts.BASE[FEEDER].to_dict())  # base controls and caps only
        self.assertNotIn("petkit_light", c.controls)
        self.assertEqual(c.rate, contracts.BASE[FEEDER].rate)
        cmd, writes = self.sent_feed()
        self.assertEqual((cmd.state, writes), (common.ACCEPTED, 1), (h2_seam.states(cmd), self.seam.connector.preflight_answers))
        again, writes = self.sent_feed()  # the base type's appliance cap holds on this build
        self.assertEqual((again.state, again.reason, writes), (common.REFUSED, "rate_limited", 0))
        light = self.light()
        self.assertEqual(light.state, common.REFUSED)

    def test_an_approved_drop_follows_the_base_type_and_rollback_restores_each_build(self):
        self.assert_extension_build()                               # A: extension
        self.build(DIGEST_B, feeder_manifest())                     # B drops it, approved
        self.assertTrue(registry.admitted_drop(self.install, GUEST_LIGHT.id))
        self.assert_base_build()
        self.build(DIGEST_A, feeder_manifest(extensions=[GUEST_LIGHT]))  # roll back to A
        self.assertFalse(registry.admitted_drop(self.install, GUEST_LIGHT.id))
        self.assert_extension_build()
        self.build(DIGEST_B, feeder_manifest())                     # and forward to B again
        self.assert_base_build()

    def test_negative_control_without_the_drop_fallback_the_base_build_has_no_authority(self):
        self.build(DIGEST_B, feeder_manifest())
        with mock.patch.object(registry, "admitted_drop", return_value=False):
            self.assertIsNone(execute_path.effective_contract(self.feeder_now()))
            with self.assertRaises(AssertionError):
                self.assert_base_build()

    def test_negative_control_a_drop_recorded_for_another_build_is_not_this_ones(self):
        self.build(DIGEST_B, feeder_manifest())
        self.build(DIGEST_C, feeder_manifest(), approve=False)  # same declaration, never admitted with approval
        self.assertFalse(registry.admitted_drop(self.install, GUEST_LIGHT.id))

    def test_a_drop_nobody_approved_has_no_authority(self):
        self.build(DIGEST_C, feeder_manifest(), approve=False)
        self.assertFalse(registry.admitted_drop(self.install, GUEST_LIGHT.id))
        self.assertIsNone(execute_path.effective_contract(self.feeder_now()))
        self.assertEqual(policy.effective_authority(self.feeder_now()), (None, ""))
        cmd, writes = self.sent_feed()
        self.assertEqual(writes, 0)
        self.assertNotEqual(cmd.state, common.OBSERVED)

    def test_an_unapproved_declaration_has_no_authority(self):
        self.build(DIGEST_C, feeder_manifest(extensions=[GUEST_LIGHT]), approve=False)
        self.assertIsNone(execute_path.effective_contract(self.feeder_now()))
        _cmd, writes = self.sent_feed()
        self.assertEqual(writes, 0)
