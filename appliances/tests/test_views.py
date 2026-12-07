from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bdh_sdk import appliances as ap
from appliances import apply, identity, views, worker
from appliances.models import Appliance, Incident, Mapping
from hub_settings import vault

from .base import SPEC, appliance, approved_mapping, connector_install, mapping_stamp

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
    databases = {"default", "history"}  # a mapping save takes the history fence; no fence, no save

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

    def test_remove_is_a_hold_not_a_native_confirm(self):
        appliance(self.install)
        name = Appliance.objects.get().name
        page = self.client.get(reverse("appliances_connectors"))
        self.assertContains(page, f'<span class="lbl">Remove {name}</span>', html=False)
        self.assertContains(page, f'aria-label="Press and hold to remove {name}"')
        self.assertContains(page, 'data-hold-pending="Removing…"')
        self.assertContains(page, "Removing an appliance also deletes its readings, incidents and history.")
        self.assertNotContains(page, "return confirm(")
        self.assertNotContains(page, "onsubmit")

    def test_create_map_and_approve(self):
        page = self.client.get(reverse("appliances_connectors"))
        self.assertContains(page, "EcoNet")
        r = self.client.post(reverse("appliances_new", args=["econet"]),
                             {"label": "Water heater", "type": "water_heater/1"})
        self.assertRedirects(r, reverse("appliances_mapping", args=["water-heater"]), fetch_redirect_response=False)

        page = self.client.get(reverse("appliances_mapping", args=["water-heater"]))
        self.assertContains(page, "sensor.econet_hpwh_upper_tank_temperature")
        self.assertContains(page, "Not encrypted")
        r = self.client.post(reverse("appliances_mapping", args=["water-heater"]), {
            "ha_instance": "ha", "ha_device": "dev1", "esphome_host": "192.168.10.28", "esphome_port": "6053",
            "esphome_key": "c2VjcmV0c2VjcmV0c2VjcmV0c2VjcmV0c2VjcmV0MTI=", "stamp": mapping_stamp("water-heater"),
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
            "ha_instance": "ha", "ha_device": "dev1", "role_upper_temp": "", "esphome_host": "",
            "stamp": mapping_stamp("heater")})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(Mapping.objects.filter(appliance__key="heater", approved_at__isnull=False).exists())

    def test_add_while_the_connector_is_updating_changes_nothing(self):
        from broker import leases

        lease = leases.acquire("econet", "update")  # another process is updating it
        try:
            r = self.client.post(reverse("appliances_new", args=["econet"]),
                                 {"label": "Water heater", "type": "water_heater/1"})
        finally:
            lease.release()
        self.assertContains(r, "EcoNet is updating. Nothing has changed. Try again in a minute.", status_code=409)
        # Nothing changed: the neutral note, not a warning (UX spec I).
        self.assertContains(r, '<div class="hst-note info" role="status"><i class="fas fa-circle-info" '
                               'aria-hidden="true"></i> EcoNet is updating.', status_code=409)
        self.assertFalse(Appliance.objects.exists())

    def test_add_after_the_connector_was_uninstalled_meanwhile_changes_nothing(self):
        from appliances import bindings
        from broker.models import AppInstall

        real = bindings.check_key

        def uninstalled_meanwhile(key):
            real(key)
            AppInstall.objects.filter(app_id="econet").delete()

        with mock.patch.object(bindings, "check_key", uninstalled_meanwhile):
            r = self.client.post(reverse("appliances_new", args=["econet"]),
                                 {"label": "Water heater", "type": "water_heater/1"})
        self.assertRedirects(r, reverse("appliances_connectors"), fetch_redirect_response=False)
        self.assertFalse(Appliance.objects.exists())
        self.assertContains(self.client.get(reverse("appliances_connectors")),
                            "EcoNet isn't installed any more. Nothing has changed.")

    def test_add_after_an_update_dropped_the_type_changes_nothing(self):
        from appliances import bindings
        from broker.models import AppInstall

        real = bindings.check_key

        def updated_meanwhile(key):
            real(key)
            row = AppInstall.objects.get(app_id="econet")
            row.manifest = dict(row.manifest, appliance_types=[])
            row.save(update_fields=["manifest"])

        with mock.patch.object(bindings, "check_key", updated_meanwhile):
            r = self.client.post(reverse("appliances_new", args=["econet"]),
                                 {"label": "Water heater", "type": "water_heater/1"})
        self.assertContains(r, "Nothing has changed.", status_code=409)
        self.assertContains(r, '<div class="hst-note info" role="status"><i class="fas fa-circle-info" '
                               'aria-hidden="true"></i> EcoNet can', status_code=409)
        self.assertFalse(Appliance.objects.exists())

    def test_a_stale_add_page_after_an_uninstall_or_an_update_says_why(self):
        """The page was shown, then the connector was uninstalled or lost the type: the answer says so
        (not a 404, nor an error on a type picker the page no longer shows), and nothing is added."""
        from broker.models import AppInstall

        form = {"label": "Water heater", "type": "water_heater/1"}
        row = AppInstall.objects.get(app_id="econet")
        row.manifest = dict(row.manifest, appliance_types=[])
        row.save(update_fields=["manifest"])
        r = self.client.post(reverse("appliances_new", args=["econet"]), form)
        self.assertContains(r, "EcoNet can&#x27;t read a water heater now. Nothing has changed.", status_code=400)
        self.assertNotContains(r, "Pick a type this connector reads.", status_code=400)
        AppInstall.objects.filter(app_id="econet").delete()
        with mock.patch("broker.catalog.snapshot", return_value={"apps": {"econet": {"name": "EcoNet"}}}):
            r = self.client.post(reverse("appliances_new", args=["econet"]), form)
            self.assertRedirects(r, reverse("appliances_connectors"), fetch_redirect_response=False)
            self.assertContains(self.client.get(reverse("appliances_connectors")),
                                "EcoNet isn't installed any more. Nothing has changed.")
        # An id the hub doesn't know: its text from the URL is never shown.
        r = self.client.post(reverse("appliances_new", args=["Injected_Text"]), form)
        self.assertRedirects(r, reverse("appliances_connectors"), fetch_redirect_response=False)
        page = self.client.get(reverse("appliances_connectors"))
        self.assertContains(page, "That connector isn't installed any more. Nothing has changed.")
        self.assertNotContains(page, "Injected")
        self.assertFalse(Appliance.objects.exists())

    def test_create_appliance_needs_a_real_connector(self):
        from appliances import bindings

        from broker.tests.base import make_install

        plain = make_install("plain")
        with self.assertRaises(bindings.BindError):
            bindings.create_appliance("lamp", plain, "water_heater/1", "Lamp")
        self.assertFalse(Appliance.objects.exists())

    def test_bad_appliance_id_is_refused(self):
        r = self.client.post(reverse("appliances_new", args=["econet"]),
                             {"label": "Heater", "key": "Bad Key!", "type": "water_heater/1"})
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

    def test_every_level_has_a_label_and_an_icon_the_page_defines(self):
        page = self.client.get(reverse("appliances")).content.decode()
        for level in (*ap.VERDICTS, *ap.SEVERITIES):
            self.assertIn(f'<symbol id="ap-i-{views.ICONS[level]}"', page, level)
        for level in (*ap.VERDICTS, ap.CRITICAL):
            self.assertIn(level, views.VERDICT_LABELS)

    def test_a_critical_alert_shows_urgent_with_the_error_icon(self):
        heater = appliance(self.install)
        approved_mapping(heater)
        heater.verdict = ap.PROBLEM
        heater.save(update_fields=["verdict"])
        Incident.objects.create(appliance=heater, family="leak", severity=ap.CRITICAL,
                                headline="Leak detected", opened_at=timezone.now())
        page = self.client.get(reverse("appliances"))
        self.assertContains(page, 'class="ap-card critical"')
        self.assertContains(page, '<use href="#ap-i-error"/></svg>Urgent')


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


