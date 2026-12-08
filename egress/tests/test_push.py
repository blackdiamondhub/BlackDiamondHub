"""The one daily connection push: counts only, held over quiet hours, at most one per local date."""
import time
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import TestCase
from django.utils import timezone

from egress import notices, push
from egress.models import AMBIGUOUS, FAILED, GATHERING, SENDING, SENT, EgressNotice, EgressPushBatch, EgressState

from .base import TIMES, WORDS

UTC = dt_timezone.utc
NAMES = {"weather": "Weather", "frame": "Frame", "flights": "Flights", "webcams": "Webcams"}
NAMES_OUT = ("example", "http", "203.0.113")  # counts only: no names, addresses or links in the text


SENT_OK = (True, "HTTP 200", "sent")
REFUSED = (False, "ConnectionError", "refused")


def at(day, hour, minute=0, tz=UTC):
    return datetime(2026, 12, day, hour, minute, tzinfo=tz)


class PushTestCase(TestCase):
    tz = UTC

    def setUp(self):
        self.sent = []
        self.answer = SENT_OK
        for target, kw in (("hub.quiet_hours.site_tz", {"side_effect": lambda: self.tz}),
                           ("hub.quiet_hours.night_window", {"return_value": (22 * 60, 7 * 60)}),
                           ("egress.push._app_name", {"side_effect": lambda a: NAMES.get(a, a)}),
                           ("egress.push._deliver", {"side_effect": self.deliver})):
            p = mock.patch(target, **kw)
            p.start()
            self.addCleanup(p.stop)

    def deliver(self, title, body, click):
        self.sent.append((title, body, click))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def new(self, app, when, domain="example.net"):
        return notices.raise_new_domain(app, domain, pushable=True, now=when)

    def mismatch(self, app, when):
        return notices.raise_mismatch(app, "example.net", "api.example.net", "cdn.example.org", pushable=True,
                                      now=when)

    def assertClean(self, message):
        title, body, click = message
        text = title + " " + body
        for word in NAMES_OUT:
            self.assertNotIn(word, text.lower())
        self.assertEqual([m[0] for m in WORDS.findall(text)], [])
        self.assertEqual(TIMES.findall(text), [])


class DailyTests(PushTestCase):
    def test_one_push_a_day_across_apps(self):
        self.new("weather", at(3, 12))
        self.new("frame", at(3, 12, 2))
        self.mismatch("frame", at(3, 12, 3))
        self.assertEqual(push.tick(at(3, 12, 10)), "idle")  # gathering for 15 minutes
        self.assertEqual(push.tick(at(3, 12, 16)), "sent")
        title, body, click = self.sent[0]
        self.assertEqual(title, "Apps: worth a look")
        self.assertEqual(body.splitlines(), ["Weather: 1 new name.", "Frame: 1 new name, 1 doesn't match.",
                                             "Open Settings → Apps."])
        self.assertEqual(click, "/settings/apps/")
        self.assertClean(self.sent[0])
        # Later the same day: kept for tomorrow morning, after quiet hours.
        self.new("flights", at(3, 13))
        self.assertEqual(push.tick(at(3, 13, 16)), "tomorrow")
        self.assertEqual(EgressPushBatch.objects.get(state=GATHERING).due_at, at(4, 7))
        self.assertEqual(push.tick(at(3, 20)), "idle")
        self.assertEqual(push.tick(at(4, 7, 5)), "sent")
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[1][0], "Flights: worth a look")
        dates = sorted(EgressPushBatch.objects.filter(state=SENT).values_list("send_date", flat=True))
        self.assertEqual([d.day for d in dates], [3, 4])

    def test_single_app_wording(self):
        self.new("weather", at(3, 12))
        self.new("weather", at(3, 12), domain="ads.example.org")
        push.tick(at(3, 12, 16))
        title, body, click = self.sent[0]
        self.assertEqual(title, "Weather: worth a look")
        self.assertEqual(body, "Weather: 2 new names.\nOpen Settings → Apps → Weather → Talks to.")
        self.assertEqual(click, "/settings/apps/weather/manage/?show=talks-to")

    def test_mismatch_only_wording(self):
        self.mismatch("weather", at(3, 12))
        push.tick(at(3, 12, 16))
        self.assertEqual(self.sent[0][1], "Weather: 1 connection doesn't match.\n"
                                          "Often harmless, but worth a look: Settings → Apps → Weather → Talks to.")

    def test_at_most_three_apps(self):
        for i, app in enumerate(("weather", "frame", "flights", "webcams")):
            self.new(app, at(3, 12, i))
        push.tick(at(3, 12, 20))
        lines = self.sent[0][1].splitlines()
        self.assertEqual(lines[3], "…and 1 more app.")
        self.assertNotIn("Webcams", self.sent[0][1])

    def test_dns_line_comes_first(self):
        self.new("weather", at(3, 12))
        notices.dns_changed("leak", now=at(3, 12, 1))
        push.tick(at(3, 12, 16))
        lines = self.sent[0][1].splitlines()
        self.assertEqual(lines[0], push.DNS_LINE)
        self.assertClean(self.sent[0])

    def test_unpushable_notices_never_push(self):
        notices.raise_mismatch("weather", "example.net", "api.example.net", "cdn.example.org", pushable=False,
                               now=at(3, 12))
        notices.raise_new_domain("frame", "example.net", pushable=False, now=at(3, 12))
        self.assertFalse(EgressPushBatch.objects.exists())
        self.assertEqual(push.tick(at(3, 13)), "idle")
        self.assertEqual(self.sent, [])

    def test_acknowledged_before_send_frees_the_date(self):
        self.new("weather", at(3, 12))
        notices.looks_fine("weather", "example.net", None, now=at(3, 12, 5))
        self.assertEqual(push.tick(at(3, 12, 16)), "empty")
        self.assertEqual(self.sent, [])
        self.new("frame", at(3, 14))
        self.assertEqual(push.tick(at(3, 14, 16)), "sent")  # the date was still free

    def test_reports_off(self):
        self.new("weather", at(3, 12))
        EgressState.objects.update_or_create(pk=1, defaults={"reporting": False})
        self.assertEqual(push.tick(at(3, 12, 16)), "off")
        self.assertEqual(self.sent, [])

    def test_old_notices_stay_in_the_hub(self):
        self.new("weather", at(3, 12))
        EgressNotice.objects.update(created=at(3, 12) - push.STALE - timedelta(minutes=1))
        self.assertEqual(push.tick(at(3, 12, 16)), "empty")


