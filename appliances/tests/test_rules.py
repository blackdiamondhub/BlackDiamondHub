import json
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from bdh_sdk import appliances as ap
from appliances import apply, rules
from appliances.models import CANCELLED, DELIVERED, OPEN, RESOLVED, Delivery, Incident

from .base import GOOD_VALUES, Mapping, appliance, approved_mapping, connector_install, signal


def _dt(epoch):
    return datetime.fromtimestamp(epoch, tz=dt_timezone.utc)


def push(heater, *signals, values=None, now=None):
    decoded = ap.Decoded(values=values or {}, signals=tuple(ap.Signal.from_dict(s) for s in signals))
    apply.apply(heater, decoded, "esphome", evaluate=False)
    return rules.evaluate(heater, now)


class RulesTests(TestCase):
    def setUp(self):
        self.install = connector_install()
        self.heater = appliance(self.install)

    def test_not_set_up_is_unknown_without_incidents(self):
        self.assertEqual(rules.evaluate(self.heater), ap.UNKNOWN)
        self.heater.refresh_from_db()
        self.assertIn("Not set up yet", self.heater.headline)
        self.assertFalse(Incident.objects.exists())

    def test_fresh_mapping_is_good(self):
        approved_mapping(self.heater)
        self.assertEqual(push(self.heater, values=GOOD_VALUES), ap.GOOD)
        self.heater.refresh_from_db()
        self.assertEqual(self.heater.headline, "Working normally.")

    def test_stale_is_unknown_with_a_check_incident(self):
        old = (timezone.now() - timedelta(hours=1)).timestamp()
        approved_mapping(self.heater, approved_at=timezone.now() - timedelta(hours=2), alive_at=old,
                         role_seen={"upper_temp": {"at": old, "ok": True}})
        self.assertEqual(rules.evaluate(self.heater), ap.UNKNOWN)
        inc = Incident.objects.get(family=ap.STALE)
        self.assertEqual(inc.severity, ap.CHECK)
        self.heater.refresh_from_db()
        self.assertEqual(self.heater.headline, f"No fresh readings since {rules.local_when(_dt(old))}.")
        self.assertEqual(inc.text, "Not heard from: upper temp.")
        self.assertTrue(Delivery.objects.filter(incident=inc).exists())

    def test_stale_since_is_when_the_stream_was_last_alive_not_the_last_change(self):
        # A constant value last changed long ago; the stream that vouched for it died 2 h ago.
        now = timezone.now()
        changed, alive = (now - timedelta(days=3)).timestamp(), (now - timedelta(hours=2)).timestamp()
        approved_mapping(self.heater, approved_at=now - timedelta(days=5), alive_at=alive,
                         role_seen={"upper_temp": {"at": changed, "ok": True}})
        rules.evaluate(self.heater, now)
        self.heater.refresh_from_db()
        self.assertEqual(self.heater.headline, f"No fresh readings since {rules.local_when(_dt(alive), now)}.")

    def test_constant_value_is_current_while_the_stream_is_alive(self):
        now = timezone.now()
        m = approved_mapping(self.heater, approved_at=now - timedelta(days=5), alive_at=now.timestamp() - 5,
                         role_seen={"upper_temp": {"at": (now - timedelta(days=3)).timestamp(), "ok": True}})
        self.assertEqual(rules.stale_roles(m, now.timestamp()), [])

    def test_empty_role_seen_from_a_restart_would_be_stale(self):
        # Why the worker must never save an empty role_seen: alive_at alone doesn't vouch for a role.
        now = timezone.now()
        m = approved_mapping(self.heater, approved_at=now - timedelta(days=5), alive_at=now.timestamp(), role_seen={})
        self.assertEqual([r for r, _ in rules.stale_roles(m, now.timestamp())], ["upper_temp"])

    def test_local_when_adds_the_day_when_not_today(self):
        tz = dt_timezone(timedelta(hours=-7))
        now = datetime(2025, 12, 3, 13, 0, tzinfo=tz)
        with mock.patch("bdh_sdk.location.tzinfo", return_value=tz):
            self.assertEqual(rules.local_when(now - timedelta(hours=1), now), "12:00")
            self.assertEqual(rules.local_when(now - timedelta(days=1), now), "yesterday 13:00")
            self.assertEqual(rules.local_when(now - timedelta(days=2), now), "Mon Dec 1, 13:00")
            self.assertEqual(rules.local_when(datetime(2025, 12, 3, 19, 30, tzinfo=dt_timezone.utc), now),
                             "12:30")

    def test_offline_turns_into_a_problem_after_two_hours(self):
        approved_mapping(self.heater, source="", source_down_since=timezone.now() - timedelta(minutes=5))
        self.assertEqual(rules.evaluate(self.heater), ap.UNKNOWN)
        self.assertEqual(Incident.objects.get(family=ap.OFFLINE).severity, ap.CHECK)
        self.assertEqual(rules.evaluate(self.heater, timezone.now() + timedelta(hours=2)), ap.PROBLEM)
        inc = Incident.objects.get(family=ap.OFFLINE)
        self.assertEqual(inc.severity, ap.PROBLEM)
        self.assertEqual(sorted(d.reason for d in inc.deliveries.all()), ["open", "worse"])

    def test_maintenance_stays_good_and_doesnt_push(self):
        approved_mapping(self.heater)
        howto = {"title": "Clean the air filter", "steps": ["Open the top cover.", "Rinse the filter."],
                 "url": "https://example.com/filter"}
        verdict = push(self.heater, signal("filter", ap.MAINTENANCE, ap.MAINTENANCE, text="Clean the air filter",
                                           howto=howto), values=GOOD_VALUES)
        self.assertEqual(verdict, ap.GOOD)
        self.heater.refresh_from_db()
        self.assertEqual(self.heater.headline,
                         "Routine maintenance: clean the air filter. The heater is working normally.")
        inc = Incident.objects.get(family=ap.MAINTENANCE)
        self.assertEqual(inc.howto["title"], "Clean the air filter")
        self.assertFalse(Delivery.objects.exists())

    def test_root_cause_hides_what_it_explains(self):
        approved_mapping(self.heater)
        verdict = push(self.heater,
                       signal("T132", ap.VENDOR_ALARM, ap.PROBLEM, text="The heat pump has a fault (T132).",
                              explains=[ap.NOT_HEATING]),
                       signal("slow", ap.NOT_HEATING, ap.CHECK, text="Water isn't heating."), values=GOOD_VALUES)
        self.assertEqual(verdict, ap.PROBLEM)
        self.heater.refresh_from_db()
        self.assertIn("T132", self.heater.headline)
        hidden = Incident.objects.get(family=ap.NOT_HEATING)
        self.assertTrue(hidden.hidden)
        self.assertEqual(hidden.hidden_by, ap.VENDOR_ALARM)
        self.assertFalse(hidden.deliveries.exists())
        root = Incident.objects.get(family=ap.VENDOR_ALARM)
        self.assertEqual(root.deliveries.count(), 1)
        self.assertTrue(any(e["what"] == "absorbed" and e["family"] == ap.NOT_HEATING for e in root.evidence))

    def test_severity_increase_reopens_with_a_new_delivery(self):
        from appliances import outbox

        approved_mapping(self.heater)
        push(self.heater, signal("A1", ap.VENDOR_ALARM, ap.CHECK))
        inc = Incident.objects.get(family=ap.VENDOR_ALARM)
        outbox.acknowledge(inc)
        self.assertEqual(inc.deliveries.get().status, CANCELLED)
        push(self.heater, signal("A1", ap.VENDOR_ALARM, ap.PROBLEM))
        inc.refresh_from_db()
        self.assertEqual((inc.state, inc.severity), (OPEN, ap.PROBLEM))
        latest = inc.deliveries.order_by("-seq").first()
        self.assertEqual((latest.seq, latest.reason), (2, "worse"))
        self.assertEqual(Incident.objects.filter(family=ap.VENDOR_ALARM).count(), 1)

    def test_clears_only_after_thirty_minutes(self):
        now = timezone.now()
        push(self.heater, signal("A1", ap.VENDOR_ALARM, ap.CHECK), now=now)
        push(self.heater, signal("A1", ap.VENDOR_ALARM, ap.CHECK, active=False), now=now)
        inc = Incident.objects.get(family=ap.VENDOR_ALARM)
        self.assertEqual(inc.state, OPEN)
        self.assertIsNotNone(inc.clear_since)
        rules.evaluate(self.heater, now + timedelta(minutes=29))
        inc.refresh_from_db()
        self.assertEqual(inc.state, OPEN)
        # Back within the window: the same incident carries on.
        push(self.heater, signal("A1", ap.VENDOR_ALARM, ap.CHECK), now=now + timedelta(minutes=29))
        push(self.heater, signal("A1", ap.VENDOR_ALARM, ap.CHECK, active=False), now=now + timedelta(minutes=30))
        rules.evaluate(self.heater, now + timedelta(minutes=59))
        inc.refresh_from_db()
        self.assertEqual(inc.state, OPEN)
        rules.evaluate(self.heater, now + timedelta(minutes=61))
        inc.refresh_from_db()
        self.assertEqual(inc.state, RESOLVED)
        self.assertEqual(Incident.objects.filter(family=ap.VENDOR_ALARM).count(), 1)

    def test_offline_together_on_one_network_groups_under_a_parent(self):
        now = timezone.now()
        other = appliance(self.install, key="heater-2", name="Second heater")
        approved_mapping(self.heater, host="192.0.2.28", source_down_since=now)
        approved_mapping(other, host="192.0.2.29", source_down_since=now)
        rules.evaluate(self.heater, now)
        rules.evaluate(other, now + timedelta(seconds=30))
        parent = Incident.objects.get(appliance__isnull=True)
        self.assertEqual(parent.children.count(), 2)
        self.assertEqual(Delivery.objects.filter(incident__appliance__isnull=False, status="pending").count(), 0)
        self.assertEqual(parent.deliveries.count(), 1)

    def test_offline_apart_doesnt_group(self):
        now = timezone.now()
        other = appliance(self.install, key="heater-2", name="Second heater")
        approved_mapping(self.heater, host="192.0.2.28", ha_instance="", source_down_since=now)
        approved_mapping(other, host="10.0.0.5", ha_instance="", source_down_since=now)
        rules.evaluate(self.heater, now)
        rules.evaluate(other, now)
        self.assertFalse(Incident.objects.filter(appliance__isnull=True).exists())