def _pdf(pages=3):
    import io

    from PIL import Image

    images = [Image.new("RGB", (200, 260), (255, 255, 255)) for _ in range(pages)]
    buf = io.BytesIO()
    images[0].save(buf, "PDF", save_all=True, append_images=images[1:])
    return buf.getvalue()


class FakeResponse:
    def __init__(self, body, status=200):
        self.body, self.status_code, self.is_redirect, self.headers = body, status, False, {}

    def iter_content(self, _size):
        yield self.body

    def close(self):
        pass


class HowtoTests(TestCase):
    URL = "https://files.example.com/manual.pdf#page=2"

    def setUp(self):
        import tempfile
        from pathlib import Path

        from appliances import howto

        self.staff = get_user_model().objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(self.staff)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patcher in (mock.patch.object(howto, "CACHE_DIR", Path(tmp.name)),
                        mock.patch("appliances.howto.socket.getaddrinfo",
                                   return_value=[(2, 1, 6, "", ("93.184.216.34", 443))])):
            patcher.start()
            self.addCleanup(patcher.stop)
        heater = appliance(connector_install())
        self.incident = Incident.objects.create(
            appliance=heater, family="maintenance", severity="maintenance", headline="Filter due.",
            opened_at=timezone.now(),
            howto={"title": "Clean the air filter", "steps": ["Lift it out.", "Rinse it."], "url": self.URL})

    def test_card_is_short_and_opens_in_the_page(self):
        page = self.client.get(reverse("appliances"))
        self.assertContains(page, "Clean the air filter")
        self.assertNotContains(page, "Lift it out.")
        self.assertNotContains(page, 'href="https://files.example.com')
        self.assertContains(page, f'data-howto="{reverse("appliances_howto", args=[self.incident.pk])}"')

    def test_pdf_pages_render_from_the_linked_page(self):
        with mock.patch("appliances.howto.requests.get", return_value=FakeResponse(_pdf())) as get:
            info = self.client.get(reverse("appliances_howto", args=[self.incident.pk])).json()
            png = self.client.get(reverse("appliances_howto_page", args=[self.incident.pk, 2]))
            self.client.get(reverse("appliances_howto_page", args=[self.incident.pk, 3]))
        self.assertEqual(info, {"pages": 3, "start": 2})
        self.assertEqual(png["Content-Type"], "image/png")
        self.assertTrue(png.content.startswith(b"\x89PNG"))
        self.assertEqual(get.call_count, 1)  # fetched once, then cached
        self.assertEqual(get.call_args.args[0], "https://files.example.com/manual.pdf")

    def test_refuses_links_into_the_network_and_non_pdfs(self):
        url = reverse("appliances_howto", args=[self.incident.pk])
        with mock.patch("appliances.howto.socket.getaddrinfo",
                        return_value=[(2, 1, 6, "", ("192.168.10.1", 443))]), \
                mock.patch("appliances.howto.requests.get") as get:
            self.assertEqual(self.client.get(url).status_code, 502)
        get.assert_not_called()
        with mock.patch("appliances.howto.requests.get", return_value=FakeResponse(b"<html>")):
            self.assertEqual(self.client.get(url).status_code, 502)
        self.assertEqual(self.client.get(reverse("appliances_howto_page", args=[self.incident.pk, 9])).status_code,
                         404)

