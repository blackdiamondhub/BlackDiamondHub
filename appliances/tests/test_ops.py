import json
from unittest import mock

from django.test import TestCase

from broker.models import AuditEntry
from broker.tests.base import auth, reset_broker
from appliances.models import ActiveSignal, CurrentValue, Delivery

from .base import GOOD_VALUES, appliance, approved_mapping, connector_install, signal


def _no_send(*_a, **_k):
    return True, "HTTP 200"


class OpsTests(TestCase):
    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        self.install = connector_install()
        self.heater = appliance(self.install)

    def call(self, op, payload, install=None):
        return self.client.post(f"/_broker/rpc/{op}", json.dumps(payload), content_type="application/json",
                                SERVER_PORT="8099", HTTP_AUTHORIZATION=auth(install or self.install))

    def test_report_stores_values(self):
        resp = self.call("appliances.report", {"key": "heater", "values": GOOD_VALUES})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["result"], {"accepted": True})
        self.assertEqual(CurrentValue.objects.get(appliance=self.heater, sensor="hot_water_pct").value, 80)
        self.assertEqual(CurrentValue.objects.get(appliance=self.heater, sensor="mode").source, "connector")

    def test_report_records_a_vendor_source(self):
        resp = self.call("appliances.report", {"key": "heater", "values": GOOD_VALUES, "source": "arctic"})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(CurrentValue.objects.get(appliance=self.heater, sensor="mode").source, "arctic")
        for bad in ("ha", "esphome", "Arctic", "a" * 13, 7):
            resp = self.call("appliances.report", {"key": "heater", "values": GOOD_VALUES, "source": bad})
            self.assertEqual(resp.status_code, 400, bad)

    def test_report_needs_the_grant(self):
        other = connector_install("econet2", grants=[])
        appliance(other, key="heater2")
        resp = self.call("appliances.report", {"key": "heater2", "values": GOOD_VALUES}, install=other)
        self.assertEqual(resp.status_code, 403)

    def test_only_the_installs_own_appliances(self):
        other = connector_install("econet2")
        resp = self.call("appliances.report", {"key": "heater", "values": GOOD_VALUES}, install=other)
        self.assertEqual(resp.status_code, 404)
        self.assertFalse(CurrentValue.objects.exists())

    def test_report_values_are_type_checked(self):
        resp = self.call("appliances.report", {"key": "heater", "values": {"hot_water_pct": "lots"}})
        self.assertEqual(resp.status_code, 400)
        resp = self.call("appliances.report", {"key": "heater", "values": {"not_a_sensor": 1}})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(CurrentValue.objects.exists())

    def test_event_is_kept_in_recent_events(self):
        resp = self.call("appliances.event", {"key": "heater", "kind": "element_on", "observed_at": 1.7e9,
                                              "data": {"w": 4500}})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.heater.refresh_from_db()
        self.assertEqual(self.heater.recent_events[0]["kind"], "element_on")

    def test_signal_is_audited_and_clears(self):
        approved_mapping(self.heater)
        with mock.patch("hub_settings.phone.deliver", _no_send):
            resp = self.call("appliances.signal", {"key": "heater", "signal": signal("T132", "vendor_alarm", "problem")})
            self.assertEqual(resp.status_code, 200, resp.content)
            self.assertTrue(ActiveSignal.objects.filter(code="T132").exists())
            self.assertTrue(AuditEntry.objects.filter(op="appliances.signal", allowed=True).exists())
            self.assertTrue(Delivery.objects.filter(incident__family="vendor_alarm").exists())
            resp = self.call("appliances.signal",
                             {"key": "heater", "signal": signal("T132", "vendor_alarm", "problem", active=False)})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(ActiveSignal.objects.exists())

    def test_bad_signal_is_refused(self):
        resp = self.call("appliances.signal", {"key": "heater", "signal": {"code": "x"}})
        self.assertEqual(resp.status_code, 400)

    def test_manifest_kind_is_surfaced(self):
        from broker import remote

        spec = remote.spec_from_manifest(self.install, self.install.manifest)
        self.assertEqual(spec.kind, "connector")
        self.assertEqual(spec.appliance_types, ("water_heater/1",))