class QuietHoursTests(PushTestCase):
    def test_held_until_morning(self):
        self.new("weather", at(3, 23))
        batch = EgressPushBatch.objects.get()
        self.assertEqual(batch.due_at, at(4, 7))  # due inside the night: moved at gather
        self.assertEqual(push.tick(at(3, 23, 30)), "idle")
        self.assertEqual(push.tick(at(4, 7)), "sent")
        self.assertEqual(EgressPushBatch.objects.get().send_date.day, 4)

    def test_due_before_night_but_ticked_inside_it(self):
        self.new("weather", at(3, 21, 40))  # due 21:55
        self.assertEqual(push.tick(at(3, 22, 1)), "held")
        self.assertEqual(EgressPushBatch.objects.get().due_at, at(4, 7))

    def test_overnight_carryover_uses_the_send_date(self):
        # Day 3's push goes at 21:00; a notice at 21:50 is held overnight and
        # still goes on day 4 (the cap is per actual send date).
        self.new("weather", at(3, 20, 40))
        self.assertEqual(push.tick(at(3, 21)), "sent")
        self.new("frame", at(3, 21, 50))
        self.assertEqual(EgressPushBatch.objects.get(state=GATHERING).due_at, at(4, 7))
        self.assertEqual(push.tick(at(4, 7)), "sent")
        self.assertEqual(len(self.sent), 2)
        # ...and that used day 4: a later notice on day 4 waits for day 5.
        self.new("flights", at(4, 12))
        self.assertEqual(push.tick(at(4, 12, 16)), "tomorrow")

    def test_dst_spring_forward(self):
        self.tz = ZoneInfo("America/Los_Angeles")
        when = datetime(2027, 3, 13, 23, 0, tzinfo=self.tz)  # night before the change
        self.new("weather", when.astimezone(UTC))
        due = EgressPushBatch.objects.get().due_at
        self.assertEqual(due, datetime(2027, 3, 14, 7, 0, tzinfo=self.tz).astimezone(UTC))
        self.assertEqual(due, datetime(2027, 3, 14, 14, 0, tzinfo=UTC))  # 07:00 PDT

    def test_fixed_utc_minus_seven(self):
        self.tz = dt_timezone(timedelta(hours=-7))
        self.new("weather", at(4, 5, 30))  # 22:30 on the 3rd, local
        self.assertEqual(EgressPushBatch.objects.get().due_at, at(4, 14))
        push.tick(at(4, 14, 1))
        self.assertEqual(EgressPushBatch.objects.get().send_date.day, 4)