class OutboxTests(TestCase):
    def setUp(self):
        from appliances import outbox

        self.outbox = outbox
        self.install = connector_install()
        self.heater = appliance(self.install)
        patcher = mock.patch.object(outbox, "site_tz", return_value=dt_timezone.utc)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(outbox, "night_window", return_value=(22 * 60, 7 * 60))
        patcher.start()
        self.addCleanup(patcher.stop)

    def incident(self, severity=ap.PROBLEM, family=ap.VENDOR_ALARM, now=None):
        return Incident.objects.create(appliance=self.heater, family=family, severity=severity, headline="Fault.",
                                       opened_at=now or timezone.now())

    def at(self, hour, minute=0):
        return timezone.now().replace(hour=hour, minute=minute, second=0, microsecond=0)

    def test_night_holds_problems_until_morning(self):
        night = self.at(23)
        inc = self.incident()
        d = self.outbox.on_open(inc, night)
        sender = mock.Mock(return_value=(True, "HTTP 200"))
        self.assertEqual(self.outbox.run_due(night, sender), 0)
        sender.assert_not_called()
        d.refresh_from_db()
        self.assertEqual(d.status, "pending")
        self.assertEqual(d.due_at.hour, 7)
        self.assertEqual(d.due_at.date(), (night + timedelta(days=1)).date())

    def test_night_never_holds_critical(self):
        night = self.at(23)
        self.outbox.on_open(self.incident(ap.CRITICAL), night)
        sender = mock.Mock(return_value=(True, "HTTP 200"))
        self.assertEqual(self.outbox.run_due(night, sender), 1)
        self.assertEqual(sender.call_args[0][2], "urgent")

    def test_not_delivered_until_ntfy_says_2xx(self):
        noon = self.at(12)
        d = self.outbox.on_open(self.incident(), noon)
        self.outbox.run_due(noon, mock.Mock(return_value=(False, "HTTP 500")))
        d.refresh_from_db()
        self.assertEqual((d.status, d.attempts, d.last_error), ("pending", 1, "HTTP 500"))
        self.assertGreater(d.due_at, noon)
        self.outbox.run_due(d.due_at, mock.Mock(return_value=(True, "HTTP 200")))
        d.refresh_from_db()
        self.assertEqual((d.status, d.attempts), (DELIVERED, 2))

    def test_gives_up_after_bounded_retries(self):
        noon = self.at(12)
        d = self.outbox.on_open(self.incident(ap.CRITICAL), noon)
        fail = mock.Mock(return_value=(False, "no_topic"))
        for _ in range(self.outbox.MAX_ATTEMPTS):
            d.refresh_from_db()
            self.outbox.run_due(d.due_at, fail)
        d.refresh_from_db()
        self.assertEqual(d.status, "failed")

    def test_reminds_unacknowledged_problems_daily(self):
        noon = self.at(12)
        inc = self.incident()
        self.outbox.on_open(inc, noon)
        self.outbox.run_due(noon, mock.Mock(return_value=(True, "HTTP 200")))
        self.outbox.reminders(noon + timedelta(hours=23))
        self.assertEqual(inc.deliveries.count(), 1)
        self.outbox.reminders(noon + timedelta(hours=24))
        self.assertEqual(inc.deliveries.order_by("-seq").first().reason, "reminder")
        self.outbox.acknowledge(inc)
        self.assertEqual(inc.deliveries.filter(status="pending").count(), 0)
        self.outbox.reminders(noon + timedelta(hours=72))
        self.assertEqual(inc.deliveries.exclude(status=CANCELLED).count(), 1)

    def test_weekly_summary_once_on_sunday_evening(self):
        self.heater.verdict = ap.GOOD
        self.heater.save()
        sunday = self.at(18, 30)
        sunday -= timedelta(days=(sunday.weekday() - 6) % 7)
        self.assertIsNone(self.outbox.weekly_summary(sunday - timedelta(hours=1)))
        d = self.outbox.weekly_summary(sunday)
        self.assertEqual(d.message, "All 1 appliance good.")
        self.assertIsNone(self.outbox.weekly_summary(sunday + timedelta(hours=2)))

    def test_no_summary_without_appliances(self):
        self.heater.delete()
        sunday = self.at(19)
        sunday -= timedelta(days=(sunday.weekday() - 6) % 7)
        self.assertIsNone(self.outbox.weekly_summary(sunday))


