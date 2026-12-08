"""M5 H2 §9.15 / §11: ``appliances_quiesce`` (pause connector control before a rollback) and the ``paused``
reason (P1): who hears it, and how each open command ends.

The real-broker cases (parked before preflight, a permit already issued, a late ack) are
``test_seam_e2e.QuiesceSeamTests``; the rehearsal against the real stack runs after review.
"""
import io
from datetime import timedelta
from unittest import mock

from django.core.management import call_command
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from appliances.control import common, consumer, pipeline, push, quiesce, results
from appliances.models import Command, CommandAttempt

from . import h2_rig
from .test_seam_e2e import SeamBase


class PauseTests(SeamBase):
    def test_pause_keeps_the_first_time_and_only_off_clears_it(self):
        first = quiesce.pause("a")
        self.assertEqual(quiesce.pause("b"), first)
        pipeline.startup_sweep()  # a hub start (the rollback procedure restarts it on purpose)
        pipeline.sweep()
        self.assertTrue(quiesce.is_paused())
        self.assertTrue(quiesce.resume())
        self.assertFalse(quiesce.is_paused())
        self.assertFalse(quiesce.resume())

    def test_end_open_ends_each_kind_as_planned(self):
        # 1. accepted, no attempt yet
        waiting = self.feed()
        # 2. handed off, no permit (parked before preflight)
        sending, _a = h2_rig.sending(self.install, self.feeder, user_id=self.admin.pk)
        # 3. a permit issued
        permitted, b = h2_rig.sending(self.install, self.feeder, user_id=self.admin.pk)
        Command.objects.filter(pk=permitted.pk).update(permit_attempt=b.pk)
        quiesce.pause("test")
        counts = quiesce.end_open()
        self.assertEqual(counts, {"not_sent": 1, "not_confirmed": 1, "refused": 1})
        for cmd, state, reason in ((waiting, common.REFUSED, "writes_disabled"),
                                   (sending, common.REFUSED, "writes_disabled"),
                                   (permitted, common.TIMED_OUT, "")):
            with self.subTest(state=state):
                row = Command.objects.get(pk=cmd.pk)
                self.assertEqual((row.state, row.reason or "", row.cause), (state, reason, quiesce.PAUSED))
        self.assertEqual(CommandAttempt.objects.get(command_id=sending.pk).outcome, common.NOT_SENT)
        self.assertEqual(CommandAttempt.objects.get(command_id=permitted.pk).outcome, common.UNCERTAIN)
        self.assertEqual(quiesce.end_open(), {"not_sent": 0, "not_confirmed": 0, "refused": 0})  # idempotent

    def test_negative_control_unpaused_nothing_is_refused_for_it(self):
        cmd = self.feed()
        self.seam.send(cmd)
        self.assertEqual(self.vendor.writes, [1])
        self.assertEqual(Command.objects.get(pk=cmd.pk).cause, "")

    def test_paused_refuses_accept_claim_and_handoff(self):
        claimed_later = self.feed()
        quiesce.pause("test")
        self.addCleanup(quiesce.resume)
        refused = h2_seam_accept(self)
        self.assertEqual((refused.state, refused.reason, refused.cause),
                         (common.REFUSED, "writes_disabled", quiesce.PAUSED))
        self.seam.send(claimed_later)  # accepted before the pause, claimed after it
        self.assertEqual(Command.objects.get(pk=claimed_later.pk).reason, "writes_disabled")
        self.assertEqual(self.vendor.writes, [])

    def test_the_command_and_off(self):
        out = io.StringIO()
        call_command("appliances_quiesce", stdout=out)
        self.assertTrue(quiesce.is_paused())
        self.assertIn("Appliance control paused", out.getvalue())
        out = io.StringIO()
        call_command("appliances_quiesce", "--off", stdout=out)
        self.assertFalse(quiesce.is_paused())
        self.assertEqual(out.getvalue().strip(), "Appliance control is on.")


def h2_seam_accept(test):
    from . import h2_seam

    return h2_seam.accept_feed(test.feeder, test.admin)