class FailureTests(PushTestCase):
    def test_a_send_that_never_left_retries_on_the_same_day(self):
        for stage in push.RETRYABLE:
            with self.subTest(stage=stage):
                EgressNotice.objects.all().delete()
                EgressPushBatch.objects.all().delete()
                self.answer = (False, "ConnectionError", stage)
                self.new("weather", at(3, 12))
                self.assertEqual(push.tick(at(3, 12, 16)), "retry")
                self.assertEqual(push.tick(at(3, 12, 20)), "idle")
                self.answer = SENT_OK
                self.assertEqual(push.tick(at(3, 12, 31)), "sent")

    def test_a_rejection_is_final_for_the_day(self):
        # ntfy answered 4xx: it has the request and said no; resending the same text won't help.
        self.answer = (False, "HTTP 429", "rejected")
        self.new("weather", at(3, 12))
        self.assertEqual(push.tick(at(3, 12, 16)), "carried")
        self.assertEqual(push.tick(at(3, 12, 31)), "idle")
        self.assertEqual(len(self.sent), 1)
        self.assertIsNone(EgressNotice.objects.get().batch_id)
        self.assertEqual(EgressPushBatch.objects.get(state=GATHERING).due_at, at(4, 7))  # next push: tomorrow

    def test_retried_send_counts_attempts(self):
        self.answer = REFUSED
        self.new("weather", at(3, 12))
        self.assertEqual(push.tick(at(3, 12, 16)), "retry")
        self.answer = SENT_OK
        self.assertEqual(push.tick(at(3, 12, 31)), "sent")
        b = EgressPushBatch.objects.get()
        self.assertEqual((b.state, b.attempts), (SENT, 2))

    def test_gives_up_after_three(self):
        self.answer = REFUSED
        self.new("weather", at(3, 12))
        for minute in (16, 31, 46):
            push.tick(at(3, 12, minute))
        self.assertEqual(push.tick(at(3, 13, 30)), "idle")
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(EgressPushBatch.objects.get().state, FAILED)

    def test_a_retry_rechecks_quiet_hours(self):
        self.answer = REFUSED
        self.new("weather", at(3, 21, 30))
        self.assertEqual(push.tick(at(3, 21, 46)), "failed")  # retry at 22:01 would fall in the night
        self.assertEqual(EgressNotice.objects.get().batch_id, None)  # back to wait
        self.assertEqual(EgressPushBatch.objects.get(state=GATHERING).due_at, at(4, 7))
        self.answer = SENT_OK
        self.assertEqual(push.tick(at(4, 7, 1)), "sent")
        self.assertEqual(len(self.sent), 2)

    def test_a_retry_due_inside_the_night_is_held_through_held_until(self):
        # A retry scheduled before the night changed (the display moved its night window).
        self.answer = REFUSED
        self.new("weather", at(3, 12))
        push.tick(at(3, 12, 16))
        with mock.patch("hub.quiet_hours.night_window", return_value=(12 * 60, 13 * 60)):
            self.assertEqual(push.tick(at(3, 12, 31)), "held")
        self.assertEqual(EgressPushBatch.objects.get().due_at, at(3, 13))
        self.answer = SENT_OK
        self.assertEqual(push.tick(at(3, 13)), "sent")

    def test_a_server_error_may_have_delivered_so_it_is_never_resent(self):
        # A 5xx (or a read timeout) can come after ntfy accepted the message.
        for detail in ("HTTP 500", "HTTP 502", "ReadTimeout", "RemoteProtocolError"):
            with self.subTest(detail=detail):
                EgressNotice.objects.all().delete()
                EgressPushBatch.objects.all().delete()
                self.sent.clear()
                self.answer = (False, detail, "ambiguous")
                self.new("weather", at(3, 12))
                self.assertEqual(push.tick(at(3, 12, 16)), "ambiguous")
                self.assertEqual(push.tick(at(3, 12, 40)), "idle")
                self.assertEqual(len(self.sent), 1)
                b = EgressPushBatch.objects.get()
                self.assertEqual((b.state, b.send_date.day), (AMBIGUOUS, 3))  # the date stays used

    def test_a_retry_whose_date_passed_carries_over(self):
        # The retry was due on the 3rd but the waker only ran after midnight.
        self.answer = REFUSED
        self.new("weather", at(3, 12))
        self.assertEqual(push.tick(at(3, 12, 16)), "retry")
        self.answer = SENT_OK
        self.assertEqual(push.tick(at(4, 8)), "carried")
        self.assertEqual(len(self.sent), 1)  # not resent on the 4th under the 3rd's slot
        self.assertIsNone(EgressNotice.objects.get().batch_id)
        self.assertEqual(push.tick(at(4, 8, 1)), "sent")  # the 4th's own push
        self.assertEqual(sorted(b.send_date.day for b in EgressPushBatch.objects.filter(state=SENT)), [4])

    def test_a_claim_whose_date_changed_before_sending_carries_over(self):
        self.new("weather", at(3, 23, 50))
        batch = EgressPushBatch.objects.get()
        EgressPushBatch.objects.filter(pk=batch.pk).update(due_at=at(3, 23, 55))
        calls = []

        def local_date(now):
            # The claim reads the 3rd; midnight passes before the send re-reads it.
            calls.append(now)
            return at(3, 23).date() if len(calls) == 1 else at(4, 0).date()

        with mock.patch("hub.quiet_hours.night_window", return_value=(0, 0)), \
                mock.patch("egress.push.local_date", side_effect=local_date):
            self.assertEqual(push.tick(at(3, 23, 59)), "carried")
        self.assertEqual(self.sent, [])
        self.assertEqual(EgressPushBatch.objects.get(pk=batch.pk).send_date, None)  # never attempted: freed

    def test_turning_reports_off_stops_a_retry(self):
        self.answer = REFUSED
        self.new("weather", at(3, 12))
        push.tick(at(3, 12, 16))
        EgressState.objects.update_or_create(pk=1, defaults={"reporting": False})
        self.assertEqual(push.tick(at(3, 12, 31)), "off")
        self.assertEqual(len(self.sent), 1)

    def test_unknown_outcome_is_never_resent(self):
        self.answer = TimeoutError("late")
        self.new("weather", at(3, 12))
        self.assertEqual(push.tick(at(3, 12, 16)), "ambiguous")
        self.assertEqual(push.tick(at(3, 12, 40)), "idle")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(EgressPushBatch.objects.get().state, AMBIGUOUS)

    def test_no_topic(self):
        self.answer = (False, "no_topic", "no_topic")
        self.new("weather", at(3, 12))
        self.assertEqual(push.tick(at(3, 12, 16)), "no_topic")
        self.assertEqual(push.tick(at(3, 12, 40)), "idle")

    def test_crash_while_sending(self):
        self.new("weather", at(3, 12))
        batch = EgressPushBatch.objects.get()
        EgressPushBatch.objects.filter(pk=batch.pk).update(state=SENDING, send_date=at(3, 12).date(),
                                                           claimed_at=at(3, 12, 16))
        EgressNotice.objects.update(batch=batch)
        self.assertEqual(push.tick(at(3, 12, 20)), "idle")  # not stuck yet
        push.tick(at(3, 12, 30))
        self.assertEqual(EgressPushBatch.objects.get().state, AMBIGUOUS)
        self.new("frame", at(3, 13))
        self.assertEqual(push.tick(at(3, 13, 16)), "tomorrow")  # that date may have gone
        self.assertEqual(self.sent, [])

    def test_two_workers_one_claim(self):
        self.new("weather", at(3, 12))
        batch = EgressPushBatch.objects.get()
        real = push._send
        calls = []

        def send(pk, skew):
            calls.append(pk)
            # The other worker reaches the claim while this one is sending.
            self.assertEqual(push.tick(at(3, 12, 16)), "idle")
            return real(pk, skew)

        with mock.patch.object(push, "_send", side_effect=send):
            push.tick(at(3, 12, 16))
        self.assertEqual(calls, [batch.pk])
        self.assertEqual(len(self.sent), 1)