class PhoneDeliverTests(TestCase):
    def test_only_2xx_counts(self):
        from hub_settings import phone

        with mock.patch.object(phone, "_topic", return_value="t0p1c"), \
                mock.patch.object(phone.requests, "post") as post:
            post.return_value.status_code = 502
            self.assertEqual(phone.deliver("T", "M"), (False, "HTTP 502"))
            post.return_value.status_code = 200
            self.assertEqual(phone.deliver("T", "M"), (True, "HTTP 200"))
        with mock.patch.object(phone, "_topic", return_value=None):
            self.assertEqual(phone.deliver("T", "M"), (False, "no_topic"))


# For each kind: every sensor that isn't a reading, set as decoders send them with no reading in hand (a
# computed link flag, a setting, an "unknown" default, an empty code list), and a few real readings.
KINDS = {
    "water_heater/1": {"not_readings": {"online": False, "mode": "eco", "setpoint": 52.0, "alarm_codes": [],
                                        "mode_setting": "eco", "vacation_on": False},
                       "readings": {"online": True, "hot_water_pct": 80, "upper_tank_temp": 51.0}},
    "heat_pump/1": {"not_readings": {"online": False, "working_mode": "heating", "operation": "unknown",
                                     "setpoint": 45.0, "cop_source": "measured", "defrost_on": False,
                                     "fault_codes": []},
                    "readings": {"online": True, "operation": "heating", "supply_temp": 44.0}},
    "lights/1": {"not_readings": {"online": False},
                 "readings": {"online": True, "on": True, "brightness_pct": 40}},
    "pet_feeder/1": {"not_readings": {"online": False},
                     "readings": {"online": True, "food_low": False, "last_fed_portions": 2}},
    "generator/1": {"not_readings": {"online": False, "state": "unknown", "utility_lost": None,
                                     "exercise_due_at": None, "exercise_started_at": None,
                                     "next_exercise_at": None, "exercise_result": None, "exercise_minutes": None,
                                     "maintenance_due": None, "fault_codes": []},
                    "readings": {"online": True, "state": "ready", "battery_v": 12.7, "run_hours": 77}},
    "laundry/1": {"not_readings": {"online": False, "state": "unknown", "kind": "combo", "fault_codes": []},
                  "readings": {"online": True, "state": "running", "phase": "wash", "remaining_s": 1800}},
}
PAYLOADS = Path(__file__).parent / "decoder_payloads" / "payloads.json"


