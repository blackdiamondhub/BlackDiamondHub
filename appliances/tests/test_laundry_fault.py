"""Laundry faults are shown but never pushed by the hub (#592 plan §3.3): the SmartHQ connector delivers them
itself through its own phone and speaker settings, so a hub push would be a second, unconfigurable copy.

The mute is narrow: only the ``laundry_fault`` family on a ``laundry/1`` appliance. Another family on a laundry
machine (its STALE, a vendor alarm) and every other appliance's checks still push."""
from datetime import timedelta
from datetime import timezone as dt_timezone
from unittest import mock

from bdh_sdk import appliances as ap
from django.test import TestCase
from django.utils import timezone

from appliances import apply, bindings, outbox, rules
from appliances.models import CANCELLED, PENDING, ActiveSignal, Delivery, Incident
from broker.tests.base import make_install, manifest

from .base import signal

LAUNDRY = "laundry/1"
RUNNING = {"online": True, "state": "running", "phase": "wash", "remaining_s": 1800}
OK = (True, "HTTP 200")


def _install(app_id, types):
    m = manifest(id=app_id, name=app_id.title(), kind="connector", appliance_types=list(types), tiles=[],
                 hooks=[], settings=[], settings_pages=[], permissions=["appliances.report"])
    return make_install(app_id, manifest=m)


def fault(code="drain_timeout", active=True):
    return signal(code, rules.LAUNDRY_FAULT, ap.CHECK, active=active, text="Drain timed out.")


