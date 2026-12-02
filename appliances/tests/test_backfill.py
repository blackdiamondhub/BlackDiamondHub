import json
from datetime import datetime
from unittest import mock

from bdh_sdk import appliances as ap
from django.core.management import call_command
from django.test import TestCase

from appliance_history import store
from appliance_history.models import BACKFILL, LIVE, Agg15m, Event, Obs, Series
from appliances import backfill

from .base import GOOD_VALUES, appliance, approved_mapping, connector_install
from .test_connector import FakeResponse

T0 = 1_764_000_000 - 1_764_000_000 % 3600  # an hour boundary: the recorder starts here
LIVE_AT = T0 + 7200  # the first live observation
UPPER = "sensor.econet_hpwh_upper_tank_temperature"
HOUR = 3600


def _epoch(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


class StatefulConnector:
    """Decodes upper_temp; keeps the previous temperature per appliance key and emits a draw on a 5° drop."""

    def __init__(self):
        self.keys, self.prev = [], {}

    def __call__(self, install, method, path, payload=None, timeout=None, **_kw):
        key = payload["appliance"]["key"]
        self.keys.append(key)
        upper = ap.Snapshot.from_dict(payload["snapshot"]).states["upper_temp"]
        temp = float(upper.state)
        events = []
        if key in self.prev and self.prev[key] - temp >= 5:
            events.append(ap.Event("draw", upper.observed_at, {"drop": self.prev[key] - temp}))
        self.prev[key] = temp
        decoded = ap.Decoded(values={**GOOD_VALUES, "upper_tank_temp": temp}, events=tuple(events),
                             observed_at=upper.observed_at)
        return FakeResponse(200, json.loads(json.dumps(decoded.to_dict())))


class FakeHA:
    """HA's websocket: recorder rows from T0, hourly statistics for the 3 hours before it (and one after)."""

    history = [(T0, "50.0"), (T0 + 60, "51.0"), (T0 + HOUR, "40.0")]
    stat_hours = [T0 - 3 * HOUR, T0 - 2 * HOUR, T0 - HOUR, T0]

    def __call__(self, message, instance=None):
        kind = message["type"]
        if kind == "history/history_during_period":
            lo, hi = _epoch(message["start_time"]), _epoch(message["end_time"])
            rows = [{"s": s, "a": {"unit_of_measurement": "°C"}, "lu": t} for t, s in self.history if lo <= t < hi]
            return [{UPPER: rows} if rows else {}]
        if kind == "recorder/get_statistics_metadata":
            return [[{"statistic_id": UPPER, "has_mean": True, "statistics_unit_of_measurement": "°C"},
                     {"statistic_id": "sensor.econet_hpwh_energy", "has_mean": False}]]
        if kind == "recorder/statistics_during_period":
            lo, hi = _epoch(message["start_time"]), _epoch(message["end_time"])
            if message["period"] == "month":
                return [{UPPER: [{"start": self.stat_hours[0] * 1000, "mean": 45.0}]}]
            return [{UPPER: [{"start": h * 1000, "mean": 45.0, "min": 44.0, "max": 46.0}
                             for h in self.stat_hours if lo <= h < hi]}]
        raise AssertionError(kind)


class BackfillTests(TestCase):
    databases = {"default", "history"}

    def setUp(self):
        store.reset()
        self.heater = appliance(connector_install())
        self.mapping = approved_mapping(self.heater, version=3)
        self.connector = StatefulConnector()
        for target, fake in (("broker.remote.signed_request", self.connector),
                             ("appliances.backfill.ha.ws_commands", lambda m, instance=None: FakeHA()(m, instance))):
            patcher = mock.patch(target, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        live = Series.objects.create(appliance_key="heater", sensor="upper_tank_temp", kind="num", unit="°C",
                                     mapping_version=3)
        Obs.objects.create(series=live, observed_at=store._dt(LIVE_AT), value=39.0, num=39.0, source="esphome")

    def tearDown(self):
        store.reset()

    def run_backfill(self):
        return backfill.run(self.heater, now=LIVE_AT + 600)

    def upper_obs(self):
        return list(Obs.objects.filter(series__sensor="upper_tank_temp", provenance=BACKFILL)
                    .order_by("observed_at").values_list("observed_at", "value"))

    def test_recorder_is_replayed_up_to_live_data_with_heartbeats_and_events(self):
        summary = self.run_backfill()
        rows = [(t.timestamp() - T0, v) for t, v in self.upper_obs()]
        heartbeats = lambda since, until, v: [(t, v) for t in range(since + 300, until, 300)]  # noqa: E731
        self.assertEqual(rows, [(0, 50.0), (60, 51.0), *heartbeats(60, HOUR, 51.0),
                                (HOUR, 40.0), *heartbeats(HOUR, 7200, 40.0)])
        self.assertEqual(list(Event.objects.values_list("kind", "observed_at", "provenance")),
                         [("draw", store._dt(T0 + HOUR), BACKFILL)])
        self.assertEqual(summary["history_from"], store._dt(T0))
        self.assertEqual(Obs.objects.filter(provenance=LIVE).count(), 1)
        self.assertTrue(Agg15m.objects.filter(series__sensor="upper_tank_temp", bucket=store._dt(T0 + HOUR),
                                              low_res=False, mean=40.0).exists())

    def test_replays_never_touch_the_live_connector_state(self):
        self.run_backfill()
        self.assertTrue(self.connector.keys)
        self.assertNotIn("heater", self.connector.keys)

    def test_statistics_fill_hours_before_the_recorder_only_for_sensors_that_follow_a_role(self):
        self.run_backfill()
        rows = list(Agg15m.objects.filter(low_res=True).order_by("bucket")
                    .values_list("series__sensor", "bucket", "mean", "min", "max", "coverage"))
        self.assertEqual(rows, [("upper_tank_temp", store._dt(h), 45.0, 44.0, 46.0, HOUR)
                                for h in FakeHA.stat_hours[:3]])

    def test_running_again_adds_nothing(self):
        self.run_backfill()
        counts = (Obs.objects.count(), Event.objects.count(), Agg15m.objects.count(), Series.objects.count())
        store.reset()
        call_command("appliance_backfill", "heater", stdout=mock.MagicMock())
        self.assertEqual((Obs.objects.count(), Event.objects.count(), Agg15m.objects.count(),
                          Series.objects.count()), counts)

    def test_an_unapproved_mapping_is_refused(self):
        self.mapping.approved_at = None
        self.mapping.save()
        self.heater.refresh_from_db()
        with self.assertRaises(backfill.BackfillError):
            self.run_backfill()