def _multi_install():
    from broker.tests.base import make_install, manifest

    m = manifest(id="multi", name="Multi", kind="connector", appliance_types=list(KINDS), tiles=[],
                 hooks=[], settings=[], settings_pages=[], permissions=["appliances.report"])
    return make_install("multi", manifest=m)


class ReadingListTests(SimpleTestCase):
    def test_every_sensor_is_a_reading_or_listed_as_not_one(self):
        # A new type, or a new sensor on one, must be classified on purpose before it can count (or not).
        self.assertEqual(set(rules.READINGS), set(ap.TYPES))
        self.assertEqual(set(rules.NOT_READINGS), set(ap.TYPES))
        for type_id, t in ap.TYPES.items():
            with self.subTest(type=type_id):
                self.assertFalse(rules.READINGS[type_id] & rules.NOT_READINGS[type_id])
                self.assertEqual(rules.READINGS[type_id] | rules.NOT_READINGS[type_id], set(t.sensors))
                self.assertEqual(set(KINDS[type_id]["not_readings"]), rules.NOT_READINGS[type_id])

    def test_every_key_the_decoders_emit_is_classified(self):
        payloads = json.loads(PAYLOADS.read_text(encoding="utf-8"))
        for name, case in payloads.items():
            if name.startswith("_"):
                continue
            with self.subTest(case=name):
                keys = set(case["body"]["values"])
                known = rules.READINGS[case["type"]] | rules.NOT_READINGS[case["type"]]
                self.assertLessEqual(keys, known)