class LastMomentTests(PushTestCase):
    """Everything is decided again at the moment of sending (R1): the claim
    may be seconds or minutes old by then."""

    def claim_then(self, act, when=None):
        """Tick at ``when``; ``act()`` runs after the claim, before the send."""
        real = push._send

        def send(pk, skew):
            act()
            return real(pk, skew)

        with mock.patch.object(push, "_send", side_effect=send):
            return push.tick(when or at(3, 12, 16))

    def test_negative_control_nothing_changes(self):
        self.new("weather", at(3, 12))
        self.assertEqual(self.claim_then(lambda: None), "sent")
        self.assertEqual(len(self.sent), 1)

    def test_reports_turned_off_between_claim_and_send(self):
        self.new("weather", at(3, 12))
        self.assertEqual(self.claim_then(lambda: EgressState.objects.update_or_create(
            pk=1, defaults={"reporting": False})), "off")
        self.assertEqual(self.sent, [])
        self.assertIsNone(EgressNotice.objects.get().batch_id)  # kept in the hub
        self.assertIsNone(EgressPushBatch.objects.get().send_date)  # nothing attempted: the date is free
        self.assertFalse(EgressPushBatch.objects.filter(state=GATHERING).exists())  # and nothing new gathers

    def test_acknowledged_between_claim_and_send(self):
        self.new("weather", at(3, 12))
        self.new("frame", at(3, 12, 1))
        self.assertEqual(self.claim_then(lambda: notices.looks_fine("weather", "example.net", None,
                                                                    now=at(3, 12, 15))), "sent")
        self.assertNotIn("Weather", self.sent[0][1])
        self.assertIn("Frame", self.sent[0][1])

    def test_all_acknowledged_between_claim_and_send(self):
        self.new("weather", at(3, 12))
        self.assertEqual(self.claim_then(lambda: notices.looks_fine("weather", "example.net", None,
                                                                    now=at(3, 12, 15))), "empty")
        self.assertEqual(self.sent, [])
        self.assertIsNone(EgressPushBatch.objects.get().send_date)

    def test_quiet_hours_started_between_claim_and_send(self):
        # The display's night window changed (or began) after the claim.
        self.new("weather", at(3, 12))

        def night_now():
            p = mock.patch("hub.quiet_hours.night_window", return_value=(12 * 60, 13 * 60))
            p.start()
            self.addCleanup(p.stop)

        self.assertEqual(self.claim_then(night_now), "carried")
        self.assertEqual(self.sent, [])
        self.assertIsNone(EgressNotice.objects.get().batch_id)
        self.assertIsNone(EgressPushBatch.objects.exclude(state=GATHERING).get().send_date)


