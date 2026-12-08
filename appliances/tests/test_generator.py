"""generator/1 on the hub, driven through the broker ops a connector uses (bdh-connector-generac plan §7.6).

A headless connector registers the generator, an admin connects it, and the connector pushes reports and
signals (``appliances.report`` / ``appliances.signal``) with no mapping. The rules then run on a fake clock
(``rules.evaluate(appliance, now)``), replaying the timelines the connector produces: healthy 5-minute
polling, a restart, a gap near the push-freshness boundary, and a sustained vendor-cloud failure.
"""
import json
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest import mock

from bdh_sdk import appliance_contracts as contracts
from bdh_sdk import appliances as ap
from bdh_sdk.appliance_contracts import NUM, STR, Extension, SensorDef
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from appliances import bindings, connector_ops, registry, rules
from appliances.models import LIVE_STATES, RESOLVED, ApplianceProposal, CurrentValue, Delivery, Incident
from broker.models import AuditEntry
from broker.tests.base import auth, make_install, manifest, reset_broker

from .base import limiter_on_clock, signal

GENERATOR = "generator/1"
EXT_ID = "generac.generator/1"
GENERAC = Extension(EXT_ID, "Generac generator", extends=GENERATOR, owner="generac", sensors={
    "generac_protection_hours": SensorDef(NUM, "h"),
    "generac_status_text": SensorDef(STR),
    "generac_alarm_label": SensorDef(STR),
    "generac_exercise_set_minutes": SensorDef(NUM, "min"),
    "generac_link": SensorDef(STR),
    "generac_subscription": SensorDef(STR),
})

POLL = 300  # the connector's details cadence (s)
DAY = 86400


def _dt(epoch):
    return datetime.fromtimestamp(epoch, tz=dt_timezone.utc)


def generac_manifest(extensions=(GENERAC,)):
    exts = [{"contract": e.to_dict(), "schema_digest": contracts.schema_digest(e)} for e in extensions]
    return manifest(id="generac", name="Generac", kind="connector",
                    appliance_types=[GENERATOR] + [e["contract"]["id"] for e in exts], tiles=[], hooks=[],
                    settings=[], settings_pages=[], permissions=["appliances.report", "appliances.register"],
                    extensions=exts)


def ready(last_seen, **more):
    """A details read of a generator standing by, as the connector reports it."""
    return {"online": True, "state": "ready", "running": False, "utility_lost": None, "battery_v": 12.7,
            "run_hours": 77.0, "last_seen_at": last_seen, "maintenance_due": False, "fault_codes": [], **more}