class NoReadingVerdictTests(TestCase):
    """Good, Check and Problem are judgements about readings: with no reading to judge by (never had one,
    only sensors that aren't readings, or every reading gone) the verdict is unknown and says why."""

    STATES = ("none", "not_readings_only", "all_deleted")

    def setUp(self):
        self.install = _multi_install()
        self.n = 0

    def make(self, kind, state, alarm):
        from appliances import bindings
        from appliances.models import CurrentValue

        self.n += 1
        a = bindings.create_appliance(f"a{self.n}", self.install, kind, f"Appliance {self.n}")
        approved_mapping(a)
        values = {}
        if state == "not_readings_only":
            values = KINDS[kind]["not_readings"]
        elif state == "all_deleted":
            values = {**KINDS[kind]["not_readings"], **KINDS[kind]["readings"]}
        signals = [signal("E1", ap.VENDOR_ALARM, ap.PROBLEM)] if alarm else []
        push(a, *signals, values=values)
        if state == "all_deleted":
            self.assertEqual(rules.evaluate(a), ap.PROBLEM if alarm else ap.GOOD)  # judged while it had them
            CurrentValue.objects.filter(appliance=a).delete()
        return a

    def test_no_reading_is_never_judged(self):
        for kind in KINDS:
            for state in self.STATES:
                for alarm in (False, True):
                    with self.subTest(kind=kind, state=state, alarm=alarm):
                        a = self.make(kind, state, alarm)
                        verdict = rules.evaluate(a)
                        a.refresh_from_db()
                        self.assertNotIn(verdict, (ap.GOOD, ap.CHECK, ap.PROBLEM))
                        self.assertEqual((a.verdict, a.headline), (ap.UNKNOWN, rules.NO_READINGS))

    def test_a_reading_is_judged(self):
        from appliances import bindings

        for kind in KINDS:
            with self.subTest(kind=kind):
                self.n += 1
                a = bindings.create_appliance(f"g{self.n}", self.install, kind, "Judged")
                approved_mapping(a)
                values = {**KINDS[kind]["not_readings"], **KINDS[kind]["readings"]}
                self.assertEqual(push(a, values=values), ap.GOOD)
                self.assertEqual(push(a, signal("E1", ap.VENDOR_ALARM, ap.PROBLEM), values=values), ap.PROBLEM)

    def test_no_readings_sends_no_push(self):
        for kind in KINDS:
            for state in self.STATES:
                a = self.make(kind, state, alarm=False)
                Delivery.objects.all().delete()
                Incident.objects.all().delete()
                rules.evaluate(a)
                rules.evaluate(a, timezone.now() + timedelta(minutes=5))  # later, still fresh
                self.assertFalse(Incident.objects.filter(appliance=a).exists(), (kind, state))
                self.assertFalse(Delivery.objects.exists(), (kind, state))

    def test_offline_still_comes_first(self):
        a = self.make("water_heater/1", "none", alarm=False)
        Mapping.objects.filter(appliance=a).update(source_down_since=timezone.now() - timedelta(minutes=1))
        rules.evaluate(a)
        a.refresh_from_db()
        self.assertNotEqual(a.headline, rules.NO_READINGS)