class IdentityTests(TestCase):
    """What an appliance is: staff > reported > connector, nothing guessed, and staff only."""

    def setUp(self):
        self.staff = get_user_model().objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(self.staff)
        self.heater = appliance(connector_install())
        approved_mapping(self.heater, spec={**SPEC, "identity": {"brand": "Rheem", "model": "from connector"}},
                         device_info={"project_name": "esphome-econet.esphome-econet", "project_version": "v3.0.2",
                                      "model": "esp32-s3-devkitc-1", "esphome_version": "2025.7.4"})

    def values(self):
        self.heater.refresh_from_db()
        return {f["name"]: (f["value"], f["source"]) for f in identity.fields(self.heater)}

    def decode(self, **reported):
        apply.apply(self.heater, ap.Decoded(identity=reported), "esphome", evaluate=False)

    def test_reported_beats_connector_and_a_blank_report_erases_nothing(self):
        self.decode(model="CPROPH80 T2 RH375-SO", serial="S123", size="80 Gallon")
        self.decode(model="", firmware="WH-HPW5-H6-01-04")
        v = self.values()
        self.assertEqual(v["brand"], ("Rheem", "connector"))
        self.assertEqual(v["model"], ("CPROPH80 T2 RH375-SO", "reported"))
        self.assertEqual(v["firmware"], ("WH-HPW5-H6-01-04", "reported"))
        self.assertEqual(v["installed"], ("", ""))
        self.assertEqual(v["interface"], ("esphome-econet v3.0.2 · esp32-s3-devkitc-1 · ESPHome 2025.7.4",
                                          "reported"))
        self.assertEqual(identity.header(self.heater), ["Rheem", "CPROPH80 T2 RH375-SO", "80 Gallon"])

    def test_staff_edits_win_until_reset(self):
        self.decode(model="CPROPH80")
        url = reverse("appliances_details", args=["heater"])
        self.client.post(url, {"brand": "Rheem", "model": "ProTerra 80", "size": "", "installer": "Acme Plumbing"})
        self.heater.refresh_from_db()
        # Unchanged fields aren't pinned, so a later report still lands.
        self.assertEqual(self.heater.identity_staff, {"model": "ProTerra 80", "installer": "Acme Plumbing"})
        self.decode(model="CPROPH80 v2")
        self.assertEqual(self.values()["model"], ("ProTerra 80", "staff"))
        self.client.post(url, {"brand": "", "model": "ProTerra 80", "installer": "Acme Plumbing"})
        self.assertEqual(self.values()["brand"], ("", ""))  # a blank edit hides what the connector said
        self.client.post(url, {"reset_field": "model"})
        self.assertEqual(self.values()["model"], ("CPROPH80 v2", "reported"))

    def test_details_page_and_card_header(self):
        self.decode(model="CPROPH80", serial="SERIAL-SECRET", size="80 Gallon")
        page = self.client.get(reverse("appliances"))
        self.assertContains(page, "Rheem · CPROPH80 · 80 Gallon")
        self.assertContains(page, reverse("appliances_details", args=["heater"]))
        self.assertNotContains(page, "SERIAL-SECRET")
        page = self.client.get(reverse("appliances_details", args=["heater"]))
        self.assertContains(page, 'type="password" class="hst-in txt" id="ap-id-serial"')
        self.client.logout()
        self.client.force_login(get_user_model().objects.create_user("guest", password="pw"))
        self.assertNotEqual(self.client.get(reverse("appliances_details", args=["heater"])).status_code, 200)
        self.client.post(reverse("appliances_details", args=["heater"]), {"model": "x"})
        self.heater.refresh_from_db()
        self.assertEqual(self.heater.identity_staff, {})
