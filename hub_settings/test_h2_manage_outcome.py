"""M5 H2 review r1-5: the Manage page's Approve changes reports what happened.

Class of bug: a message that says "Approved" for an outcome where nothing was committed. Since §2.3 the
schema approvals and the carry roll back with an admission that didn't happen (HELD, MISMATCH, CHANGED,
...), so only an admitted (or already admitted) build may read "Approved".
"""
from unittest import mock

from django.contrib.messages import get_messages

from appliances import approval, bindings, registry
from appliances.models import ContractApproval
from appliances.tests.test_m5_registry import DIGEST_A, DIGEST_B, DIGEST_C
from broker.models import AppInstall

from .test_types_approval import HoldFixture, ctl_light, feeder_ext, m

ADMITTED = ("admitted", "unchanged", bindings.RETOKENED)


class ManageOutcomeTests(HoldFixture):
    def light(self):
        return m(feeder_ext(petkit_light=ctl_light(rate={"guest": "5/min", "cap": "2/min", "min_interval_s": 60})))

    def said(self, resp):
        """The messages this post added (each post's redirect isn't followed, so earlier ones queue up)."""
        got = [(x.level_tag, str(x)) for x in get_messages(resp.wsgi_request)]
        self.client.get(resp["Location"])  # shown, so consumed
        return got

    def test_every_outcome_that_commits_nothing_never_says_approved(self):
        outcomes = [bindings.HELD, bindings.MISMATCH, approval.CHANGED, approval.REFUSED, approval.BUSY,
                    approval.NOTHING]
        self.client.force_login(self.admin)
        for outcome in outcomes:
            with self.subTest(outcome=outcome), mock.patch.object(approval, "approve", return_value=(None, outcome)):
                said = self.said(self.approve_post(seen="x"))
                self.assertEqual(len(said), 1)
                self.assertFalse(said[0][1].startswith("Approved"), said)
                self.assertNotEqual(said[0][0], "success", said)
        for outcome in ADMITTED:
            with self.subTest(outcome=outcome), mock.patch.object(approval, "approve", return_value=(None, outcome)):
                said = self.said(self.approve_post(seen="x"))
                self.assertTrue(said[0][1].startswith("Approved"), said)

    def test_a_real_held_approval_says_not_approved_and_nothing_is_kept(self):
        five = self.light()
        fifty = m(feeder_ext(petkit_light=ctl_light(rate={"guest": "50/min", "cap": "2/min", "min_interval_s": 60})))
        self.run_b(five)
        seen = self.page().context["types"]["token"]
        real = registry.approve_exact

        def swap_then_write(app_id, image, writes, by):  # admission then judges a schema nobody approved
            AppInstall.objects.filter(pk=self.install.pk).update(manifest=fifty)
            return real(app_id, image, writes, by)

        with mock.patch.object(registry, "approve_exact", side_effect=swap_then_write):
            said = self.said(self.approve_post(seen=seen))
        self.assertEqual(self.row().admitted_image, DIGEST_A)
        self.assertFalse(ContractApproval.objects.filter(image_digest=DIGEST_B.rpartition("@")[2]).exists())
        self.assertEqual(said[0][0], "warning", said)
        self.assertTrue(said[0][1].startswith("Not approved yet"), said)

    def test_a_real_mismatch_says_not_approved(self):
        self.run_b(self.light())
        seen = self.page().context["types"]["token"]
        real = registry.approve_exact

        def write_then_swap(app_id, image, writes, by):
            real(app_id, image, writes, by)
            AppInstall.objects.filter(pk=self.install.pk).update(manifest_image=DIGEST_C)

        with mock.patch.object(registry, "approve_exact", side_effect=write_then_swap):
            said = self.said(self.approve_post(seen=seen))
        self.assertEqual(self.row().admitted_image, DIGEST_A)
        self.assertTrue(said[0][1].startswith("Not approved:"), said)