class GeneratorBase(TestCase):
    """The generac connector (in-process here: admitted as it is) with its generator connected."""

    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        # The clock the rules run on, and the broker's rate limiter too (production budgets): a 48 h replay
        # is 48 h to the limiter, however fast the machine runs it.
        self.t0 = timezone.now().timestamp() + 60
        self.clock = self.t0
        limiter_on_clock(self, lambda: self.clock)
        self.install = make_install("generac", manifest=generac_manifest())
        registry.record("generac", "", self.install.manifest)
        self.admin = get_user_model().objects.create_user("stefan", is_staff=True)
        got = self.ok("appliances.register", {"local_id": "100001", "type": GENERATOR, "name": "Generator",
                                              "identity": {"brand": "Generac", "model": "TEST-MODEL-1"}})
        self.assertEqual(got, {"status": "proposed"})
        proposal = ApplianceProposal.objects.get(local_id="100001")
        self.gen = connector_ops.connect(proposal.pk, self.admin)
        self.key = self.gen.key
        # The evaluation each report or signal triggers (apply → rules.evaluate, which reads the real time)
        # runs at that clock too, as it would on the hub at that moment.
        real = rules.evaluate
        self._evaluate = real
        patcher = mock.patch.object(rules, "evaluate",
                                    side_effect=lambda a, now=None: real(a, now or _dt(self.clock)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, op, payload):
        return self.client.post(f"/_broker/rpc/{op}", json.dumps(payload), content_type="application/json",
                                SERVER_PORT="8099", HTTP_AUTHORIZATION=auth(self.install))

    def ok(self, op, payload):
        resp = self.call(op, payload)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["result"]

    def report(self, at, values):
        self.clock = at
        self.ok("appliances.report", {"key": self.key, "values": values, "observed_at": at})

    def send(self, sig, at=None):
        self.clock = at if at is not None else self.clock
        self.ok("appliances.signal", {"key": self.key, "signal": sig})

    def evaluate(self, at):
        self.clock = at
        self._evaluate(self.gen, _dt(at))
        self.gen.refresh_from_db()
        return self.gen.verdict

    def stale(self):
        return Incident.objects.filter(appliance=self.gen, family=ap.STALE)


class RegistrationTests(GeneratorBase):
    """register → admin Connect → the admitted generac.generator/1 extension's reports."""

    def test_connected_under_the_extension(self):
        self.assertEqual((self.gen.type, self.gen.source_app, self.gen.local_id),
                         (GENERATOR, "generac", "100001"))
        self.assertEqual(bindings.active(self.gen).contract, EXT_ID)
        self.assertIsNotNone(self.gen.approved_at)
        self.assertEqual(self.ok("appliances.register", {"local_id": "100001", "type": GENERATOR,
                                                         "name": "Generator"}),
                         {"status": "connected", "key": self.key})
        self.assertEqual(AuditEntry.objects.filter(op="appliances.register").count(), 1)

    def test_the_effective_contract_is_the_base_plus_the_extension(self):
        sensors = registry.sensors(self.gen)
        self.assertLessEqual(set(contracts.BASE[GENERATOR].sensors), set(sensors))
        self.assertLessEqual(set(GENERAC.sensors), set(sensors))
        self.assertEqual(sensors["battery_v"].unit, "V")
        self.assertEqual(sensors["generac_protection_hours"].unit, "h")
        self.assertEqual(contracts.BASE[GENERATOR].controls, {})  # monitor-only

    def test_a_report_with_extension_fields_is_accepted(self):
        self.report(self.t0, ready(self.t0 - 3600, generac_link="eth", generac_protection_hours=1200.5,
                                   generac_status_text="Ready to run", generac_subscription="active"))
        got = dict(CurrentValue.objects.filter(appliance=self.gen).values_list("sensor", "value"))
        self.assertEqual((got["generac_link"], got["battery_v"], got["state"]), ("eth", 12.7, "ready"))

    def test_unknown_or_mistyped_fields_are_refused(self):
        for values in ({"generac_fuel_pct": 50}, {"petkit_desiccant_days": 3}, {"battery_v": "low"},
                       {"generac_link": 3}, {"exercise_minutes": "15"}, {"fault_codes": "E1"}):
            with self.subTest(values=values):
                self.assertEqual(self.call("appliances.report", {"key": self.key, "values": values}).status_code,
                                 400)
        self.assertFalse(CurrentValue.objects.exists())

    def test_a_type_the_manifest_does_not_list_is_refused(self):
        got = self.ok("appliances.register", {"local_id": "x", "type": "heat_pump/1", "name": "Heat pump"})
        self.assertEqual(got, {"status": "refused", "reason": "unknown_type"})


class ContractVerdictTests(GeneratorBase):
    """Null means unknown: only a reading with a value is judged; a null running is never a reading."""

    def test_only_online_and_state_is_no_readings(self):
        nulls = {s: None for s in contracts.BASE[GENERATOR].sensors if s not in ("online", "state")}
        self.report(self.t0, {"online": True, "state": "ready", **nulls})
        self.assertEqual(self.evaluate(self.t0), ap.UNKNOWN)
        self.assertEqual(self.gen.headline, rules.NO_READINGS)
        self.assertFalse(Incident.objects.exists())
        self.assertFalse(Delivery.objects.exists())

    def test_a_null_running_does_not_count(self):
        self.report(self.t0, {"online": True, "state": "unknown", "running": None, "fault_codes": [],
                              "utility_lost": None, "exercise_result": "pending", "maintenance_due": False})
        self.assertEqual(self.evaluate(self.t0), ap.UNKNOWN)
        self.assertEqual(self.gen.headline, rules.NO_READINGS)

    def test_a_reading_is_judged(self):
        self.report(self.t0, ready(self.t0 - 3600))
        self.assertEqual(self.evaluate(self.t0), ap.GOOD)
        self.assertEqual(self.gen.headline, "Working normally.")

    def test_omitted_fields_keep_their_last_value(self):
        self.report(self.t0, ready(self.t0 - 3600))
        self.report(self.t0 + POLL, {"online": True, "state": "ready"})
        self.assertEqual(CurrentValue.objects.get(appliance=self.gen, sensor="battery_v").value, 12.7)

    def test_maintenance_names_the_generator(self):
        self.report(self.t0, ready(self.t0 - 3600, maintenance_due=True))
        self.send(signal("maintenance_due", "maintenance", ap.MAINTENANCE, text="Routine maintenance is due"))
        self.assertEqual(self.evaluate(self.t0), ap.GOOD)
        self.assertIn("The generator is working normally.", self.gen.headline)


class FreshnessTimelineTests(GeneratorBase):
    """Push freshness (rules.PUSH_FRESHNESS, 600 s) against the connector's polling timelines [R4]."""

    def test_the_replay_runs_the_real_limiter_on_the_fake_clock(self):
        """Guard for every timeline here: the broker limiter is live, at production budgets, on self.clock.

        So no timeline can pass or fail with CPU speed: a 429 here means the connector's cadence would
        really be throttled on a hub.
        """
        from broker import ratelimit

        self.assertEqual(ratelimit.DEFAULT, (20.0, 60.0))  # production budgets, not loosened
        self.assertNotIn("appliances.report", ratelimit.SLOW)
        self.assertNotIn("allow", vars(ratelimit.limiter))  # not stubbed out
        self.clock = self.t0 + 1000
        self.assertEqual(ratelimit.time.monotonic(), self.clock)
        ratelimit.limiter.reset()
        burst = int(ratelimit.DEFAULT[1])
        for _ in range(burst):  # all at one fake instant: however long they take for real, no refill
            self.assertEqual(self.call("appliances.report", {"key": self.key, "values": {"online": True},
                                                              "observed_at": self.clock}).status_code, 200)
        resp = self.call("appliances.report", {"key": self.key, "values": {"online": True}, "observed_at": self.clock})
        self.assertEqual((resp.status_code, resp.json()["error"]["code"]), (429, "rate_limited"))
        self.assertEqual(resp.json()["error"]["retry_after"], round(1 / ratelimit.DEFAULT[0], 3))
        self.clock += 1  # the fake clock, not the real one, refills the bucket
        self.report(self.clock, {"online": True})

    def test_healthy_polling_with_a_daily_check_in_is_never_stale(self):
        # The generator checks in with the vendor once a day (lastSeen); the connector reports every 5 min.
        t, end = self.t0, self.t0 + 2 * DAY
        while t <= end:
            last_seen = self.t0 - 3600 + ((t - self.t0) // DAY) * DAY
            self.report(t, ready(last_seen))
            self.evaluate(t)
            self.evaluate(t + POLL - 1)  # just before the next report
            t += POLL
        self.assertFalse(self.stale().exists())
        self.assertFalse(Delivery.objects.exists())
        self.assertEqual(self.gen.verdict, ap.GOOD)

    def _gap(self, gap):
        """Healthy for an hour, then no report for ``gap`` s, then healthy again; the rules run every minute."""
        t = self.t0
        for _ in range(12):
            self.report(t, ready(self.t0 - 3600))
            self.evaluate(t)
            t += POLL
        last = t - POLL
        for m in range(1, gap // 60 + 1):
            self.evaluate(last + m * 60)
        resume = last + gap
        self.report(resume, ready(self.t0 - 3600))
        self.evaluate(resume)
        return resume

    def test_a_restart_with_a_short_gap_is_not_stale(self):
        # A restart: the last report, ~60 s down, then the first report a full poll later.
        self._gap(POLL + 60)
        self.assertFalse(self.stale().exists())
        self.assertFalse(Delivery.objects.exists())

    def test_a_gap_just_inside_the_boundary_is_not_stale(self):
        self._gap(9 * 60)
        self.assertFalse(self.stale().exists())

    def test_a_sustained_cloud_failure_is_one_check_then_resolves(self):
        # 20 min without a good read: a vendor outage, or a 429 whose Retry-After is 20 min.
        resume = self._gap(20 * 60)
        inc = self.stale().get()
        self.assertEqual(inc.severity, ap.CHECK)
        self.assertEqual(Delivery.objects.filter(incident=inc).count(), 1)  # one push, not one per minute
        self.assertEqual(self.gen.verdict, ap.GOOD)
        t = resume
        while t <= resume + rules.CLEAR_AFTER.total_seconds() + POLL:
            t += POLL
            self.report(t, ready(self.t0 - 3600))
            self.evaluate(t)
        inc.refresh_from_db()
        self.assertEqual(inc.state, RESOLVED)
        self.assertEqual(Delivery.objects.filter(incident=inc).count(), 1)  # a clear sends nothing

    def test_stale_opens_once_the_boundary_is_passed(self):
        self.report(self.t0, ready(self.t0 - 3600))
        self.evaluate(self.t0 + rules.PUSH_FRESHNESS)
        self.assertFalse(self.stale().exists())
        self.evaluate(self.t0 + rules.PUSH_FRESHNESS + 1)
        self.assertTrue(self.stale().exists())
        self.assertEqual(self.gen.verdict, ap.UNKNOWN)


class FamilyTests(GeneratorBase):
    """The connector's families: a sign-in failure stays visible next to the device link [R5]."""

    def setUp(self):
        super().setUp()
        self.report(self.t0, ready(self.t0 - 3 * DAY, online=False, state="offline"))

    def live(self):
        return {i.family: i for i in Incident.objects.filter(appliance=self.gen, state__in=LIVE_STATES)}

    def test_device_link_and_login_expired_are_both_visible(self):
        self.send(signal("not_heard", "device_link", ap.PROBLEM, text="Generator hasn't checked in."))
        self.send(signal("login_expired", rules.LOGIN_EXPIRED, ap.PROBLEM, text="Can't sign in to Mobile Link."))
        self.evaluate(self.t0)
        live = self.live()
        self.assertEqual(set(live), {"device_link", rules.LOGIN_EXPIRED})
        self.assertFalse(any(i.hidden for i in live.values()))
        self.assertEqual(live[rules.LOGIN_EXPIRED].severity, ap.CHECK)  # the hub fixes its loudness
        self.assertEqual(self.gen.verdict, ap.PROBLEM)

    def test_negative_control_an_offline_family_would_hide_the_sign_in_failure(self):
        """Why the connector uses device_link: a connector-raised offline hides every other family."""
        self.send(signal("not_heard", ap.OFFLINE, ap.PROBLEM))
        self.send(signal("login_expired", rules.LOGIN_EXPIRED, ap.CHECK))
        self.evaluate(self.t0)
        self.assertTrue(self.live()[rules.LOGIN_EXPIRED].hidden)


class UrgentTests(GeneratorBase):
    """Not ready to run is urgent: pushed at once, never held for the night [S-ready]."""

    def setUp(self):
        super().setUp()
        from appliances import outbox

        self.outbox = outbox
        for name, value in (("site_tz", dt_timezone.utc), ("night_window", (22 * 60, 7 * 60))):
            patcher = mock.patch.object(outbox, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        night = _dt(self.t0).replace(hour=23, minute=0, second=0, microsecond=0)
        if night.timestamp() < self.t0:
            night += timedelta(days=1)
        self.night = night.timestamp()

    def test_fault_switched_off_and_outage_not_running_are_urgent_at_night(self):
        for code, family in (("fault", ap.VENDOR_ALARM), ("switched_off", "readiness"),
                             ("outage_not_running", "readiness")):
            with self.subTest(code=code):
                Incident.objects.all().delete()
                Delivery.objects.all().delete()
                self.report(self.night, ready(self.night - 3600, state="fault", fault_codes=["1501"]))
                self.send(signal(code, family, ap.CRITICAL, text="Generator can't run."))
                self.evaluate(self.night)
                inc = Incident.objects.get(appliance=self.gen, family=family)
                self.assertEqual(inc.severity, ap.CRITICAL)
                d = Delivery.objects.get(incident=inc)
                self.assertEqual(d.priority, "urgent")
                sender = mock.Mock(return_value=(True, "HTTP 200"))
                self.assertEqual(self.outbox.run_due(_dt(self.night), sender), 1)  # not held: sent at 23:00
                self.assertEqual(sender.call_args[0][2], "urgent")
                self.assertEqual(self.gen.verdict, ap.verdict_for(ap.CRITICAL))
                self.send(signal(code, family, ap.CRITICAL, active=False))

    def test_a_warning_problem_is_held_until_morning(self):
        self.report(self.night, ready(self.night - 3600, state="warning"))
        self.send(signal("warning", ap.VENDOR_ALARM, ap.PROBLEM, text="Generator reports a warning."))
        self.evaluate(self.night)
        sender = mock.Mock(return_value=(True, "HTTP 200"))
        self.assertEqual(self.outbox.run_due(_dt(self.night), sender), 0)
        sender.assert_not_called()
        d = Delivery.objects.get()
        self.assertEqual((d.priority, d.status), ("high", "pending"))
        morning = _dt(self.night) + timedelta(hours=8)  # 07:00 site time (UTC here) the next day
        self.assertEqual(d.due_at, morning)
        self.assertEqual(self.outbox.run_due(morning - timedelta(seconds=1), sender), 0)
        sender.assert_not_called()
        self.assertEqual(self.outbox.run_due(morning, sender), 1)  # released at exactly 07:00
        self.assertEqual(sender.call_args[0][2], "high")
