import json
from unittest import mock

from django.test import TestCase

from bdh_sdk import appliances as ap
from appliances import apply, connector
from appliances.models import ActiveSignal, CurrentValue

from .base import GOOD_VALUES, SPEC, appliance, approved_mapping, connector_install, signal


class FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        if isinstance(self._body, str):
            raise ValueError("not json")
        return self._body


class FakeConnector:
    """Decodes like a real connector would: upper temp in °F → °C, alarm text → a signal."""

    def __init__(self):
        self.calls = []

    def __call__(self, install, method, path, payload=None, timeout=None, **_kw):
        self.calls.append((method, path, payload))
        if path == connector.MAPPING_PATH:
            return FakeResponse(200, SPEC)
        snapshot = ap.Snapshot.from_dict(payload["snapshot"])
        upper = snapshot.states["upper_temp"]
        temp = float(upper.state)
        if upper.attributes.get("unit_of_measurement") == "°F":
            temp = round((temp - 32) * 5 / 9, 1)
        alarm = snapshot.states.get("alarm")
        signals = []
        if alarm is not None:
            signals.append(signal("T132", ap.VENDOR_ALARM, ap.PROBLEM, active=bool(alarm.state),
                                  text="Heat pump fault (T132)." if alarm.state else ""))
        decoded = ap.Decoded(values={**GOOD_VALUES, "upper_tank_temp": temp},
                             signals=tuple(ap.Signal.from_dict(s) for s in signals), observed_at=upper.observed_at)
        return FakeResponse(200, json.loads(json.dumps(decoded.to_dict())))


class ConnectorTests(TestCase):
    def setUp(self):
        self.install = connector_install()
        self.heater = appliance(self.install)
        approved_mapping(self.heater)
        self.fake = FakeConnector()
        patcher = mock.patch("broker.remote.signed_request", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def snapshot(self, alarm="T132"):
        return ap.Snapshot("esphome", {
            "upper_temp": ap.RoleState(122.0, {"unit_of_measurement": "°F"}, 1.7e9),
            "alarm": ap.RoleState(alarm, {}, 1.7e9),
        }, ("upper_temp",))

    def test_mapping_spec(self):
        spec = connector.mapping(self.install)
        self.assertEqual(spec.roles["upper_temp"].match, "upper_tank_temperature")
        self.assertEqual(self.fake.calls[0][:2], ("GET", "/_bdh/appliances/mapping"))

    def test_decode_round_trip(self):
        decoded = connector.decode(self.heater, self.snapshot())
        method, path, body = self.fake.calls[0]
        self.assertEqual((method, path), ("POST", "/_bdh/appliances/decode"))
        self.assertEqual(body["appliance"], {"key": "heater", "type": "water_heater/1", "name": "Water heater"})
        self.assertEqual(body["snapshot"]["changed"], ["upper_temp"])
        self.assertEqual(body["snapshot"]["states"]["upper_temp"]["attributes"]["unit_of_measurement"], "°F")
        apply.apply(self.heater, decoded, "esphome")
        value = CurrentValue.objects.get(appliance=self.heater, sensor="upper_tank_temp")
        self.assertEqual((value.value, value.source), (50.0, "esphome"))
        self.assertTrue(ActiveSignal.objects.filter(code="T132").exists())
        self.heater.refresh_from_db()
        self.assertEqual(self.heater.verdict, ap.PROBLEM)

    def test_errors_are_connector_errors(self):
        with mock.patch("broker.remote.signed_request", return_value=FakeResponse(500, {})):
            with self.assertRaises(connector.ConnectorError):
                connector.decode(self.heater, self.snapshot())
        with mock.patch("broker.remote.signed_request", return_value=FakeResponse(200, "<html>")):
            with self.assertRaises(connector.ConnectorError):
                connector.decode(self.heater, self.snapshot())
        bad = {"values": {"hot_water_pct": "full"}, "events": [], "signals": [], "observed_at": None}
        with mock.patch("broker.remote.signed_request", return_value=FakeResponse(200, bad)):
            with self.assertRaises(connector.ConnectorError):
                connector.decode(self.heater, self.snapshot())