class _Base(TestCase):
    def setUp(self):
        for name, value in (("site_tz", dt_timezone.utc), ("night_window", (0, 0))):
            patcher = mock.patch.object(outbox, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch("appliances.worker.nudge")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.install = _install("smarthq", [LAUNDRY, "generator/1"])
        self.washer = bindings.create_appliance("washer", self.install, LAUNDRY, "Washer")
        self.now = timezone.now()

    def push(self, appliance, *signals, values=RUNNING, raw=()):
        decoded = ap.Decoded(values=values, signals=tuple(ap.Signal.from_dict(s) for s in signals) + tuple(raw))
        apply.apply(appliance, decoded, "smarthq", evaluate=False)
        return rules.evaluate(appliance, self.now)


class MutedFaultTests(_Base):
    def test_a_fault_opens_an_incident_with_no_delivery(self):
        self.assertEqual(self.push(self.washer, fault()), ap.CHECK)
        inc = Incident.objects.get(appliance=self.washer, family=rules.LAUNDRY_FAULT)
        self.assertFalse(inc.hidden, "it shows on the pages")
        self.assertFalse(Delivery.objects.filter(incident=inc).exists())
        sender = mock.Mock(return_value=OK)
        self.assertEqual(outbox.run_due(self.now + timedelta(minutes=1), sender), 0)
        sender.assert_not_called()

    def test_worse_and_reminders_never_push_it(self):
        self.push(self.washer, fault())
        inc = Incident.objects.get(family=rules.LAUNDRY_FAULT)
        self.assertIsNone(outbox.on_worse(inc, self.now))
        self.assertIsNone(outbox.schedule(inc, "reminder", self.now))
        outbox.reminders(self.now + timedelta(days=2))
        self.assertFalse(Delivery.objects.filter(incident=inc).exists())

    def test_a_pending_delivery_left_by_an_older_hub_is_cancelled_at_claim(self):
        self.push(self.washer, fault())
        inc = Incident.objects.get(family=rules.LAUNDRY_FAULT)
        d = Delivery.objects.create(incident=inc, channel=outbox.CHANNEL, seq=1, key=f"inc:{inc.pk}:x:1",
                                    reason="open", title="Washer", message="Fault.", due_at=self.now)
        self.assertEqual(d.status, PENDING)
        sender = mock.Mock(return_value=OK)
        outbox.run_due(self.now, sender)
        sender.assert_not_called()
        d.refresh_from_db()
        self.assertEqual(d.status, CANCELLED)

    def test_ingest_refuses_an_unknown_code_or_a_fault_on_another_type(self):
        bogus = ap.Signal.from_dict(fault())
        object.__setattr__(bogus, "code", "bogus")  # the SDK refuses it when made; an older SDK might not
        with self.assertLogs("appliances.apply", "WARNING"):
            self.push(self.washer, raw=(bogus,))
        self.assertFalse(ActiveSignal.objects.filter(appliance=self.washer).exists())
        gen = bindings.create_appliance("gen", self.install, "generator/1", "Generator")
        with self.assertLogs("appliances.apply", "WARNING"):
            self.push(gen, fault(), values={"online": True, "state": "ready", "battery_v": 12.7})
        self.assertFalse(ActiveSignal.objects.filter(appliance=gen).exists())
        self.assertFalse(Incident.objects.filter(family=rules.LAUNDRY_FAULT).exists())

    def test_clearing_the_fault_still_works(self):
        self.push(self.washer, fault())
        self.push(self.washer, fault(active=False))
        self.assertFalse(ActiveSignal.objects.filter(appliance=self.washer).exists())


class NegativeControlTests(_Base):
    def test_another_laundry_family_still_pushes(self):
        self.push(self.washer, signal("e42", ap.VENDOR_ALARM, ap.PROBLEM))
        inc = Incident.objects.get(appliance=self.washer, family=ap.VENDOR_ALARM)
        self.assertTrue(Delivery.objects.filter(incident=inc).exists())

    def test_a_generator_check_still_pushes(self):
        gen = bindings.create_appliance("gen", self.install, "generator/1", "Generator")
        self.push(gen, signal("low_batt", ap.VENDOR_ALARM, ap.CHECK),
                  values={"online": True, "state": "ready", "battery_v": 11.0})
        inc = Incident.objects.get(appliance=gen)
        self.assertTrue(Delivery.objects.filter(incident=inc).exists())

    def test_laundry_stale_still_pushes(self):
        self.push(self.washer, fault())
        later = self.now + timedelta(hours=2)
        rules.evaluate(self.washer, later)
        inc = Incident.objects.get(appliance=self.washer, family=ap.STALE)
        self.assertTrue(Delivery.objects.filter(incident=inc).exists())
        self.assertFalse(Delivery.objects.filter(incident__family=rules.LAUNDRY_FAULT).exists())


class SummaryTests(_Base):
    def summary(self):
        return outbox.summary_text(outbox.summary_appliances())

    def test_a_week_with_only_the_fault_has_no_line_for_it(self):
        self.push(self.washer, fault())
        self.washer.refresh_from_db()
        self.assertEqual(self.washer.verdict, ap.CHECK, "the page still shows it")
        got = self.summary()
        self.assertTrue(got is None or "Washer" not in got[1], got)
        self.assertNotIn("Drain", (got or ("", ""))[1])

    def test_the_fault_with_another_check_shows_only_the_other_headline(self):
        self.push(self.washer, fault(), signal("e42", ap.VENDOR_ALARM, ap.CHECK, text="Door sensor fault."))
        _title, msg = self.summary()
        self.assertIn("Washer: ", msg)
        self.assertNotIn("Drain", msg)
        self.assertIn(Incident.objects.get(family=ap.VENDOR_ALARM).headline, msg)

    def test_the_fault_with_stale_shows_the_stale_headline(self):
        self.push(self.washer, fault())
        later = self.now + timedelta(hours=2)
        rules.evaluate(self.washer, later)
        with mock.patch.object(timezone, "now", return_value=later):
            _title, msg = self.summary()
        self.assertIn("Washer: No fresh readings since", msg)
        self.assertNotIn("Drain", msg)

    def test_the_fault_with_maintenance_keeps_only_the_maintenance_line(self):
        self.push(self.washer, fault(), signal("filter", ap.MAINTENANCE, ap.MAINTENANCE, text="Clean the filter."))
        _title, msg = self.summary()
        maint = Incident.objects.get(family=ap.MAINTENANCE).headline
        self.assertEqual(msg.splitlines(), [f"Washer: {maint}"])

    def test_with_no_fault_the_summary_is_unchanged(self):
        self.push(self.washer)
        self.assertEqual(self.summary(), ("Weekly appliance summary", "All 1 appliance good."))
