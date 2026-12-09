"""M5 H2 review r1-5: the Controls section of a connector appliance (``execute``).

Classes of bug: a connector appliance's card judged by the hub's ESPHome gate and link (neither ever sends
it: "no direct link" for a feeder that works); a card that offers to send what only its app's page may;
a paused hub showing controls as usable; a section built from the declared contract instead of the
admitted one.
"""
from unittest import mock

from django.urls import reverse

from appliances.control import common, policy, quiesce, ui
from appliances.models import Appliance

from .test_seam_e2e import SeamBase


class _Asked(AssertionError):
    pass


def _never(*_a, **_k):
    raise _Asked("the ESPHome gate or link was asked about a connector appliance")


class ExecuteSectionTests(SeamBase):
    def section(self):
        return ui.section(Appliance.objects.prefetch_related("values").get(pk=self.feeder.pk))

    def never_asked(self):
        """Gate and link both blow up if asked; an execute section must not need either."""
        g = mock.patch.object(ui.gate, "is_open", side_effect=_never)
        lk = mock.patch.object(ui, "link", side_effect=_never)
        g.start(), lk.start()
        self.addCleanup(g.stop)
        self.addCleanup(lk.stop)

    def test_ready_it_points_at_the_app_and_offers_nothing_to_send(self):
        self.never_asked()
        s = self.section()
        self.assertEqual((s["state"], s["enabled"], s["readonly"]), (ui.IN_APP, False, True))
        self.assertEqual(s["note"]["url"], "/apps/petkit/")
        self.assertIn("PetKit", s["note"]["text"])
        self.assertEqual([c["name"] for c in s["controls"]], ["feed"])
        self.assertTrue(all(c["locked"] for c in s["controls"]))

    def test_paused_it_says_so_first_and_keeps_the_labels(self):
        self.never_asked()
        quiesce.pause("test")
        s = self.section()
        self.assertEqual(s["state"], ui.PAUSED)
        self.assertEqual(s["note"], {"text": ui.PAUSED_ADMIN, "kind": "paused"})
        self.assertFalse(s["enabled"])
        self.assertEqual([c["label"] for c in s["controls"]], ["Feed"])
        policy.revoke(self.feeder.pk, self.admin)  # paused outranks everything else
        self.assertEqual(self.section()["state"], ui.PAUSED)

    def test_not_allowed_and_stopped_come_from_its_execute_approval_and_connector(self):
        self.never_asked()
        policy.revoke(self.feeder.pk, self.admin)
        self.assertEqual(self.section()["state"], ui.NOT_ALLOWED)
        policy.approve(self.feeder.pk, self.admin)
        self.assertEqual(self.section()["state"], ui.IN_APP)
        type(self.install).objects.filter(pk=self.install.pk).update(enabled=False)
        self.assertEqual(self.section()["state"], ui.STOPPED)

    def test_the_section_is_the_admitted_contracts(self):
        from appliances.control import execute_path

        with mock.patch.object(execute_path, "effective_contract", return_value=None):
            self.assertIsNone(self.section())  # nothing admitted: no section, whatever it declares

    def test_the_card_and_json_show_it(self):
        self.never_asked()
        self.client.force_login(self.admin)
        page = self.client.get(reverse("appliances")).content.decode()
        self.assertIn('"state": "in_app"', page)
        quiesce.pause("test")
        data = self.client.get(reverse("appliances_controls", args=[self.feeder.key])).json()["controls"]
        self.assertEqual((data["state"], data["note"]["text"]), (ui.PAUSED, ui.PAUSED_ADMIN))

    def test_negative_control_judged_as_in_hub_the_gate_and_link_are_asked(self):
        self.never_asked()
        with mock.patch.object(ui, "transport_for", return_value=common.INHUB):
            with self.assertRaises(_Asked):
                self.section()
