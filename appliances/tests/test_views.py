from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bdh_sdk import appliances as ap
from appliances import worker
from appliances.models import Appliance, Incident, Mapping
from hub_settings import vault

from .base import SPEC, appliance, approved_mapping, connector_install

KEY = vault.new_key()
REGISTRY = {
    "devices": [{"id": "dev1", "name": "EcoNet HPWH", "manufacturer": "Rheem", "model": "ProTerra"},
                {"id": "dev2", "name": "Kitchen lamp"}],
    "entities": [
        {"entity_id": "sensor.econet_hpwh_upper_tank_temperature", "device_id": "dev1"},
        {"entity_id": "sensor.econet_hpwh_upper_tank_temperature_2", "device_id": "dev1"},
        {"entity_id": "sensor.econet_hpwh_alarm_1", "device_id": "dev1"},
        {"entity_id": "light.kitchen", "device_id": "dev2"},
    ],
}


class PagesTests(TestCase):
    def setUp(self):
        vault.set_provider(vault.StaticKeyProvider(("k1", KEY)))
        self.addCleanup(vault.set_provider, None)
        self.staff = get_user_model().objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(self.staff)
        self.install = connector_install()
        for target, value in (("appliances.connector.mapping", ap.MappingSpec.from_dict(SPEC)),
                              ("bdh_sdk.ha.get_registry", REGISTRY),
                              ("hub_settings.ha.instances", [{"id": "ha", "name": "Home Assistant"}]),
                              ("hub_settings.ha.default_id", "ha"),
                              ("appliances.worker.nudge", None)):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_non_staff_are_sent_away(self):
        self.client.logout()
        guest = get_user_model().objects.create_user("guest", password="pw")
        self.client.force_login(guest)
        for url in (reverse("appliances"), reverse("appliances_connectors")):
            self.assertNotEqual(self.client.get(url).status_code, 200)

    def test_nav_link_only_with_an_appliance(self):
        self.assertNotContains(self.client.get(reverse("appliances_connectors")), 'id="appliances-link"')
        appliance(self.install)
        self.assertContains(self.client.get(reverse("appliances_connectors")), 'id="appliances-link"')

    def test_create_map_and_approve(self):
        page = self.client.get(reverse("appliances_connectors"))
        self.assertContains(page, "EcoNet")
        r = self.client.post(reverse("appliances_new", args=["econet"]),
                             {"name": "Water heater", "type": "water_heater/1"})
        self.assertRedirects(r, reverse("appliances_mapping", args=["water-heater"]), fetch_redirect_response=False)

        page = self.client.get(reverse("appliances_mapping", args=["water-heater"]))
        self.assertContains(page, "sensor.econet_hpwh_upper_tank_temperature")
        self.assertContains(page, "Not encrypted")
        r = self.client.post(reverse("appliances_mapping", args=["water-heater"]), {
            "ha_instance": "ha", "ha_device": "dev1", "esphome_host": "192.168.10.28", "esphome_port": "6053",
            "esphome_key": "c2VjcmV0c2VjcmV0c2VjcmV0c2VjcmV0c2VjcmV0MTI=",
        })
        self.assertEqual(r.status_code, 302)
        m = Appliance.objects.get(key="water-heater").mapping
        self.assertEqual(m.version, 1)
        self.assertIsNotNone(m.approved_at)
        self.assertEqual(m.roles["upper_temp"], {"ha_entity": "sensor.econet_hpwh_upper_tank_temperature",
                                                 "esphome_object_id": "upper_tank_temperature"})
        self.assertEqual(m.roles["alarm"]["esphome_object_id"], "alarm_1")
        self.assertEqual(m.esphome_key_secret, worker.secret_name("water-heater"))
        self.assertIn(m.esphome_key_secret, vault.names(worker.VAULT_OWNER))

    def test_approve_needs_the_required_roles(self):
        appliance(self.install)
        r = self.client.post(reverse("appliances_mapping", args=["heater"]), {
            "ha_instance": "ha", "ha_device": "dev1", "role_upper_temp": "", "esphome_host": ""})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(Mapping.objects.filter(appliance__key="heater", approved_at__isnull=False).exists())

    def test_bad_appliance_id_is_refused(self):
        r = self.client.post(reverse("appliances_new", args=["econet"]),
                             {"name": "Heater", "key": "Bad Key!", "type": "water_heater/1"})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(Appliance.objects.exists())

    def test_appliances_page_and_acknowledge(self):
        heater = appliance(self.install)
        approved_mapping(heater)
        incident = Incident.objects.create(appliance=heater, family="fault", severity="problem",
                                           headline="The heater reports a fault.", opened_at=timezone.now())
        page = self.client.get(reverse("appliances"))
        self.assertContains(page, "Water heater")
        self.assertContains(page, "The heater reports a fault.")
        r = self.client.post(reverse("appliances_ack", args=[incident.pk]))
        self.assertEqual(r.status_code, 302)
        incident.refresh_from_db()
        self.assertIsNotNone(incident.acknowledged_at)


class EsphomeObjectIdTests(TestCase):
    def test_renamed_device_strips_the_node_prefix(self):
        # Seen at Sun Peaks: the HA device is "Water Heater" but entities carry the node name.
        from appliances.views import esphome_object_id

        device = {"name": "Water Heater"}
        entities = ["sensor.econet_hpwh_upper_tank_temperature", "sensor.econet_hpwh_alarm_1",
                    "climate.econet_hpwh"]
        self.assertEqual(esphome_object_id(entities[0], device, entities), "upper_tank_temperature")
        self.assertEqual(esphome_object_id(entities[2], device, entities, "water_heater"), "water_heater")
        self.assertEqual(esphome_object_id("sensor.water_heater_power", device), "power")
