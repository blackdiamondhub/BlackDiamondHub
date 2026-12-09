"""M5 H1: /appliances/ cards for an appliance its connector registered (lights/1, pet_feeder/1), and the
hub-fixed loudness of the families those connectors signal (plan §6.7, §6.8; UX 18, 20)."""

from bdh_sdk import appliances as ap
from django.urls import reverse

from appliances import bindings, rules
from appliances.models import Appliance, Incident
from broker.models import AppInstall

from .base import signal
from .test_m5_registry import OpsBase


class CardTests(OpsBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)
        self.register(name="Kitchen feeder")
        self.feeder = self.connect()
        self.ok("appliances.report", {"key": self.feeder.key,
                                      "values": {"online": True, "food_low": False, "petkit_desiccant_days": 12}})

    def page(self):
        resp = self.client.get(reverse("appliances"))
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()

    def card(self, html=None, key=None):
        html = html if html is not None else self.page()
        start = html.index(f'id="appliance-{key or self.feeder.key}"')
        end = html.find('<section class="ap-card', start + 1)
        return html[start:end if end > 0 else None]

    def test_reported_by_its_app_with_its_readings_and_no_controls(self):
        card = self.card()
        self.assertIn("Reported by PetKit", card)
        self.assertNotIn("via ", card)
        self.assertIn("petkit_desiccant_days", card)  # an extension sensor is shown like a base one
        # pet_feeder/1 has a feed control, but this card never sends: the app's page does (H2 confirm sheet).
        # The card shows the control's state read-only (review F5): every control locked, no send.
        import json
        import re

        sec = json.loads(re.search(r'<div class="apc" data-apc><script type="application/json">(.*?)</script>',
                                   card, re.S).group(1))
        self.assertTrue(sec["readonly"])
        self.assertFalse(sec["enabled"])
        self.assertTrue(all(c["locked"] for c in sec["controls"]), sec)
        self.assertNotIn("Not connected", card)

    def test_open_app_only_for_a_connector_with_pages(self):
        self.assertNotIn("Open PetKit", self.card())  # this one is headless (kind: connector)
        m = dict(self.install.manifest, capabilities=["connector", "ui"])
        AppInstall.objects.filter(pk=self.install.pk).update(manifest=m)
        card = self.card()
        self.assertIn('href="/apps/petkit/">Open PetKit ›</a>', card)

    def test_a_row_an_older_hub_added_says_so_and_links_to_connect(self):
        Appliance.objects.filter(pk=self.feeder.pk).update(approved_at=None)
        card = self.card()
        self.assertIn("Added by an older version of the hub. Connect it to keep it up to date.", card)
        self.assertIn(reverse("appliances_connectors") + f"#appliance-{self.feeder.key}", card)
        self.assertIn("petkit_desiccant_days", card)  # readings keep showing (fail closed for commands only)

    def test_a_proposal_is_never_a_card(self):
        self.register("d2", "Hall feeder")
        self.assertNotIn("Hall feeder", self.page())

    def test_negative_control_a_hub_mapped_appliance_has_no_reported_by(self):
        other = bindings.create_appliance("heater", self.install, "pet_feeder/1", "Old feeder")
        Appliance.objects.filter(pk=other.pk).update(source_app="")
        card = self.card(key="heater")
        self.assertNotIn("Reported by", card)


class ConnectorsRowTests(OpsBase):
    """Settings → Connectors for a connector that registers its own appliances: no hand mapping, no
    Add-appliance form, none of the water heater's facts, and (M5 H2) its own Allow control: the admitted
    contract plus the admin's Allow control is the execute authority."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)
        self.register(name="Kitchen feeder")
        self.feeder = self.connect()

    def section(self):
        resp = self.client.get(reverse("appliances_connectors"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        start = html.index(f'id="connector-{self.install.app_id}"')
        return html[start:html.index("</section>", start)]

    def test_a_registering_connector_has_no_mapping_add_form_or_water_heater_text(self):
        sec = self.section()
        self.assertIn("Kitchen feeder", sec)
        self.assertIn("Connected", sec)
        for absent in ("Not mapped yet", "Mapping</a>", "Add appliance", 'class="ap-new"',
                       "Control is off for this hub", "It heats water", "Not yet tested on this heater"):
            self.assertNotIn(absent, sec)
        self.assertIn("finds its appliances by itself", sec)
        self.assertIn("Allow control of Kitchen feeder", sec)  # H2: the execute Allow control

    def test_a_row_an_older_hub_added_offers_connect_not_connected(self):
        Appliance.objects.filter(pk=self.feeder.pk).update(approved_at=None)
        sec = self.section()
        self.assertIn("Added by an older version of the hub. Connect it to keep it up to date.", sec)
        self.assertNotIn("Not connected", sec)
        self.assertNotIn('<span class="st ok">Connected</span>', sec)

    def test_negative_control_a_connector_without_register_keeps_the_add_form(self):
        perms = [p for p in self.install.requested_permissions if p != "appliances.register"]
        AppInstall.objects.filter(pk=self.install.pk).update(requested_permissions=perms)
        sec = self.section()
        self.assertIn("Add appliance", sec)
        self.assertNotIn("finds its appliances by itself", sec)


class FamilyTests(OpsBase):
    def setUp(self):
        super().setUp()
        self.register()
        self.feeder = self.connect()

    def signal(self, family, severity, text):
        self.ok("appliances.signal", {"key": self.feeder.key,
                                      "signal": signal(f"petkit_{family}", family, severity, text=text)})
        return Incident.objects.get(appliance=self.feeder, family=family)

    def test_the_hub_fixes_how_loud_each_family_is(self):
        # Every family at the loudest severity a connector could send: the hub's table wins.
        for family, want in rules.FAMILY_SEVERITY.items():
            with self.subTest(family):
                self.assertEqual(self.signal(family, ap.CRITICAL, f"{family} text.").severity, want)

    def test_desiccant_is_routine_maintenance(self):
        # Maintenance never pushes (outbox; its own tests): the hub's severity is what keeps it quiet.
        inc = self.signal(rules.DESICCANT, ap.PROBLEM, "Replace the desiccant")
        self.assertEqual(inc.severity, ap.MAINTENANCE)
        self.assertEqual(inc.headline, "Routine maintenance: replace the desiccant. The feeder is working normally.")

    def test_negative_control_another_family_keeps_the_connector_severity(self):
        self.assertEqual(self.signal("jammed", ap.CRITICAL, "The feeder is jammed.").severity, ap.CRITICAL)

    def test_nouns_for_the_new_types(self):
        self.assertEqual(rules.noun(self.feeder), "feeder")
        self.assertEqual(rules.noun(Appliance(type="lights/1")), "light")
