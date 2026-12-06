"""The outbox's persisted ``sending`` claim (plan §9.2, §18.1): a push is never lost, never sent after
its appliance lost its connector, and at most duplicated by a hub that died mid-send."""
import threading
from datetime import timedelta
from datetime import timezone as dt_timezone
from unittest import mock

from bdh_sdk import appliances as ap
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from appliances import bindings, outbox
from appliances.models import (CANCELLED, DELIVERED, FAILED, PENDING, SENDING, Appliance, Binding, Delivery,
                               Incident)

from .base import appliance, connector_install

OK = (True, "HTTP 200")


class _Fixture:
    def setup(self):
        for name, value in (("site_tz", dt_timezone.utc), ("night_window", (0, 0))):
            patcher = mock.patch.object(outbox, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch("appliances.worker.nudge")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.install = connector_install()
        self.heater = appliance(self.install)
        self.now = timezone.now()

    def queued(self, severity=ap.CRITICAL, family=ap.VENDOR_ALARM):
        inc = Incident.objects.create(appliance=self.heater, family=family, severity=severity,
                                      headline="Fault.", opened_at=self.now)
        return outbox.on_open(inc, self.now)


class ClaimTests(_Fixture, TestCase):
    def setUp(self):
        self.setup()

    def test_sent_once_while_connected(self):
        d = self.queued()
        sender = mock.Mock(return_value=OK)
        self.assertEqual(outbox.run_due(self.now, sender), 1)
        self.assertEqual(outbox.run_due(self.now, sender), 0)
        sender.assert_called_once()
        d.refresh_from_db()
        self.assertEqual((d.status, d.claim_id, d.attempts), (DELIVERED, None, 1))

    def test_no_connector_before_dispatch_cancels_it(self):
        d = self.queued()
        bindings.end(self.heater, Binding.UNINSTALL)
        sender = mock.Mock(return_value=OK)
        self.assertEqual(outbox.run_due(self.now, sender), 0)
        sender.assert_not_called()
        d.refresh_from_db()
        self.assertEqual(d.status, CANCELLED)

    def test_a_pending_row_that_survived_the_unbind_is_cancelled_at_claim(self):
        """Belt and braces: even if a pending row was left (an older writer), the claim rechecks."""
        d = self.queued()
        bindings.end(self.heater, Binding.UNINSTALL)
        Delivery.objects.filter(pk=d.pk).update(status=PENDING)
        sender = mock.Mock(return_value=OK)
        outbox.run_due(self.now, sender)
        sender.assert_not_called()
        d.refresh_from_db()
        self.assertEqual(d.status, CANCELLED)

    def test_an_expired_reservation_is_recovered_without_burning_an_attempt(self):
        d = self.queued()
        claim = outbox._claim(d.pk, self.now)  # reserved, then the hub died before handing it over
        self.assertEqual((claim.status, claim.handed_at), (SENDING, None))
        sender = mock.Mock(return_value=OK)
        self.assertEqual(outbox.run_due(self.now, sender), 0)  # still claimed: not sent twice in parallel
        later = self.now + outbox.CLAIM_TTL + timedelta(seconds=1)
        self.assertEqual(outbox.run_due(later, sender), 1)
        d.refresh_from_db()
        self.assertEqual((d.status, d.attempts), (DELIVERED, 1))

    def test_an_expired_hand_off_counts_and_is_sent_again(self):
        """The sender may have taken it before the hub died: sent again (a duplicate is accepted), counted."""
        d = self.queued()
        claim = outbox._claim(d.pk, self.now)
        self.assertIsNotNone(outbox._hand_off(claim, lambda: self.now))
        later = self.now + outbox.CLAIM_TTL + timedelta(seconds=1)
        sender = mock.Mock(return_value=OK)
        self.assertEqual(outbox.run_due(later, sender), 1)
        d.refresh_from_db()
        self.assertEqual((d.status, d.attempts), (DELIVERED, 2))

    def test_no_connector_between_claim_and_hand_off_is_never_sent(self):
        """A pause after the claim: the appliance loses its connector before the sender gets it."""
        d = self.queued()
        claim = outbox._claim(d.pk, self.now)
        bindings.end(self.heater, Binding.UNINSTALL)
        self.assertIsNone(outbox._hand_off(claim, lambda: self.now))
        d.refresh_from_db()
        self.assertEqual((d.status, d.attempts, d.claim_id), (CANCELLED, 0, None))

    def test_no_connector_during_run_due_after_the_claim_is_never_sent(self):
        d = self.queued()
        real = outbox._claim

        def claim_then_unbind(pk, now):
            row = real(pk, now)
            bindings.end(Appliance.objects.get(pk=self.heater.pk), Binding.UNINSTALL)
            return row

        sender = mock.Mock(return_value=OK)
        with mock.patch.object(outbox, "_claim", claim_then_unbind):
            self.assertEqual(outbox.run_due(self.now, sender), 0)
        sender.assert_not_called()
        d.refresh_from_db()
        self.assertEqual(d.status, CANCELLED)

    def test_a_claim_that_expires_mid_batch_is_not_handed_off(self):
        """Fresh time at the hand-off: a reservation that outlived its claim (a slow batch) isn't sent,
        and goes back to pending without an attempt counted."""
        first, second = self.queued(), self.queued(ap.PROBLEM, family=ap.STALE)
        ticks = iter([self.now, self.now, self.now, self.now, self.now,
                      self.now + outbox.CLAIM_TTL + timedelta(seconds=5)] + [self.now + outbox.CLAIM_TTL * 3] * 20)
        calls = []

        def sender(*args):
            calls.append(args)
            return OK

        real = outbox._claim
        claimed = []

        def claim(pk, now):
            row = real(pk, now)
            claimed.append(pk)
            return row

        with mock.patch.object(outbox, "_claim", claim):
            outbox.run_due(sender=sender, clock=lambda: next(ticks))
        self.assertEqual(len(claimed), 2)
        self.assertEqual(len(calls), 1)  # the second claim had expired by its hand-off
        late = Delivery.objects.get(pk=claimed[1])
        self.assertEqual((late.status, late.attempts, late.handed_at), (SENDING, 0, None))
        outbox.recover(self.now + outbox.CLAIM_TTL * 3)
        late.refresh_from_db()
        self.assertEqual((late.status, late.attempts), (PENDING, 0))
        self.assertIn(first.pk, claimed)
        self.assertIn(second.pk, claimed)

    def test_a_record_needs_the_hand_off(self):
        d = self.queued()
        claim = outbox._claim(d.pk, self.now)
        self.assertFalse(outbox._record(claim, True, "HTTP 200", lambda: self.now))

    def test_a_recovered_claim_after_the_unbind_is_cancelled(self):
        d = self.queued()
        outbox._claim(d.pk, self.now)
        bindings.end(self.heater, Binding.UNINSTALL)
        sender = mock.Mock(return_value=OK)
        outbox.run_due(self.now + outbox.CLAIM_TTL + timedelta(seconds=1), sender)
        sender.assert_not_called()
        d.refresh_from_db()
        self.assertEqual(d.status, CANCELLED)

    def test_a_late_record_for_a_claim_taken_again_writes_nothing(self):
        d = self.queued()
        first = outbox._claim(d.pk, self.now)
        later = self.now + outbox.CLAIM_TTL + timedelta(seconds=1)
        outbox.recover(later)
        second = outbox._claim(d.pk, later)
        self.assertNotEqual(first.claim_id, second.claim_id)
        self.assertFalse(outbox._record(first, True, "HTTP 200", lambda: later))
        d.refresh_from_db()
        self.assertEqual((d.status, d.claim_id), (SENDING, second.claim_id))

    def test_a_send_that_keeps_dying_ends_as_failed(self):
        d = self.queued()
        Delivery.objects.filter(pk=d.pk).update(attempts=outbox.MAX_ATTEMPTS - 1, status=SENDING,
                                                handed_at=self.now - timedelta(minutes=5),
                                                claim_until=self.now - timedelta(seconds=1))
        outbox.recover(self.now)
        d.refresh_from_db()
        self.assertEqual(d.status, FAILED)

    def test_acknowledged_while_sending_is_not_repeated(self):
        d = self.queued(ap.CRITICAL)

        def sender(*args):
            outbox.acknowledge(d.incident)
            return OK

        self.assertEqual(outbox.run_due(self.now, sender), 1)
        outbox.reminders(self.now + timedelta(hours=2))
        self.assertEqual(Delivery.objects.filter(status=PENDING).count(), 0)

    def test_the_rollback_check_fails_while_a_send_is_claimed(self):
        d = self.queued()
        outbox._claim(d.pk, self.now)
        with self.assertRaises(CommandError):
            call_command("appliance_bindings", "--check", stdout=mock.Mock(), stderr=mock.Mock())


class LiveClockTests(_Fixture, TestCase):
    """Through ``tick()``: every claim, hand-off and result takes the time it happens at, and a failed
    send is settled under the same locks as the claim (never revived after an unbind or an ack)."""

    def setUp(self):
        self.setup()
        patcher = mock.patch.object(outbox, "weekly_summary", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_slow_send_does_not_age_the_next_claim_or_the_results(self):
        import time

        first = self.queued()
        pump = appliance(self.install, key="hp1", name="Heat pump")
        second = outbox.on_open(Incident.objects.create(appliance=pump, family=ap.VENDOR_ALARM, severity=ap.CRITICAL,
                                                        headline="Fault.", opened_at=self.now), self.now)
        ends = []

        def slow(*args):
            time.sleep(1.2)
            ends.append(timezone.now())
            return OK

        with mock.patch.object(outbox, "CLAIM_TTL", timedelta(seconds=1)):
            outbox.tick(sender=slow)
        a, b = Delivery.objects.get(pk=first.pk), Delivery.objects.get(pk=second.pk)
        self.assertEqual((a.status, b.status), (DELIVERED, DELIVERED))
        self.assertEqual((a.attempts, b.attempts), (1, 1))
        done_first, done_second = sorted([a.delivered_at, b.delivered_at])
        self.assertGreaterEqual(done_first, ends[0], "the result's time is when it finished")
        self.assertGreaterEqual(done_second, ends[1])

    def test_a_failed_send_after_its_appliance_lost_its_connector_is_cancelled(self):
        d = self.queued()

        def sender(*args):
            bindings.end(Appliance.objects.get(pk=self.heater.pk), Binding.UNINSTALL)
            return False, "HTTP 500"

        outbox.tick(sender=sender)
        d.refresh_from_db()
        self.assertEqual((d.status, d.attempts), (CANCELLED, 1))
        outbox.tick(sender=mock.Mock(return_value=OK))
        self.assertEqual(Delivery.objects.get(pk=d.pk).status, CANCELLED)

    def test_a_failed_send_acknowledged_meanwhile_is_cancelled(self):
        d = self.queued()

        def sender(*args):
            outbox.acknowledge(d.incident)
            return False, "HTTP 500"

        outbox.tick(sender=sender)
        d.refresh_from_db()
        self.assertEqual(d.status, CANCELLED)

    def test_a_failed_send_still_wanted_is_tried_again(self):
        d = self.queued()
        outbox.tick(sender=mock.Mock(return_value=(False, "HTTP 500")))
        d.refresh_from_db()
        self.assertEqual((d.status, d.attempts), (PENDING, 1))
        self.assertGreater(d.due_at, timezone.now())

    def test_a_result_for_a_claim_taken_back_is_not_written(self):
        d = self.queued()

        def sender(*args):
            # Recovery (another process) took the claim back meanwhile.
            Delivery.objects.filter(pk=d.pk).update(status=PENDING, claim_id=None, claim_until=None, handed_at=None)
            return False, "HTTP 500"

        outbox.tick(sender=sender)
        d.refresh_from_db()
        self.assertEqual((d.status, d.attempts), (PENDING, 0))


class SummaryTests(_Fixture, TestCase):
    def setUp(self):
        self.setup()
        self.sunday = self.now
        while self.sunday.weekday() != outbox.SUMMARY_DAY:
            self.sunday += timedelta(days=1)
        self.sunday = self.sunday.replace(hour=outbox.SUMMARY_HOUR + 1)
        Appliance.objects.filter(pk=self.heater.pk).update(verdict=ap.GOOD)

    def message(self):
        return outbox.summary_text(outbox.summary_appliances())

    def test_no_connector_is_left_out_and_not_counted(self):
        pump = appliance(self.install, key="hp1", name="Heat pump")
        Appliance.objects.filter(pk=pump.pk).update(verdict="offline", headline="Offline")
        bindings.end(pump, Binding.UNINSTALL)
        _, text = self.message()
        self.assertEqual(text.splitlines(), ["All 1 appliance good."])

    def test_a_mixed_summary_leaves_out_everything_about_an_appliance_with_no_connector(self):
        pump = appliance(self.install, key="hp1", name="Heat pump")
        Appliance.objects.filter(pk=pump.pk).update(verdict="offline", headline="Offline")
        Incident.objects.create(appliance=pump, family=ap.MAINTENANCE, severity=ap.MAINTENANCE,
                                headline="Filter due.", opened_at=self.now)
        bindings.end(pump, Binding.UNINSTALL)
        _, text = self.message()
        self.assertNotIn("Offline", text)
        self.assertNotIn("Filter due.", text)
        self.assertNotIn("2 appliances", text)
        self.assertNotIn("Heat pump", text, "a mixed summary doesn't name an appliance with no connector")
        self.assertNotIn("no connector", text)

    def test_a_mixed_summary_as_sent(self):
        """The rendered push of a mixed week: a connected appliance with news, one with no connector."""
        pump = appliance(self.install, key="hp1", name="Heat pump")
        Appliance.objects.filter(pk=pump.pk).update(verdict="offline", headline="Offline")
        Appliance.objects.filter(pk=self.heater.pk).update(verdict="check", headline="Tank is cool")
        bindings.end(pump, Binding.UNINSTALL)
        outbox.weekly_summary(self.sunday)
        sender = mock.Mock(return_value=OK)
        self.assertEqual(outbox.run_due(self.sunday, sender), 1)
        title, message = sender.call_args[0][:2]
        print(f"\n--- mixed weekly summary as sent ---\n{title}\n{message}\n---")
        self.assertEqual((title, message), ("Weekly appliance summary", "Water heater: Tank is cool"))

    def test_appliances_being_removed_are_left_out(self):
        pump = appliance(self.install, key="hp1", name="Heat pump")
        Appliance.objects.filter(pk=pump.pk).update(remove_requested_at=self.now)
        _, text = self.message()
        self.assertNotIn("Heat pump", text)

    def test_a_queued_summary_is_rendered_again_when_sent(self):
        pump = appliance(self.install, key="hp1", name="Heat pump")
        Appliance.objects.filter(pk=pump.pk).update(verdict=ap.GOOD)
        d = outbox.weekly_summary(self.sunday)
        self.assertIn("All 2 appliances good.", d.message)
        bindings.end(pump, Binding.UNINSTALL)
        sender = mock.Mock(return_value=OK)
        outbox.run_due(self.sunday, sender)
        self.assertEqual(sender.call_args[0][1], "All 1 appliance good.")

    def test_only_appliances_with_no_connector_left_cancels_the_summary(self):
        d = outbox.weekly_summary(self.sunday)
        bindings.end(self.heater, Binding.UNINSTALL)
        self.assertIsNone(self.message())
        sender = mock.Mock(return_value=OK)
        self.assertEqual(outbox.run_due(self.sunday, sender), 0)
        sender.assert_not_called()
        d.refresh_from_db()
        self.assertEqual(d.status, CANCELLED)

    def test_none_queued_when_every_appliance_has_no_connector(self):
        bindings.end(self.heater, Binding.UNINSTALL)
        self.assertIsNone(outbox.weekly_summary(self.sunday))

    def test_nothing_left_to_say_is_not_sent(self):
        d = outbox.weekly_summary(self.sunday)
        Appliance.objects.update(remove_requested_at=self.now)
        sender = mock.Mock(return_value=OK)
        self.assertEqual(outbox.run_due(self.sunday, sender), 0)
        sender.assert_not_called()
        d.refresh_from_db()
        self.assertEqual(d.status, CANCELLED)


class InFlightTests(_Fixture, TransactionTestCase):
    """Real threads and connections: the send holds no lock, so an unbind never waits on it."""

    def setUp(self):
        self.setup()

    def test_unbind_during_a_send_does_not_wait_and_nothing_more_is_sent(self):
        self.queued()
        sending, release = threading.Event(), threading.Event()
        calls = []

        def sender(*args):
            calls.append(args)
            sending.set()
            release.wait(10)
            return OK

        worker = threading.Thread(target=lambda: (outbox.run_due(self.now, sender), connection.close()))
        worker.start()
        self.assertTrue(sending.wait(10))
        done = threading.Event()

        def unbind():
            try:
                bindings.end(Appliance.objects.get(pk=self.heater.pk), Binding.UNINSTALL)
                done.set()
            finally:
                connection.close()

        t = threading.Thread(target=unbind)
        t.start()
        self.assertTrue(done.wait(10), "the unbind waited on a send in flight")
        release.set()
        worker.join(10)
        t.join(10)
        self.assertEqual(Delivery.objects.get().status, DELIVERED)  # it was sent; the record says so
        outbox.run_due(self.now + timedelta(days=2), sender)
        outbox.reminders(self.now + timedelta(days=2))
        self.assertEqual(len(calls), 1)

    def hold_the_appliance(self, held_for, locked):
        """Another connection holds the appliance row (an apply, an unbind) for ``held_for`` seconds."""
        import time

        def run():
            try:
                with transaction.atomic():
                    Appliance.objects.select_for_update().filter(pk=self.heater.pk).exists()
                    locked.set()
                    time.sleep(held_for)
            finally:
                connection.close()

        t = threading.Thread(target=run)
        t.start()
        self.addCleanup(t.join, 10)
        return t

    def test_a_hand_off_that_waited_past_its_claim_is_not_sent(self):
        """The clock is read once the locks are held: a reservation that expired while the hand-off
        waited for the appliance row isn't sent, and costs no attempt."""
        d = self.queued()
        real = outbox._claim
        locked = threading.Event()

        def claim_then_contended(pk, clock):
            row = real(pk, clock)
            self.hold_the_appliance(1.5, locked)
            self.assertTrue(locked.wait(10))
            return row

        sender = mock.Mock(return_value=OK)
        with mock.patch.object(outbox, "CLAIM_TTL", timedelta(seconds=1)), \
                mock.patch.object(outbox, "_claim", claim_then_contended):
            self.assertEqual(outbox.run_due(sender=sender, clock=timezone.now), 0)
        sender.assert_not_called()
        d.refresh_from_db()
        self.assertEqual((d.status, d.attempts, d.handed_at), (SENDING, 0, None))
        outbox.recover(timezone.now())
        d.refresh_from_db()
        self.assertEqual((d.status, d.attempts), (PENDING, 0))

    def test_a_result_that_waited_for_the_locks_takes_the_time_it_was_written(self):
        d = self.queued()
        locked, released = threading.Event(), []

        def sender(*args):
            t = self.hold_the_appliance(1.0, locked)
            self.assertTrue(locked.wait(10))
            self.addCleanup(lambda: released.append(t))
            return OK

        before = timezone.now()
        self.assertEqual(outbox.run_due(sender=sender, clock=timezone.now), 1)
        d.refresh_from_db()
        self.assertEqual(d.status, DELIVERED)
        self.assertGreaterEqual((d.delivered_at - before).total_seconds(), 1.0,
                                "the result's time was read after the wait for the appliance row")

    def test_a_claim_that_waited_for_the_locks_expires_from_when_it_got_them(self):
        d = self.queued()
        locked = threading.Event()
        self.hold_the_appliance(1.0, locked)
        self.assertTrue(locked.wait(10))
        before = timezone.now()
        claim = outbox._claim(d.pk, timezone.now)
        self.assertIsNotNone(claim)
        self.assertGreaterEqual((claim.claim_until - before - outbox.CLAIM_TTL).total_seconds(), 0.9)

    def test_two_runs_at_once_send_each_push_once(self):
        self.queued()
        calls, gate = [], threading.Barrier(2)

        def run():
            try:
                gate.wait(10)
                outbox.run_due(self.now, lambda *a: (calls.append(a), OK)[1])
            finally:
                connection.close()

        threads = [threading.Thread(target=run) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        self.assertEqual(len(calls), 1)
        self.assertEqual(Delivery.objects.get().status, DELIVERED)


class GroupedTextTests(_Fixture, TestCase):
    """A grouped (parent) push says who is in it when it is sent, not when it was queued."""

    def setUp(self):
        self.setup()

    def test_a_child_losing_its_connector_refreshes_the_grouped_text(self):
        from appliances import rules

        pump = appliance(self.install, key="hp1", name="Heat pump")
        kids = [Incident.objects.create(appliance=a, family=ap.OFFLINE, severity=ap.CHECK, headline="Offline.",
                                        opened_at=self.now, source_key="host:192.168.10.28")
                for a in (self.heater, pump)]
        parent = rules.group(kids[1], self.now)
        self.assertIsNotNone(parent)
        self.assertIn("2 appliances", parent.headline)
        bindings.end(Appliance.objects.get(pk=pump.pk), Binding.UNINSTALL)
        with mock.patch.object(outbox, "held_until", return_value=None):
            sender = mock.Mock(return_value=OK)
            outbox.run_due(self.now + outbox.GROUP_DELAY, sender)
        sender.assert_called_once()
        message = sender.call_args[0][1]
        self.assertIn("Water heater stopped reporting.", message)
        self.assertNotIn("Heat pump", message)