class RealMidnightTests(PushTestCase):
    """A claim made just before local midnight whose send runs after it, on
    the real clock (no mocked dates): the push never goes under the old date."""

    def zone_ending_today_in(self, seconds):
        """A fixed-offset zone in which the local day ends ``seconds`` from now."""
        now = timezone.now()
        utc_secs = now.hour * 3600 + now.minute * 60 + now.second + now.microsecond / 1e6
        offset = ((86400 - seconds) - utc_secs) % 86400
        if offset >= 43200:
            offset -= 86400
        return dt_timezone(timedelta(seconds=round(offset, 3)))

    def run_across(self, delay):
        self.tz = self.zone_ending_today_in(1.5)
        start = timezone.now()
        self.new("weather", start - timedelta(minutes=20))
        EgressPushBatch.objects.update(due_at=start - timedelta(minutes=1))
        real = push._send

        def slow(pk, skew):
            time.sleep(delay)
            return real(pk, skew)

        with mock.patch("hub.quiet_hours.night_window", return_value=(0, 0)), \
                mock.patch.object(push, "_send", side_effect=slow):
            return push.tick()

    def test_send_after_midnight_carries_over(self):
        self.assertEqual(self.run_across(2.5), "carried")
        self.assertEqual(self.sent, [])
        batch = EgressPushBatch.objects.exclude(state=GATHERING).get()
        self.assertIsNone(batch.send_date)  # never attempted: yesterday's slot is freed
        self.assertIsNone(EgressNotice.objects.get().batch_id)
        self.assertTrue(EgressPushBatch.objects.filter(state=GATHERING).exists())  # waits for today's push

    def test_negative_control_send_before_midnight_goes(self):
        self.assertEqual(self.run_across(0), "sent")
        self.assertEqual(len(self.sent), 1)


class DnsWhileOffTests(PushTestCase):
    def test_dns_notice_raised_while_off_never_pushes(self):
        EgressState.objects.update_or_create(pk=1, defaults={"reporting": False})
        notices.dns_changed("leak", now=at(3, 12))
        n = EgressNotice.objects.get()
        self.assertFalse(n.pushable)
        self.assertFalse(EgressPushBatch.objects.exists())
        EgressState.objects.update_or_create(pk=1, defaults={"reporting": True})
        self.assertEqual(push.tick(at(3, 12, 16)), "idle")
        self.assertEqual(self.sent, [])

    def test_negative_control_dns_notice_while_on_pushes(self):
        notices.dns_changed("leak", now=at(3, 12))
        self.assertTrue(EgressNotice.objects.get().pushable)
        self.assertEqual(push.tick(at(3, 12, 16)), "sent")