class ReasonsTests(SeamBase):
    """P1 and the reviewer's note: ``paused`` reaches only an install generation that negotiated reason
    set 2; everyone else (older SDKs, another generation) hears ``writes_disabled``."""

    def paused_command(self, gen):
        cmd, _a = h2_rig.sending(self.install, self.feeder, install_id=self.install.pk, via="page",
                                 confirmation=True, user_id=self.admin.pk)
        Command.objects.filter(pk=cmd.pk).update(install_gen=gen)
        quiesce.pause("test")
        self.addCleanup(quiesce.resume)
        quiesce.end_open()
        return Command.objects.get(pk=cmd.pk)

    def pushed(self, cmd):
        sent = []
        with mock.patch("broker.events_bridge.send_to_install",
                        side_effect=lambda pk, gen, topic, body: sent.append((gen, body))):
            push._queue(cmd.pk)
        self.assertEqual(len(sent), 1)
        return sent[0][1]["reason"]

    def test_a_generation_that_said_reasons_2_hears_paused(self):
        consumer.record_reasons(self.install.pk, 7, 2)
        cmd = self.paused_command(7)
        self.assertEqual(self.pushed(cmd), "paused")

    def test_a_generation_that_never_said_hears_writes_disabled(self):
        cmd = self.paused_command(7)
        self.assertEqual(self.pushed(cmd), "writes_disabled")

    def test_negative_control_reasons_2_from_another_generation_doesnt_count(self):
        consumer.record_reasons(self.install.pk, 6, 2)  # the install's earlier token generation
        cmd = self.paused_command(7)
        self.assertEqual(self.pushed(cmd), "writes_disabled")
        consumer.record_reasons(self.install.pk, 7, 2)
        self.assertEqual(self.pushed(cmd), "paused")

    def test_a_levels_only_rise_and_are_capped_at_the_hubs(self):
        consumer.record_reasons(self.install.pk, 7, 2)
        consumer.record_reasons(self.install.pk, 7, 1)
        self.assertEqual(consumer.reasons_for(self.install.pk, 7), 2)
        self.install.auth = (8, None)  # the caller's token generation, as broker.rpc sets it
        self.assertEqual(consumer._reasons(self.install, {"reasons": 99}), results.REASONS_LEVEL)
        self.assertEqual(consumer.reasons_for(self.install.pk, 8), results.REASONS_LEVEL)

    def test_the_reasons_field_is_validated(self):
        self.install.auth = (8, None)
        for bad in (True, 0, -1, "2", 1.5):
            with self.subTest(bad=bad), self.assertRaises(Exception):
                consumer._reasons(self.install, {"reasons": bad})
        self.assertEqual(consumer._reasons(self.install, {}), 1)

    def test_a_writes_disabled_that_isnt_the_pause_is_never_paused(self):
        cmd = Command(reason="writes_disabled", cause="")
        self.assertEqual(results.wire_reason(cmd, 2), "writes_disabled")


class NoticeTests(SeamBase):
    """§11 copy on the admin pages: one amber notice, no command name, the time when known."""

    def page(self, name):
        c = Client()
        c.force_login(self.admin)
        resp = c.get(reverse(name))
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()

    def test_connectors_and_appliances_show_the_notice_only_while_paused(self):
        for name in ("appliances_connectors", "appliances"):
            with self.subTest(name):
                self.assertNotIn("Appliance control is paused", self.page(name))
        quiesce.pause("test")
        self.addCleanup(quiesce.resume)
        for name in ("appliances_connectors", "appliances"):
            with self.subTest(name):
                html = self.page(name)
                self.assertIn("Appliance control is paused", html)
                self.assertIn("Apps, voice and guests can't change appliances right now.", html)
                self.assertIn("fa-circle-pause", html)
                self.assertNotIn("appliances_quiesce", html)
                self.assertNotIn("--off", html)
                # The time is its own muted line, "Paused at <time>", never joined with a dot.
                self.assertRegex(html, r'hub tools\.</span><span class="bdh-paused-at">Paused at [^<·]+</span>')
                self.assertNotIn("· Paused", html)

    def test_the_time_is_left_out_when_unknown(self):
        quiesce.pause("test")
        self.addCleanup(quiesce.resume)
        with mock.patch.object(quiesce, "notice", return_value={"at": ""}):
            html = self.page("appliances_connectors")
        self.assertIn("Appliance control is paused", html)
        self.assertNotIn("Paused at", html)

    def test_a_guest_never_sees_it(self):
        quiesce.pause("test")
        self.addCleanup(quiesce.resume)
        resp = Client().get(reverse("appliances_connectors"))
        self.assertNotIn(b"Appliance control is paused", resp.content)

    def test_guest_result_words_never_name_the_hub(self):
        """The class: every writes_disabled a guest can read (paused or the in-hub gate), with or without the
        appliance, reads red "Not sent" + the guest line, and no shown field names the hub."""
        for cause in ("paused", ""):
            for appliance in (None, self.feeder):
                for guest in (True, False):
                    if not guest and cause != "paused":
                        continue  # an admin's in-hub-gate refusal keeps its admin words
                    with self.subTest(cause=cause, appliance=bool(appliance), guest=guest):
                        cmd = Command(state="refused", reason="writes_disabled", cause=cause, control="feed",
                                      value=1, via="page", issued_at=timezone.now(), settled_at=timezone.now(),
                                      send_by=timezone.now() + timedelta(seconds=1))
                        d = results.to_dict(cmd, appliance, device="pet feeder", guest=guest)
                        self.assertEqual((d["icon"], d["words"], d["tone"], d["detail"]),
                                         ("x", "Not sent", "bad", results.PAUSED_GUEST))
                        shown = " ".join((d["words"], d["detail"])).lower()
                        for word in ("hub", "maintenance", "rollback"):
                            self.assertNotIn(word, shown)

    def test_negative_control_the_sdk_head_names_the_hub(self):
        from bdh_sdk import appliances as ap

        self.assertIn("hub", ap.result_text("refused", "writes_disabled").words.lower())