class DecoderPayloadTests(TestCase):
    """What the real connector decoders answer for a snapshot with no reading in it (recorded by
    decoder_payloads/make.py at the shas in the file), fed through the hub's own path: connector.decode
    (only the HTTP call is stubbed) -> apply -> rules."""

    def setUp(self):
        self.install = _multi_install()
        self.payloads = json.loads(PAYLOADS.read_text(encoding="utf-8"))

    def run_case(self, name, extra_signals=()):
        from appliances import bindings, connector

        case = self.payloads[name]
        body = json.loads(json.dumps(case["body"]))
        body["signals"] += [dict(s) for s in extra_signals]
        snapshot = ap.Snapshot.from_dict(case["snapshot"])
        a = bindings.create_appliance(name.replace("_", "-"), self.install, case["type"], name)
        approved_mapping(a)
        sent = []

        def answer(install, method, path, payload=None, image=connector.ANY):
            sent.append((method, path, payload))
            return body

        with mock.patch.object(connector, "_call", side_effect=answer):
            decoded = connector.decode(a, snapshot, install=self.install)
        self.assertEqual(sent[0][1], connector.DECODE_PATH)
        self.assertEqual(sent[0][2]["snapshot"], case["snapshot"])
        apply.apply(a, decoded, snapshot.source)
        a.refresh_from_db()
        return a

    def test_rheem_settings_only_is_unknown(self):
        self.assertIs(self.payloads["rheem_settings_only"]["body"]["values"]["online"], False)
        a = self.run_case("rheem_settings_only")
        self.assertEqual((a.verdict, a.headline), (ap.UNKNOWN, rules.NO_READINGS))
        self.assertFalse(Incident.objects.exists())
        self.assertFalse(Delivery.objects.exists())

    def test_arctic_ha_without_fault_inputs_is_unknown(self):
        self.assertEqual(self.payloads["arctic_ha_no_faults"]["body"]["values"]["fault_codes"], [])
        a = self.run_case("arctic_ha_no_faults")
        self.assertEqual((a.verdict, a.headline), (ap.UNKNOWN, rules.NO_READINGS))
        self.assertFalse(Incident.objects.exists())
        self.assertFalse(Delivery.objects.exists())

    def test_a_reported_alarm_still_opens_and_pushes_without_readings(self):
        for name in ("rheem_settings_only", "arctic_ha_no_faults"):
            with self.subTest(case=name):
                a = self.run_case(name, [signal("E9", ap.VENDOR_ALARM, ap.PROBLEM)])
                self.assertEqual((a.verdict, a.headline), (ap.UNKNOWN, rules.NO_READINGS))
                inc = Incident.objects.get(appliance=a, family=ap.VENDOR_ALARM)
                self.assertTrue(Delivery.objects.filter(incident=inc).exists())
