"""M8a-1 (f): the view revision and the live hints (plan §2.4).

- the database keeps them: every table the view reads has the feed trigger, and the view reads no other table
  for what it shows (the class test); a rolled-back writer or savepoint leaves no rev and no pending hint;
- each install is told only what it may see by itself under its effective cap: two installs get their own
  keys, a guest-capped app never gets an unshared appliance, a revoked one gets "*";
- every grant, share and unshare change and every accepted command (any path) bumps the rev, and the next
  authorize sees it even when the push was dropped;
- the flusher: coalescing, the generation pin, a row merged into while sending survives, rows written while
  it was down go out on start;
- delivery (r1): decided and sent under the guest list and install locks, so a revocation waits for a send in
  flight and a named hint never outlives the share; cleared only after the app took it (a refusal, a timeout,
  a crash before the send and a token change in flight keep it); an install that could read appliances before
  a change is told even when the change took its last appliance permission;
- one lock order for PendingChange (ViewRev first): a report and a real uninstall can't deadlock;
- a transaction notes each appliance once, however many of its rows it writes.
"""
import re
import threading
import time
from datetime import timedelta
from unittest import mock

import requests
from django.db import connection, transaction
from django.db.models import F
from django.db.models.signals import post_delete
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from appliances import feed
from appliances.control import pipeline
from appliances.models import (OPEN, Appliance, AuthEpoch, Binding, Command, CommandAttempt, CurrentValue,
                               FeedTouch,
                               Incident, PendingChange, ViewRev)
from broker import events_bridge, visitor
from broker.models import AppInstall
from broker.tests.base import make_install, manifest, reset_broker

from .base import appliance, approved_mapping, supervisor_runs_admitted
from .test_app_view import ViewBase
from .test_consumer import HISTORY, READ, consumer_install, session_for, set_shares
from .test_control import CLIMATE, CTRL_ROLES, CTRL_SPEC, FAKE, StubTransport, control_connector

PG = connection.vendor == "postgresql"


def rev():
    feed.settle()
    return int(ViewRev.objects.filter(pk=1).values_list("rev", flat=True).first() or 0)


def pending(install):
    feed.settle()
    return PendingChange.objects.filter(install_id=install.pk).values("keys", "all_keys", "rev").first()


class FeedBase(ViewBase):
    def setUp(self):
        if not PG:
            self.skipTest("the feed is kept by Postgres triggers")
        super().setUp()
        feed.settle()
        PendingChange.objects.all().delete()
        patcher = mock.patch.object(events_bridge, "push_now", side_effect=self.push)
        patcher.start()
        self.addCleanup(patcher.stop)

    def push(self, row, generation, topic, data):
        self.pushed.append((row.pk, generation, topic, data))
        return True

    def value(self, v, key="heater"):
        a = Appliance.objects.get(key=key)
        CurrentValue.objects.update_or_create(appliance=a, sensor="upper_tank_temp",
                                              defaults={"value": v, "observed_at": timezone.now(),
                                                        "source": "esphome"})

    def hints(self):
        """What a flush sends now: ``{install pk: data}`` (the send itself is patched by ConsumerBase)."""
        feed.settle()
        self.pushed.clear()
        feed.flush()
        return {pk: data for pk, _gen, topic, data in self.pushed if topic == feed.TOPIC}


class TriggerCoverageTests(FeedBase):
    """The class test: a table the view reads that the feed doesn't watch would be a change no app hears of."""

    #: Read for who is asking, not for what is shown: a change to them never changes a view.
    EXEMPT = {"appliances_viewrev", "django_session", "auth_user", "broker_ticketuse", "broker_issuedgeneration",
              "appliances_authepoch"}

    def test_every_table_the_view_reads_is_watched(self):
        """With every branch the view has taken: controls ready (gate open, approved, a reading, the link up),
        so the caps it reads from the attempts are read too (r1 M3)."""
        from appliances.control import ui

        CurrentValue.objects.update_or_create(appliance=self.heater, sensor="mode_setting",
                                              defaults={"value": "eco", "observed_at": timezone.now(),
                                                        "source": "esphome"})
        links = mock.patch.object(ui, "links", side_effect=lambda pairs, timeout=1.0: {
            a.pk: (ui.OK, CLIMATE) for a, _role in pairs})
        links.start()
        self.addCleanup(links.stop)
        Incident.objects.create(appliance=self.heater, family="fault", severity="problem", state=OPEN,
                                headline="Fault", opened_at=timezone.now())
        Incident.objects.create(appliance=None, family="hub", severity="check", state=OPEN, headline="Hub",
                                opened_at=timezone.now())
        gsk = session_for(None)
        set_shares(("home_appliances", "rheem_hpwh"), [self.install])
        guest = {"ticket": self.read_ticket(sk=gsk, user=None), "vid": visitor.vid(gsk)}
        read = set()
        with CaptureQueriesContext(connection) as q:
            self.ok("view", {})
            self.ok("view", self.as_admin(detail=True, key="heater"))
            self.ok("view", self.as_admin())
            self.ok("view", guest)
            self.ok("authorize", {"op": "view", "key": "heater", **self.as_admin()})
        for sql in (x["sql"] for x in q.captured_queries):
            read |= set(re.findall(r'(?:FROM|JOIN)\s+"([a-z0-9_]+)"', sql))
        self.assertIn("appliances_currentvalue", read)  # the capture works
        self.assertIn("appliances_commandattempt", read)  # the controls-ready branch was taken
        self.assertEqual(read - feed.WATCHED - self.EXEMPT, set())

    def test_every_watched_table_has_the_trigger(self):
        from importlib import import_module

        mig = import_module("appliances.migrations.0012_feed")
        self.assertEqual({t for t, _fn in mig.TRIGGERS}, set(feed.WATCHED))
        with connection.cursor() as cur:
            cur.execute("SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                        "WHERE t.tgname = 'appliances_feed' AND NOT t.tgisinternal")
            self.assertEqual({r[0] for r in cur.fetchall()}, set(feed.WATCHED))


class RevTests(FeedBase):
    def test_a_value_change_bumps_once_per_transaction(self):
        before = rev()
        with transaction.atomic():
            self.value(1)
            self.value(2)
        self.assertEqual(rev(), before + 1)
        self.assertEqual(pending(self.app), {"keys": ["heater"], "all_keys": False, "rev": before + 1})

    def test_a_writer_raising_after_its_touch_leaves_nothing(self):
        before = rev()
        with self.assertRaises(RuntimeError), transaction.atomic():
            self.value(7)
            Appliance.objects.filter(key="heater").update(remove_requested_at=timezone.now())
            raise RuntimeError("after the touch")
        self.assertEqual(rev(), before)
        self.assertIsNone(pending(self.app))
        self.assertFalse(FeedTouch.objects.exists())

    def test_an_identity_edit_is_keyed_but_a_removal_is_everything(self):
        Appliance.objects.filter(key="heater").update(name="Tank")
        self.assertEqual(pending(self.app)["keys"], ["heater"])
        PendingChange.objects.all().delete()
        Appliance.objects.filter(key="heater").update(remove_requested_at=timezone.now())
        self.assertTrue(pending(self.app)["all_keys"])

    def test_a_hub_incident_is_the_hub_key(self):
        Incident.objects.create(appliance=None, family="hub", severity="check", state=OPEN, headline="Hub",
                                opened_at=timezone.now())
        self.assertEqual(pending(self.app)["keys"], [feed.HUB])

    def test_only_installs_that_ask_for_appliances_are_queued(self):
        other = consumer_install("weather", perms=("alerts",))
        self.value(4)
        self.assertIsNotNone(pending(self.app))
        self.assertIsNone(pending(other))

    def test_an_attempt_is_its_commands_appliance(self):
        """The caps the view shows count attempts: a change to one is its command's appliance (r1 M3)."""
        cmd = pipeline.accept(self.heater, "mode", "eco", user=self.admin)
        pipeline.dispatch(cmd.pk, StubTransport())
        self.assertTrue(CommandAttempt.objects.filter(command_id=cmd.pk).exists())
        for change in (lambda: CommandAttempt.objects.filter(command_id=cmd.pk).update(outcome="uncertain"),
                       lambda: CommandAttempt.objects.filter(command_id=cmd.pk).delete()):
            feed.settle()
            PendingChange.objects.all().delete()
            change()
            self.assertEqual(pending(self.app)["keys"], ["heater"])

    def test_a_multi_sensor_report_notes_its_appliance_once(self):
        """The de-dupe (r1 L6): the second and later rows of one appliance in a transaction don't look it up or
        note it again."""
        for i in range(12):
            CurrentValue.objects.update_or_create(appliance=self.heater, sensor=f"s{i}", defaults={
                "value": i, "observed_at": timezone.now(), "source": "esphome"})
        feed.settle()
        PendingChange.objects.all().delete()

        def lookups():
            with connection.cursor() as cur:
                cur.execute("SELECT coalesce(seq_scan, 0) + coalesce(idx_scan, 0) FROM pg_stat_xact_user_tables "
                            "WHERE relname = 'appliances_appliance'")
                return cur.fetchone()[0]

        before = lookups()
        for row in CurrentValue.objects.filter(appliance=self.heater, sensor__startswith="s"):
            CurrentValue.objects.filter(pk=row.pk).update(value=row.value + 100)
        self.assertLessEqual(lookups() - before, 1)
        self.assertEqual(list(FeedTouch.objects.values_list("key", flat=True)), ["heater"])
        self.assertEqual(pending(self.app)["keys"], ["heater"])
        before = lookups()  # the fold cleared the marks: the next change is noted again
        CurrentValue.objects.filter(appliance=self.heater, sensor="s0").update(value=7)
        self.assertEqual(lookups() - before, 1)
        self.assertEqual(pending(self.app)["keys"], ["heater"])

    def test_a_savepoint_rolled_back_takes_its_marks_with_it(self):
        with transaction.atomic():
            try:
                with transaction.atomic():
                    self.value(2)
                    raise RuntimeError
            except RuntimeError:
                pass
            self.value(3)  # noted again: the mark went with the savepoint
            self.assertEqual(list(FeedTouch.objects.values_list("key", flat=True)), ["heater"])

    def test_the_save_stamp_alone_is_nothing(self):
        before = rev()
        AppInstall.objects.filter(pk=self.app.pk).update(updated=timezone.now())
        self.assertEqual(rev(), before)


class AuthorityChangeTests(FeedBase):
    """Each grant change, share change and unshare bumps the rev; the next authorize sees it with the push
    dropped (the push is only a hint)."""

    def authorized_rev(self):
        return self.ok("authorize", {"op": "view", **self.as_admin()})["rev"]

    def check_bumps(self, change):
        events_bridge.push_now.side_effect = lambda *a: False  # every push refused
        seen = self.authorized_rev()
        change()
        feed.settle()
        self.assertGreater(self.authorized_rev(), seen)
        self.assertTrue(pending(self.app)["all_keys"])

    def test_a_grant_change(self):
        from broker import services

        self.check_bumps(lambda: services.set_permissions("home_appliances", [READ, HISTORY]))

    def test_a_share_and_an_unshare(self):
        from hub import guest_access

        self.check_bumps(lambda: set_shares(("home_appliances",), ()))
        PendingChange.objects.all().delete()
        self.check_bumps(lambda: guest_access.share_connector(self.install.pk, True, by="test"))
        PendingChange.objects.all().delete()
        self.check_bumps(lambda: guest_access.share_connector(self.install.pk, False, by="test"))

    def test_units_and_time_zone(self):
        from hub_settings.models import AppSetting

        self.check_bumps(lambda: AppSetting.objects.update_or_create(
            app_id="hub", key="units", defaults={"value": "imperial"}))
        PendingChange.objects.all().delete()
        self.check_bumps(lambda: AppSetting.objects.update_or_create(
            app_id="hub", key="location", defaults={"value": {"timezone": "America/Vancouver"}}))


class CommandTests(FeedBase):
    """A command accepted through any path bumps the rev: the Command row's own trigger is the choke point."""

    def test_every_accept_path(self):
        paths = {
            "hub ui": lambda: pipeline.accept(self.heater, "mode", "eco", user=self.admin),
            "app broker": lambda: self.command(request_id="feed-1"),
            "any row": lambda: Command.objects.filter(appliance_id=self.heater.pk).update(label="x"),
        }
        for name, accept in paths.items():
            with self.subTest(path=name):
                PendingChange.objects.all().delete()
                before = rev()
                accept()
                self.assertGreater(rev(), before)
                self.assertIn("heater", pending(self.app)["keys"])


class HintTests(FeedBase):
    def test_two_installs_each_get_only_their_own_keys(self):
        """The filter is the install's own ticketless view: each is told the keys it may read, no other."""
        reader = consumer_install("reader", perms=(READ,))
        appliance(self.install, key="pump", name="Pump")  # a name with no appliance behind it is dropped (r2 H1)
        mine = {self.app.pk: {"heater"}, reader.pk: {"pump"}}
        feed.settle()
        PendingChange.objects.filter(install_id__in=mine).delete()
        for pk in mine:
            PendingChange.objects.create(install_id=pk, keys=["heater", "pump"], rev=rev())
        with mock.patch("appliances.control.view.viewable", side_effect=lambda fresh, who, key: (
                who.cls is None and key in mine[fresh.pk])):
            got = self.hints()
        self.assertEqual(got[self.app.pk]["keys"], ["heater"])
        self.assertEqual(got[reader.pk]["keys"], ["pump"])

    def test_an_install_that_may_not_read_it_is_told_nothing(self):
        reader = consumer_install("reader", perms=(READ,))
        self.hints()  # its install: "*"
        self.value(5)
        got = self.hints()
        self.assertEqual((got[self.app.pk]["keys"], got[reader.pk]["keys"]), (["heater"], ["heater"]))
        AppInstall.objects.filter(pk=reader.pk).update(granted_permissions=[])
        self.hints()  # its revocation: "*"
        self.value(6)
        got = self.hints()
        self.assertIn(self.app.pk, got)
        self.assertNotIn(reader.pk, got)
        self.assertFalse(PendingChange.objects.filter(install_id=reader.pk).exists())

    def test_a_report_only_connector_gets_no_hints(self):
        """Recipients are installs that may read appliances (read, history, control), never a connector
        that only reports (f2 ruling); a reader still gets them, for named and for "*" changes alike."""
        self.assertIn("appliances.report", AppInstall.objects.get(pk=self.install.pk).requested_permissions)
        self.hints()
        for change in (lambda: self.value(31), lambda: set_shares(("home_appliances",), ())):
            change()
            feed.settle()
            self.assertFalse(PendingChange.objects.filter(install_id=self.install.pk).exists())
            got = self.hints()
            self.assertIn(self.app.pk, got)
            self.assertNotIn(self.install.pk, got)
        for perm in ("appliances.history:water_heater/1", "appliances.control:water_heater/1"):
            other = consumer_install(perm.split(":")[0].split(".")[1], perms=(perm,))
            self.hints()  # its install: "*"
            set_shares(("home_appliances", perm), ())  # a guest-list change: "*" to every recipient
            self.assertEqual(self.hints().get(other.pk, {}).get("keys"), feed.ALL, perm)

    def test_a_revoked_install_gets_everything(self):
        AppInstall.objects.filter(pk=self.app.pk).update(granted_permissions=[])
        self.assertEqual(self.hints()[self.app.pk]["keys"], feed.ALL)

    def test_a_guest_capped_app_never_gets_an_unshared_appliance(self):
        set_shares(("home_appliances",), ())  # the app usable by guests; the connector's data not shared
        self.hints()
        for change in (lambda: self.value(8),
                       lambda: Incident.objects.create(appliance=self.heater, family="fault", severity="problem",
                                                       state=OPEN, headline="F", opened_at=timezone.now()),
                       lambda: Incident.objects.create(appliance=None, family="hub", severity="check",
                                                       state=OPEN, headline="Hub", opened_at=timezone.now())):
            change()
            self.assertNotIn(self.app.pk, self.hints())
        set_shares(("home_appliances", "rheem_hpwh"), [self.install])
        self.hints()
        self.value(9)
        self.assertEqual(self.hints()[self.app.pk]["keys"], ["heater"])

    def test_a_hub_incident_is_everything_for_an_uncapped_app(self):
        Incident.objects.create(appliance=None, family="hub", severity="check", state=OPEN, headline="Hub",
                                opened_at=timezone.now())
        self.assertEqual(self.hints()[self.app.pk]["keys"], feed.ALL)

    def test_coalesced_and_pinned_to_the_generation(self):
        self.value(10)
        self.value(11)
        Appliance.objects.filter(key="heater").update(name="Tank")
        feed.settle()
        self.pushed.clear()
        feed.flush()
        mine = [p for p in self.pushed if p[0] == self.app.pk]
        self.assertEqual(len(mine), 1)
        self.app.refresh_from_db()
        self.assertEqual(mine[0][1], self.app.generation)
        self.assertEqual(mine[0][3], {"rev": rev(), "keys": ["heater"]})
        self.assertFalse(PendingChange.objects.exists())

    def test_a_change_merged_while_sending_is_kept(self):
        self.value(12)
        feed.settle()

        def send(*a):
            self.value(13)  # lands between the read and the clear
            feed.settle()
            return True

        events_bridge.push_now.side_effect = send
        feed.flush()
        self.assertTrue(PendingChange.objects.filter(install_id=self.app.pk).exists())

    def test_a_refused_send_keeps_the_row(self):
        self.value(14)
        events_bridge.push_now.side_effect = lambda *a: False
        feed.settle()
        feed.flush()
        self.assertTrue(PendingChange.objects.filter(install_id=self.app.pk).exists())

    def test_a_disabled_install_is_cleared_unsent(self):
        self.value(15)
        AppInstall.objects.filter(pk=self.app.pk).update(enabled=False)
        self.assertNotIn(self.app.pk, self.hints())
        self.assertFalse(PendingChange.objects.filter(install_id=self.app.pk).exists())


class DeliveryTests(FeedBase):
    """r1: what a hint names is decided under the locks revocations take, and a row is cleared only once the
    app took it."""

    def guest_capped_and_shared(self):
        set_shares(("home_appliances", "rheem_hpwh"), [self.install])
        self.hints()

    def test_a_named_hint_after_an_unshare_is_everything_or_nothing(self):
        """A named key queued before a same-generation unshare never goes out by name (H1)."""
        self.guest_capped_and_shared()
        gen = AppInstall.objects.get(pk=self.app.pk).generation
        self.value(20)
        feed.settle()
        from hub import guest_access

        guest_access.share_connector(self.install.pk, False, by="test")
        self.assertEqual(AppInstall.objects.get(pk=self.app.pk).generation, gen)
        self.assertEqual(self.hints()[self.app.pk]["keys"], feed.ALL)  # the unshare's own "*"
        # The same named row with the unshare's "*" not merged in (as an old image would leave it):
        PendingChange.objects.create(install_id=self.app.pk, keys=["heater"], rev=rev())
        self.assertNotIn(self.app.pk, self.hints())
        self.assertFalse(PendingChange.objects.filter(install_id=self.app.pk).exists())

    def test_a_check_it_cannot_finish_says_everything(self):
        self.value(21)
        with mock.patch("appliances.control.view.viewable", side_effect=RuntimeError("no")):
            self.assertEqual(self.hints()[self.app.pk]["keys"], feed.ALL)

    def test_kept_until_the_app_took_it(self):
        """A refusal, a timeout and a crash (a restart) before the send each keep the row; the next flush sends
        it and only then clears it (M4)."""
        for name, fail in (("refused", lambda *a: False), ("timeout", requests.Timeout("deadline")),
                           ("restart before the send", RuntimeError("stopped"))):
            with self.subTest(name):
                self.value(22)
                events_bridge.push_now.side_effect = fail
                self.assertEqual(self.hints(), {})
                self.assertTrue(PendingChange.objects.filter(install_id=self.app.pk).exists())
                events_bridge.push_now.side_effect = self.push
                self.assertEqual(self.hints()[self.app.pk]["keys"], ["heater"])
                self.assertFalse(PendingChange.objects.filter(install_id=self.app.pk).exists())

    def test_a_token_change_in_flight_holds_it_and_the_new_token_sends_it(self):
        self.value(23)
        AppInstall.objects.filter(pk=self.app.pk).update(settings_pending=True)
        self.assertNotIn(self.app.pk, self.hints())
        self.assertTrue(PendingChange.objects.filter(install_id=self.app.pk).exists())
        gen = AppInstall.objects.get(pk=self.app.pk).generation
        AppInstall.objects.filter(pk=self.app.pk).update(settings_pending=False, generation=gen + 1)
        self.hints()
        sent = [p for p in self.pushed if p[0] == self.app.pk]
        self.assertEqual([p[1] for p in sent], [gen + 1])
        self.assertFalse(PendingChange.objects.filter(install_id=self.app.pk).exists())

    def test_dropping_the_last_appliance_permission_still_says_everything(self):
        """A manifest update that takes the install's last appliance permission (requested and granted) tells
        it "*" (M5): the recipients are those before the change as well as after."""
        self.hints()
        row = AppInstall.objects.get(pk=self.app.pk)
        row.requested_permissions = row.granted_permissions = ["alerts"]
        row.save(update_fields=["requested_permissions", "granted_permissions", "updated"])
        self.assertTrue(pending(self.app)["all_keys"])
        self.assertEqual(self.hints()[self.app.pk]["keys"], feed.ALL)
        self.value(24)  # and from then on, nothing
        self.assertNotIn(self.app.pk, self.hints())


class StatusTests(FeedBase):
    """f2 (plan §2.10): what a tile's status line depends on (a verdict, an incident) invalidates it, for the
    roles that can see the appliance, once per row; a reading alone doesn't. An app the supervisor reports
    asleep gets no push: its row is cleared and, when its status may have changed, the hub asks for a wake."""

    def setUp(self):
        super().setUp()
        feed._status_done.clear()
        self.addCleanup(feed._status_done.clear)
        self.invalidated = []
        patcher = mock.patch("hub.status.invalidate", side_effect=self.record)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.hints()
        self.invalidated.clear()

    def record(self, app_ids, reason="", modes=None):
        self.invalidated.append((tuple(app_ids), modes))
        return list(app_ids)

    def roles(self):
        """The roles the next flush invalidates for the Appliances app: [modes, ...]."""
        self.invalidated.clear()
        self.hints()
        return [modes for ids, modes in self.invalidated if self.app.app_id in ids]

    def status_keys(self):
        feed.settle()
        return PendingChange.objects.filter(install_id=self.app.pk).values_list("status_keys", flat=True).first()

    def incident(self, appliance=True, **kw):
        return Incident.objects.create(appliance=self.heater if appliance else None, family="fault",
                                       severity="problem", state=OPEN, headline="F", opened_at=timezone.now(), **kw)

    def test_a_reading_alone_changes_no_status(self):
        self.value(40)
        self.assertEqual(self.status_keys(), [])
        self.assertEqual(self.roles(), [])

    def test_a_verdict_change_invalidates_the_roles_that_see_it(self):
        Appliance.objects.filter(key="heater").update(verdict="problem")
        self.assertEqual(self.status_keys(), ["heater"])
        self.assertEqual(self.roles(), [(None, "admin")])  # not shared with guests: admins only
        set_shares(("home_appliances", "rheem_hpwh"), [self.install])
        self.hints()
        Appliance.objects.filter(key="heater").update(verdict="ok")
        self.assertEqual(self.roles(), [(None, "admin", "guest")])

    def test_incident_changes_a_status_line_shows(self):
        """Opening, acknowledging, changing severity and closing each count; a headline edit doesn't."""
        inc = self.incident()
        self.assertEqual(self.status_keys(), ["heater"])
        self.hints()
        for name, change, counts in (
                ("headline", dict(headline="G"), False),
                ("acknowledged", dict(acknowledged_at=timezone.now()), True),
                ("severity", dict(severity="check"), True),
                ("hidden", dict(hidden=True), True),
                ("closed", dict(state="closed"), True)):
            with self.subTest(name):
                Incident.objects.filter(pk=inc.pk).update(**change)
                self.assertEqual(self.status_keys(), ["heater"] if counts else [])
                self.hints()
        inc.delete()
        self.assertEqual(self.status_keys(), ["heater"])

    def test_the_hubs_own_incident_is_admins_only(self):
        self.incident(appliance=False)
        self.assertEqual(self.status_keys(), [feed.HUB])
        self.assertEqual(self.roles(), [(None, "admin")])

    def test_everything_invalidates_every_role(self):
        set_shares(("home_appliances",), ())
        self.assertTrue(pending(self.app)["all_keys"])
        self.assertEqual(self.roles(), [None])

    def test_once_per_row_however_many_retries(self):
        Appliance.objects.filter(key="heater").update(verdict="problem")
        events_bridge.push_now.side_effect = lambda *a: False
        self.assertEqual(len(self.roles()), 1)
        self.assertEqual(self.roles(), [])  # the same row again: sent again, not invalidated again
        Appliance.objects.filter(key="heater").update(verdict="ok")  # a new rev
        self.assertEqual(len(self.roles()), 1)

    def asleep(self):
        p = mock.patch.object(feed, "_asleep", side_effect=lambda fresh: fresh.pk == self.app.pk)
        p.start()
        self.addCleanup(p.stop)

    def wake_scope(self):
        from broker.models import WakeState

        row = WakeState.objects.filter(install_id=self.app.pk).first()
        return None if row is None else (row.deferred_until is not None, row.deferred_scope)

    def test_a_sleeping_app_is_cleared_unsent_and_a_wake_asked_for(self):
        """Through the real ``broker.wake``: the wake is scoped to the key that changed."""
        self.asleep()
        self.value(41)  # a reading: nothing for its tile
        self.assertNotIn(self.app.pk, self.hints())
        self.assertFalse(PendingChange.objects.filter(install_id=self.app.pk).exists())
        self.assertIsNone(self.wake_scope())
        Appliance.objects.filter(key="heater").update(verdict="problem")
        self.assertNotIn(self.app.pk, self.hints())
        self.assertFalse(PendingChange.objects.filter(install_id=self.app.pk).exists())
        self.assertEqual(self.wake_scope(), (True, {feed.WAKE_CHECK: ["heater"]}))

    def test_a_wake_only_for_what_the_app_may_see_by_itself(self):
        """r1 H2, the live-hint rule for wakes: a guest-capped app never wakes for an unshared appliance, nor
        for the hub's own incident; nor for a change to its own view ("*") by itself (r2 H1)."""
        set_shares(("home_appliances",), ())  # guests can use the app; the heater's data isn't shared
        self.hints()
        self.asleep()
        for name, change in (("verdict", lambda: Appliance.objects.filter(key="heater").update(verdict="problem")),
                             ("incident", self.incident),
                             ("hub incident", lambda: self.incident(appliance=False))):
            with self.subTest(name):
                change()
                self.hints()
                self.assertFalse(PendingChange.objects.filter(install_id=self.app.pk).exists())
                self.assertIsNone(self.wake_scope())
        set_shares(("home_appliances",), [self.install])  # its view changed: "*", invalidated, no wake
        self.invalidated.clear()
        self.hints()
        self.assertIn(((self.app.app_id,), None), self.invalidated)
        self.assertIsNone(self.wake_scope())
        Appliance.objects.filter(key="heater").update(verdict="ok")  # now shared: a key it sees
        self.hints()
        self.assertEqual(self.wake_scope(), (True, {feed.WAKE_CHECK: ["heater"]}))

    def test_a_keyless_change_invalidates_but_wakes_nobody(self):
        """r2 H1, the class: whatever raises "*" alone (an unrelated install's update, a mapping change of an
        appliance the app isn't shared, a guest-list change, a grant) invalidates the tile and never asks a
        wake; the wake needs a status key the app may see. Each sleeping recipient: the uncapped admin app
        and a guest-capped one."""
        from appliances.models import Mapping

        self.assertTrue(Mapping.objects.filter(appliance=self.heater).exists())  # approved in setUp
        capped = consumer_install("guestview", perms=(READ,))
        set_shares(("home_appliances", "guestview"), ())  # both guest-capped; the heater unshared
        other = consumer_install("weather", perms=("alerts",))
        self.hints()
        p = mock.patch.object(feed, "_asleep", side_effect=lambda fresh: fresh.pk in (self.app.pk, capped.pk))
        p.start()
        self.addCleanup(p.stop)
        from broker.models import WakeState

        cases = (
            ("an unrelated install's update", lambda: AppInstall.objects.filter(pk=other.pk).update(
                enabled=False)),  # a real change (a save stamp alone notes nothing)
            ("a mapping change of an unshared appliance", lambda: Mapping.objects.filter(
                appliance=self.heater).update(approved_at=None)),
            ("a guest-list change", lambda: set_shares(("home_appliances", "guestview", "weather"), ())),
            ("a grant change", lambda: AppInstall.objects.filter(pk=capped.pk).update(
                granted_permissions=[READ, HISTORY])),
        )
        for name, change in cases:
            with self.subTest(name):
                WakeState.objects.all().delete()
                self.invalidated.clear()
                change()
                feed.settle()
                rows = dict(PendingChange.objects.filter(install_id__in=(self.app.pk, capped.pk))
                            .values_list("install_id", "all_keys"))
                self.assertTrue(rows and all(rows.values()), name)  # "*" alone
                self.hints()
                woke = {a for ids, _m in self.invalidated for a in ids}
                self.assertTrue(woke & {self.app.app_id, capped.app_id}, name)  # invalidated
                self.assertFalse(PendingChange.objects.filter(install_id__in=(self.app.pk, capped.pk)).exists())
                self.assertFalse(WakeState.objects.exists(), name)

    def test_the_wake_and_the_clear_are_one_transaction(self):
        """r1 M5: a failure handing over the wake keeps the row (it is tried again), never a cleared row
        with no wake."""
        from broker import wake

        self.asleep()
        Appliance.objects.filter(key="heater").update(verdict="problem")
        feed.settle()
        with mock.patch.object(wake, "request", side_effect=RuntimeError("db gone")):
            with self.assertRaises(RuntimeError):
                feed._before(self.app.pk)
        self.assertTrue(PendingChange.objects.filter(install_id=self.app.pk).exists())
        self.assertIsNone(self.wake_scope())
        self.assertTrue(feed._before(self.app.pk))
        self.assertFalse(PendingChange.objects.filter(install_id=self.app.pk).exists())
        self.assertEqual(self.wake_scope(), (True, {feed.WAKE_CHECK: ["heater"]}))

    def test_a_row_that_moved_on_is_neither_cleared_nor_woken_for(self):
        from broker import wake

        Appliance.objects.filter(key="heater").update(verdict="problem")
        feed.settle()

        def moved(fresh):  # a newer change lands between the read and the clear
            PendingChange.objects.filter(install_id=self.app.pk).update(rev=F("rev") + 1)
            return True

        with mock.patch.object(feed, "_asleep", side_effect=moved), mock.patch.object(wake, "request") as asked:
            self.assertTrue(feed._before(self.app.pk))
        asked.assert_not_called()
        self.assertTrue(PendingChange.objects.filter(install_id=self.app.pk).exists())

    def test_the_scope_check_at_wake_time(self):
        """``wake_scope_ok`` is what ``broker.wake`` asks when the wake runs: an unshare, a lost grant or a
        removed appliance since the request leaves nothing to wake for."""
        self.assertTrue(feed.wake_scope_ok(self.app, ["heater"]))
        self.assertFalse(feed.wake_scope_ok(self.app, [feed.ALL]))  # never a cause by itself (r2 H1)
        self.assertTrue(feed.wake_scope_ok(self.app, [feed.HUB]))
        self.assertFalse(feed.wake_scope_ok(self.app, ["nope"]))
        set_shares(("home_appliances",), ())  # now guest-capped, heater unshared
        self.assertFalse(feed.wake_scope_ok(self.app, ["heater"]))
        self.assertFalse(feed.wake_scope_ok(self.app, [feed.HUB]))
        self.assertFalse(feed.wake_scope_ok(self.app, ["nope", feed.ALL]))
        set_shares(("home_appliances",), [self.install])
        self.assertTrue(feed.wake_scope_ok(self.app, ["heater"]))
        AppInstall.objects.filter(pk=self.app.pk).update(granted_permissions=[])
        self.app.refresh_from_db()
        self.assertFalse(feed.wake_scope_ok(self.app, ["heater", feed.ALL]))

    def test_a_wake_revoked_before_it_runs_starts_nothing(self):
        """End to end: the scoped wake is asked, the heater is unshared, the wake runs and is dropped."""
        from broker import supervisor, wake

        set_shares(("home_appliances",), [self.install])
        self.hints()
        self.asleep()
        Appliance.objects.filter(key="heater").update(verdict="problem")
        self.hints()
        # Revoked before the wake runs (the share change's own "*" isn't handed over yet: this is the
        # window between the two).
        set_shares(("home_appliances",), ())
        with mock.patch.object(wake, "_why_not", return_value=(None, {})), \
                mock.patch.object(wake, "_static_why_not", return_value=None), \
                mock.patch.object(supervisor, "start") as start:
            out = wake.run_due(now=timezone.now() + timedelta(seconds=wake.WINDOW + 1))
        start.assert_not_called()
        self.assertIn((self.app.app_id, "out_of_scope"), out)

    def test_asleep_only_when_the_supervisor_says_so(self):
        from broker import lifecycle, remote, supervisor

        with mock.patch.object(remote, "can_sleep", return_value=True), \
                mock.patch.object(lifecycle, "known_running", return_value=False):
            for view, asleep in (({"running": False}, True), ({"running": True}, False), (None, False),
                                 (supervisor.SupervisorError("down"), False), ({}, False)):
                with self.subTest(view=view), mock.patch.object(supervisor, "running_view",
                                                                 side_effect=[view]):
                    self.assertEqual(feed._asleep(self.app), asleep)
            with mock.patch.object(lifecycle, "known_running", return_value=True), \
                    mock.patch.object(supervisor, "running_view") as asked:
                self.assertFalse(feed._asleep(self.app))
                asked.assert_not_called()


@override_settings(BDH_DEVICE_WRITE_HOSTS=FAKE)
class LockBase(TransactionTestCase):
    """Two real connections."""

    def setUp(self):
        if not PG:
            self.skipTest("Postgres only")
        feed._misses.clear()
        reset_broker()
        self.addCleanup(reset_broker)
        supervisor_runs_admitted(self, spec=CTRL_SPEC)
        self.install = control_connector()
        self.heater = appliance(self.install)
        AuthEpoch.objects.get_or_create(appliance=self.heater)
        approved_mapping(self.heater, host="127.0.0.1", spec=CTRL_SPEC, roles=CTRL_ROLES)
        self.app = consumer_install("home_appliances", perms=(READ,))
        self.errors = []

    def value(self, v):
        CurrentValue.objects.update_or_create(appliance=self.heater, sensor="upper_tank_temp",
                                              defaults={"value": v, "observed_at": timezone.now(),
                                                        "source": "esphome"})

    def thread(self, fn):
        def run():
            try:
                fn()
            except Exception as exc:  # noqa: BLE001 - reported by the test
                self.errors.append(exc)
            finally:
                connection.close()
        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t

    def waiting_on_a_lock(self, pids, seconds=5.0):
        """True once one of backends ``pids`` waits on a lock; False if none does within ``seconds``."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            with connection.cursor() as cur:
                cur.execute("SELECT count(*) FROM pg_stat_activity WHERE pid = ANY(%s) AND wait_event_type = 'Lock'",
                            [list(pids)])
                if cur.fetchone()[0]:
                    return True
            time.sleep(0.05)
        return False


@override_settings(BDH_DEVICE_WRITE_HOSTS=FAKE)
class LockTests(LockBase):
    """r1 H1, M2."""

    def test_a_report_and_an_uninstall_do_not_deadlock(self):
        """The real uninstall holds its transaction open after deleting the install; a report's commit folds
        meanwhile (ViewRev, then the install's PendingChange); then the uninstall commits (its own fold). With
        the uninstall locking PendingChange before ViewRev this was a deadlock (M2)."""
        from broker import services, supervisor

        self.value(1)  # the app has a pending row
        self.assertTrue(PendingChange.objects.filter(install_id=self.app.pk).exists())
        deleted, go, pids = threading.Event(), threading.Event(), set()
        me = {}

        def paused(sender, instance, **kw):
            if threading.get_ident() == me.get("u") and instance.pk == self.app.pk:
                deleted.set()
                go.wait(15)

        post_delete.connect(paused, sender=AppInstall, weak=False)
        self.addCleanup(post_delete.disconnect, paused, sender=AppInstall)

        def uninstall():
            me["u"] = threading.get_ident()
            with mock.patch.object(supervisor, "delete_app", return_value={"deleted": True}), \
                    mock.patch.object(supervisor, "enabled", return_value=True):
                services.uninstall("home_appliances", appliances=services.KEEP)

        def report():
            with connection.cursor() as cur:
                cur.execute("SELECT pg_backend_pid()")
                pids.add(cur.fetchone()[0])
            with transaction.atomic():
                self.value(2)

        u = self.thread(uninstall)
        self.assertTrue(deleted.wait(15), self.errors)
        r = self.thread(report)
        r.join(5)  # with the old order it waits on the uninstall's PendingChange row
        blocked = r.is_alive()
        go.set()
        u.join(30)
        r.join(30)
        self.assertEqual(self.errors, [])
        self.assertFalse(blocked, "the report's commit waited on the uninstall")
        self.assertFalse(AppInstall.objects.filter(pk=self.app.pk).exists())
        self.assertFalse(PendingChange.objects.filter(install_id=self.app.pk).exists())  # the orphan dropped

    def test_a_revocation_waits_for_a_hint_in_flight(self):
        """The unshare orders against a send in flight (H1): it waits, then its own "*" follows."""
        from hub import guest_access

        set_shares(("home_appliances", "rheem_hpwh"), [self.install])
        PendingChange.objects.all().delete()
        self.value(3)
        in_send, release, sent, pids = threading.Event(), threading.Event(), [], set()

        def push(row, generation, topic, data):
            sent.append(data)
            in_send.set()
            release.wait(15)
            return True

        def unshare():
            with connection.cursor() as cur:
                cur.execute("SELECT pg_backend_pid()")
                pids.add(cur.fetchone()[0])
            guest_access.share_connector(self.install.pk, False, by="test")

        with mock.patch.object(events_bridge, "push_now", side_effect=push):
            d = self.thread(lambda: feed.deliver(self.app.pk))
            self.assertTrue(in_send.wait(15), self.errors)
            u = self.thread(unshare)
            waited = self.waiting_on_a_lock(pids)
            release.set()
            d.join(30)
            u.join(30)
            self.assertEqual(self.errors, [])
            self.assertTrue(waited, "the unshare didn't wait for the send in flight")
            self.assertEqual(sent, [{"rev": sent[0]["rev"], "keys": ["heater"]}])  # decided before the unshare
            sent.clear()
            feed.deliver(self.app.pk)
        self.assertEqual([d["keys"] for d in sent], [feed.ALL])



def _pid():
    with connection.cursor() as cur:
        cur.execute("SELECT pg_backend_pid()")
        return cur.fetchone()[0]


@override_settings(BDH_DEVICE_WRITE_HOSTS=FAKE)
class VisibilityFenceTests(LockBase):
    """r2 H1, the class: every write that can hide an appliance from a guest-capped app, raced against a
    named hint paused after its check, before its send. Either the write waits and the name goes out before
    it commits, or the name doesn't go out. Without the fence (the negative control) the name leaks."""

    def setUp(self):
        super().setUp()
        set_shares(("home_appliances", "rheem_hpwh"), [self.install])  # guest-capped; the heater shared
        PendingChange.objects.all().delete()
        self.publisher = self.install.publisher

    # Each hides the heater from the capped app (the guest projection), as the hub does it.
    def unbind(self):
        from appliances import bindings
        bindings.end(Appliance.objects.get(pk=self.heater.pk), Binding.ADMIN)

    def rebind(self):
        from .base import connector_install
        other = connector_install("econet2")
        Binding.objects.filter(appliance_id=self.heater.pk, until__isnull=True).update(install=other,
                                                                                       app_id="econet2")

    def remove_request(self):
        from appliances import remove
        remove.mark(Appliance.objects.get(pk=self.heater.pk))

    def delete(self):
        Appliance.objects.filter(pk=self.heater.pk).delete()

    def publisher_change(self):
        AppInstall.objects.filter(pk=self.install.pk).update(publisher="someone-else")

    WRITERS = ("unbind", "rebind", "remove_request", "delete", "publisher_change")

    def race(self, writer):
        """Deliver a named hint; once it has decided (in the send), run ``writer`` on another connection.
        Returns (what was sent, whether the write had committed before the send returned)."""
        self.value(5)
        in_send, release, sent, pids, done = threading.Event(), threading.Event(), [], set(), threading.Event()

        def push(row, generation, topic, data):
            if row.pk != self.app.pk:
                return True
            sent.append(data)
            in_send.set()
            release.wait(15)
            return True

        def write():
            pids.add(_pid())
            with transaction.atomic():
                getattr(self, writer)()
            done.set()

        with mock.patch.object(events_bridge, "push_now", side_effect=push):
            d = self.thread(lambda: feed.deliver(self.app.pk))
            self.assertTrue(in_send.wait(15), self.errors)
            w = self.thread(write)
            end = time.monotonic() + 3
            while time.monotonic() < end and not done.is_set() and not self.waiting_on_a_lock(pids, 0.05):
                pass
            committed = done.is_set()
            release.set()
            d.join(30)
            w.join(30)
        self.assertEqual(self.errors, [])
        return sent, committed

    def test_every_hiding_write_waits_for_a_named_hint_in_flight(self):
        for writer in self.WRITERS:
            with self.restored(), self.subTest(writer):
                sent, committed = self.race(writer)
                self.assertEqual([d["keys"] for d in sent], [["heater"]])  # decided before the write
                self.assertFalse(committed, f"{writer} committed while the hint naming the heater was in flight")
                after = []
                with mock.patch.object(events_bridge, "push_now",
                                       side_effect=lambda *a: (a[0].pk != self.app.pk or after.append(a[3])) or True):
                    feed.deliver(self.app.pk)
                self.assertEqual([d["keys"] for d in after], [feed.ALL])  # its "*" follows, never the name

    def restored(self):
        from contextlib import contextmanager

        @contextmanager
        def cm():
            try:
                yield
            finally:
                self.tearDown_case()
        return cm()

    def tearDown_case(self):
        """Back to the shared, bound heater for the next writer."""
        Appliance.objects.filter(key="heater").delete()
        AppInstall.objects.filter(app_id="econet2").delete()
        AppInstall.objects.filter(pk=self.install.pk).update(publisher=self.publisher)
        self.install.refresh_from_db()
        self.heater = appliance(self.install)
        AuthEpoch.objects.get_or_create(appliance=self.heater)
        approved_mapping(self.heater, host="127.0.0.1", spec=CTRL_SPEC, roles=CTRL_ROLES)
        set_shares(("home_appliances", "rheem_hpwh"), [self.install])
        PendingChange.objects.all().delete()

    def test_without_the_fence_the_name_leaks(self):
        """The negative control: the same race with delivery not taking the fence."""
        for writer in self.WRITERS:
            with self.restored(), self.subTest(writer), mock.patch.object(feed, "VISIBILITY_FENCE", False):
                sent, committed = self.race(writer)
                self.assertTrue(committed, writer)
                self.assertEqual([d["keys"] for d in sent], [["heater"]])  # named after it was hidden

    def test_every_hiding_write_takes_the_fence(self):
        """The trigger side of the class, cheaply: each writer holds the heater's fence exclusively."""
        for writer in self.WRITERS:
            with self.restored(), self.subTest(writer):
                pk = self.heater.pk
                with transaction.atomic():
                    getattr(self, writer)()
                    with connection.cursor() as cur:
                        cur.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = "
                                    "pg_backend_pid() AND classid = %s AND objid = %s AND mode = 'ExclusiveLock'",
                                    [feed.VISIBILITY_CLASS, pk % 2147483647])
                        self.assertEqual(cur.fetchone()[0], 1, writer)

    def test_a_key_that_moved_to_another_appliance_goes_as_everything(self):
        """The heater is replaced under the same key while delivery waits for the old one's fence: the name
        can't be vouched for (the new one was never fenced), so "*"."""
        self.value(13)
        held, go = threading.Event(), threading.Event()

        def replace():
            with transaction.atomic():
                Appliance.objects.filter(pk=self.heater.pk).delete()
                Appliance.objects.create(key="heater", type=self.heater.type, name="Another")  # the key moved
                held.set()
                go.wait(15)

        sent = []

        def let_it_commit(_seconds):
            go.set()
            t.join(15)

        with self.restored():
            t = self.thread(replace)
            self.assertTrue(held.wait(15), self.errors)
            with mock.patch.object(feed.time, "sleep", side_effect=let_it_commit), \
                    mock.patch.object(events_bridge, "push_now",
                                      side_effect=lambda *a: (a[0].pk != self.app.pk or sent.append(a[3])) or True):
                feed.deliver(self.app.pk)
            self.assertEqual(self.errors, [])
            self.assertEqual([d["keys"] for d in sent], [feed.ALL])

    def test_a_reading_does_not_take_the_fence(self):
        with transaction.atomic():
            self.value(8)
            with connection.cursor() as cur:
                cur.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid() "
                            "AND classid = %s", [feed.VISIBILITY_CLASS])
                self.assertEqual(cur.fetchone()[0], 0)


@override_settings(BDH_DEVICE_WRITE_HOSTS=FAKE)
class WakeHandoffTests(VisibilityFenceTests):
    """r2 H2, the class: every revocation (each write that hides the heater from the guest-capped app, an
    unshare and a lost grant) raced against a scoped wake at both hand-offs. During the supervisor read
    (no lock held yet): the hand-off sees it and starts nothing. After the scope check: the write waits and
    the start is handed off before it commits. Without the hand-off locks and the fences (the negative
    control) the write commits between the check and the start."""

    def unshare(self):
        from hub import guest_access
        guest_access.share_connector(self.install.pk, False, by="test")

    def revoke(self):
        AppInstall.objects.filter(pk=self.app.pk).update(granted_permissions=[])

    WRITERS = VisibilityFenceTests.WRITERS + ("unshare", "revoke")
    # Only the writers and their reset are shared; the delivery tests run once, in VisibilityFenceTests.
    test_every_hiding_write_waits_for_a_named_hint_in_flight = None
    test_without_the_fence_the_name_leaks = None
    test_every_hiding_write_takes_the_fence = None
    test_a_key_that_moved_to_another_appliance_goes_as_everything = None
    test_a_reading_does_not_take_the_fence = None

    def tearDown_case(self):
        AppInstall.objects.filter(pk=self.app.pk).update(granted_permissions=[READ])
        super().tearDown_case()

    def wake(self, on_read=None, after_scope=None):
        """One scoped wake for the heater, through ``broker.wake._wake``. Returns (outcome, [whether the
        write had committed when the start was handed off])."""
        from broker import supervisor, wake

        starts = []

        def read(app_id, **kw):
            if on_read:
                on_read()
            return {"running": False, "desired": "idle"}

        with mock.patch.object(wake, "_static_why_not", side_effect=lambda i, g: None if i else "not_installed"), \
                mock.patch.object(supervisor, "get_app", side_effect=read), \
                mock.patch.object(supervisor, "health", return_value={"healthy": True}), \
                mock.patch.object(supervisor, "start", side_effect=lambda *a, **kw: starts.append(
                    self.done.is_set()) or {}), \
                mock.patch.object(wake, "_after_scope", after_scope), \
                mock.patch("hub.status.pull"):
            _app, outcome = wake._wake(self.app.pk, None, "appliances_changed", 0, {feed.WAKE_CHECK: ["heater"]})
        return outcome, starts

    def writer(self, name):
        self.done, pids = threading.Event(), set()

        def write():
            pids.add(_pid())
            with transaction.atomic():
                getattr(self, name)()
            self.done.set()
        return write, pids

    def test_a_revocation_during_the_supervisor_read_is_seen(self):
        for name in self.WRITERS:
            with self.restored(), self.subTest(name):
                write, _pids = self.writer(name)
                outcome, starts = self.wake(on_read=lambda: self.thread(write).join(30))
                self.assertEqual(self.errors, [])
                self.assertTrue(self.done.is_set())
                self.assertEqual((outcome, starts), ("out_of_scope", []), name)

    def race_after_scope(self, name):
        write, pids = self.writer(name)
        seen = {}

        def paused():
            w = self.thread(write)
            end = time.monotonic() + 3
            while time.monotonic() < end and not self.done.is_set() and not self.waiting_on_a_lock(pids, 0.05):
                pass
            seen["w"] = w

        outcome, starts = self.wake(after_scope=paused)
        seen["w"].join(30)
        self.assertEqual(self.errors, [])
        self.assertTrue(self.done.is_set())  # it commits in the end
        return outcome, starts

    def test_a_revocation_after_the_scope_check_waits_for_the_hand_off(self):
        for name in self.WRITERS:
            with self.restored(), self.subTest(name):
                outcome, starts = self.race_after_scope(name)
                self.assertEqual((outcome, starts), ("woken", [False]), f"{name} committed before the start")
                self.assertFalse(feed.wake_scope_ok(AppInstall.objects.get(pk=self.app.pk), ["heater"]))

    def test_without_the_hand_off_locks_a_revocation_slips_in(self):
        """The negative control: the same race with no hand-off locks and no visibility fence."""
        from broker import wake

        for name in self.WRITERS:
            with self.restored(), self.subTest(name), mock.patch.object(wake, "HANDOFF_LOCKS", False), \
                    mock.patch.object(feed, "VISIBILITY_FENCE", False):
                outcome, starts = self.race_after_scope(name)
                self.assertEqual((outcome, starts), ("woken", [True]), name)  # started after it was revoked

    def test_a_busy_fence_keeps_the_claim(self):
        """A writer holding the heater's fence past the hand-off's wait: "busy", nothing started, the claim
        kept for a retry after its lease (not dropped, not finished)."""
        from broker import wake
        from broker.models import WakeState

        held, release = threading.Event(), threading.Event()

        def hold():
            with transaction.atomic():
                with connection.cursor() as cur:
                    cur.execute("SELECT pg_advisory_xact_lock(%s, %s)", [feed.VISIBILITY_CLASS, self.heater.pk])
                held.set()
                release.wait(15)

        h = self.thread(hold)
        self.assertTrue(held.wait(15))
        try:
            now = timezone.now()
            wake.request(self.app, "appliances_changed", now=now, scope={feed.WAKE_CHECK: ["heater"]})
            self.done = threading.Event()
            from broker import supervisor
            with mock.patch.object(wake, "_static_why_not", return_value=None), \
                    mock.patch.object(supervisor, "get_app", return_value={"running": False, "desired": "idle"}), \
                    mock.patch.object(supervisor, "start") as start:
                self.assertEqual(wake.run_due(now=now), [(self.app.app_id, "busy")])
            start.assert_not_called()
            state = WakeState.objects.get(install_id=self.app.pk)
            self.assertIsNotNone(state.claim)
            self.assertGreater(state.claimed_until, now)
        finally:
            release.set()
            h.join(30)


@override_settings(BDH_DEVICE_WRITE_HOSTS=FAKE)
class ConnectorFenceTests(LockBase):
    """r3 H1: a raw rebind of the heater to connector D while D's authority (its publisher) changes. Both
    writers in flight, a named hint paused in its send, each commit order: the name never goes out under an
    authority that is gone by the time it is sent. Without the connector fence it does."""

    def setUp(self):
        super().setUp()
        from .test_control import IMAGE
        m = manifest(id="econet2", name="EcoNet 2", kind="connector", appliance_types=[self.heater.type], tiles=[],
                     hooks=[], settings=[], settings_pages=[], permissions=["appliances.report"])
        self.d = make_install("econet2", manifest=m, runtime=AppInstall.CONTAINER, manifest_fetched_at=timezone.now(),
                              manifest_image=IMAGE, publisher="blackdiamondhub", admitted_image=IMAGE)
        set_shares(("home_appliances", "rheem_hpwh"), [self.install, self.d])  # capped; both connectors shared
        PendingChange.objects.all().delete()

    def visible_now(self):
        """Whether the capped app may see the heater in what is committed now."""
        from appliances.control import view
        return view.viewable(AppInstall.objects.get(pk=self.app.pk), view.Principal(), "heater")

    def scenario(self, first):
        """``first``: which writer is let commit first ("publisher" or "rebind"). Returns (sent keys, whether
        the heater was still visible when the paused send was let go)."""
        self.assertTrue(self.visible_now())
        self.value(40)
        opened, go_pub, pub_done, rebind_done = (threading.Event() for _ in range(4))
        in_send, release, sent = threading.Event(), threading.Event(), []

        def publisher():
            with transaction.atomic():
                AppInstall.objects.filter(pk=self.d.pk).update(publisher="someone-else")
                opened.set()
                go_pub.wait(15)
            pub_done.set()

        def rebind():
            with transaction.atomic():
                Binding.objects.filter(appliance_id=self.heater.pk, until__isnull=True).update(
                    install=self.d, app_id="econet2")
            rebind_done.set()

        def push(row, generation, topic, data):
            if row.pk == self.app.pk:
                sent.append(data["keys"])
                in_send.set()
                release.wait(15)
            return True

        p = self.thread(publisher)
        self.assertTrue(opened.wait(15), self.errors)
        r = self.thread(rebind)
        rebind_done.wait(1.0)  # with the fence it waits for the publisher change
        with mock.patch.object(events_bridge, "push_now", return_value=True):
            feed.flush()  # what is pending now (without the fence, the rebind's own "*") has gone
        self.value(41)  # a reading: the next hint names the heater
        with mock.patch.object(events_bridge, "push_now", side_effect=push):
            d = self.thread(lambda: feed.deliver(self.app.pk))
            in_send.wait(3)
            if first == "publisher":
                go_pub.set()
                pub_done.wait(3)
                rebind_done.wait(1.0)
            else:
                rebind_done.wait(1.0)
                go_pub.set()
                pub_done.wait(3)
            visible = self.visible_now()  # everything that could commit meanwhile has
            release.set()
            go_pub.set()
            for t in (d, p, r):
                t.join(30)
        self.assertEqual(self.errors, [])
        return sent, visible

    def test_the_name_never_goes_out_under_a_gone_authority(self):
        for first in ("publisher", "rebind"):
            with self.subTest(first):
                sent, visible = self.scenario(first)
                self.assertEqual(sent, [["heater"]])  # decided under the authority it had (connector C) ...
                self.assertTrue(visible, first)  # ... and still had when it was let go
                self.reset()

    def test_without_the_connector_fence_the_name_leaks(self):
        """The negative control: the connector fence made a no-op for the test (restored after)."""
        from importlib import import_module
        mig = import_module("appliances.migrations.0012_feed")
        with connection.cursor() as cur:
            cur.execute("CREATE OR REPLACE FUNCTION appliances_connector_fence(pk bigint, exclusive boolean) "
                        "RETURNS void LANGUAGE plpgsql AS $$ BEGIN RETURN; END $$")
        try:
            sent, visible = self.scenario("publisher")
        finally:
            with connection.cursor() as cur:
                cur.execute(mig.FUNCTIONS)
        self.assertEqual(sent, [["heater"]])
        self.assertFalse(visible)  # named after D's authority was gone: the leak

    def reset(self):
        Appliance.objects.filter(key="heater").delete()
        AppInstall.objects.filter(pk=self.d.pk).update(publisher="blackdiamondhub")
        self.heater = appliance(self.install)
        AuthEpoch.objects.get_or_create(appliance=self.heater)
        approved_mapping(self.heater, host="127.0.0.1", spec=CTRL_SPEC, roles=CTRL_ROLES)
        set_shares(("home_appliances", "rheem_hpwh"), [self.install, self.d])
        PendingChange.objects.all().delete()

    def connector_locks(self):
        with connection.cursor() as cur:
            cur.execute("SELECT objid, mode FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid() "
                        "AND classid = %s ORDER BY objid", [feed.CONNECTOR_CLASS])
            return cur.fetchall()

    def test_raw_and_bulk_binding_writes_take_the_connector_fence(self):
        old, new = self.install.pk, self.d.pk
        with transaction.atomic():
            Binding.objects.filter(appliance_id=self.heater.pk, until__isnull=True).update(install=self.d,
                                                                                           app_id="econet2")
            self.assertEqual(self.connector_locks(), sorted([(old, "ShareLock"), (new, "ShareLock")]))
            transaction.set_rollback(True)
        spare = Appliance.objects.create(key="spare", type=self.heater.type, name="Spare")  # no connector yet
        b = Binding.objects.get(appliance_id=self.heater.pk, until__isnull=True)
        with transaction.atomic():
            b.pk, b.appliance, b.install, b.app_id = None, spare, self.d, "econet2"
            Binding.objects.bulk_create([b])
            self.assertEqual(self.connector_locks(), [(new, "ShareLock")])
            transaction.set_rollback(True)
        with transaction.atomic():
            AppInstall.objects.filter(pk=self.install.pk).update(publisher="someone-else")
            self.assertIn((old, "ExclusiveLock"), self.connector_locks())
            transaction.set_rollback(True)


@override_settings(BDH_DEVICE_WRITE_HOSTS=FAKE)
class BoundedDeliveryTests(LockBase):
    """r2 M2: a lock held elsewhere makes delivery give up quickly, keep the row and try again; the guest
    list is never held past the lock timeouts plus the push."""

    def setUp(self):
        super().setUp()
        PendingChange.objects.all().delete()
        self.value(9)
        self.assertTrue(PendingChange.objects.filter(install_id=self.app.pk).exists())

    def hold(self, sql, params):
        """Hold a lock on another connection until the returned release() is called."""
        held, go = threading.Event(), threading.Event()

        def run():
            with transaction.atomic():
                with connection.cursor() as cur:
                    cur.execute(sql, params)
                held.set()
                go.wait(30)

        t = self.thread(run)
        self.assertTrue(held.wait(10), self.errors)

        def release():
            go.set()
            t.join(30)
        return release

    def timed_flush(self):
        sent = []
        with mock.patch.object(events_bridge, "push_now",
                               side_effect=lambda *a: (a[0].pk != self.app.pk or sent.append(a[3])) or True):
            t = time.monotonic()
            feed.flush()
            return sent, time.monotonic() - t

    def guest_list_free(self):
        """True if the guest list can be locked FOR UPDATE at once (nothing holds it)."""
        from hub_settings.models import GuestShares
        try:
            with transaction.atomic():
                with connection.cursor() as cur:
                    cur.execute("SET LOCAL lock_timeout = '50ms'")
                list(GuestShares.objects.select_for_update().all())
            return True
        except Exception:  # noqa: BLE001 - a lock timeout
            return False

    def test_a_held_install_fence_or_row_gives_up_quickly_and_retries(self):
        from broker import fence
        cases = {
            "install fence": ("SELECT pg_advisory_xact_lock(%s, %s)", [fence.CLASS, self.app.pk]),
            "install row": ("SELECT id FROM broker_appinstall WHERE id = %s FOR UPDATE", [self.app.pk]),
        }
        for name, (sql, params) in cases.items():
            with self.subTest(name):
                release = self.hold(sql, params)
                try:
                    sent, took = self.timed_flush()
                    self.assertEqual(sent, [])
                    self.assertLess(took, 1.0)  # LOCK_TIMEOUT_MS, not the holder's time
                    self.assertTrue(PendingChange.objects.filter(install_id=self.app.pk).exists())
                    self.assertTrue(self.guest_list_free())  # released with everything else
                finally:
                    release()
                sent, _took = self.timed_flush()  # free again: it goes
                self.assertEqual([d["keys"] for d in sent], [["heater"]])
                self.value(10 + len(name))

    def test_a_busy_appliance_retries_then_goes_as_everything(self):
        release = self.hold("SELECT pg_advisory_xact_lock(%s, %s)", [feed.VISIBILITY_CLASS, self.heater.pk])
        try:
            for _ in range(feed.FENCE_MISSES - 1):
                sent, took = self.timed_flush()
                self.assertEqual(sent, [])  # not downgraded on a miss
                self.assertLess(took, 1.0)
                self.assertTrue(PendingChange.objects.filter(install_id=self.app.pk).exists())
            sent, _took = self.timed_flush()
            self.assertEqual([d["keys"] for d in sent], [feed.ALL])  # never the name it couldn't vouch for
        finally:
            release()
        self.value(11)
        sent, _took = self.timed_flush()
        self.assertEqual([d["keys"] for d in sent], [["heater"]])  # the count started over

    def test_the_guest_list_is_held_no_longer_than_the_timeouts_and_the_push(self):
        """A send that takes the whole PUSH_DEADLINE: an unshare waits for it, and not much longer."""
        from broker import remote
        from hub import guest_access

        in_send = threading.Event()

        def slow(row, generation, topic, data):
            in_send.set()
            time.sleep(remote.PUSH_DEADLINE)
            return True

        set_shares(("home_appliances", "rheem_hpwh"), [self.install])
        PendingChange.objects.all().delete()
        self.value(12)
        took = {}

        def unshare():
            in_send.wait(15)
            t = time.monotonic()
            guest_access.share_connector(self.install.pk, False, by="test")
            took["s"] = time.monotonic() - t

        with mock.patch.object(events_bridge, "push_now", side_effect=slow):
            u = self.thread(unshare)
            feed.deliver(self.app.pk)
            u.join(30)
        self.assertEqual(self.errors, [])
        bound = remote.PUSH_DEADLINE + 3 * feed.LOCK_TIMEOUT_MS / 1000 + feed.FENCE_WAIT + 1.0
        self.assertLess(took["s"], bound)

class CommitTests(TransactionTestCase):
    """Real commits: the fold runs at COMMIT, last, and a rolled-back transaction leaves nothing."""

    def setUp(self):
        if not PG:
            self.skipTest("Postgres only")
        self.app = consumer_install("home_appliances", perms=(READ,))
        self.a = Appliance.objects.create(key="tank", type="water_heater/1", name="Tank")
        PendingChange.objects.all().delete()

    def stored_rev(self):
        return int(ViewRev.objects.filter(pk=1).values_list("rev", flat=True).first() or 0)

    def test_commit_folds_and_rollback_does_not(self):
        before = self.stored_rev()
        with transaction.atomic():
            CurrentValue.objects.create(appliance=self.a, sensor="t", value=1, observed_at=timezone.now(),
                                        source="esphome")
            self.assertEqual(self.stored_rev(), before)  # not until commit
        self.assertEqual(self.stored_rev(), before + 1)
        self.assertEqual(PendingChange.objects.get(install_id=self.app.pk).keys, ["tank"])
        self.assertFalse(FeedTouch.objects.exists())
        with self.assertRaises(RuntimeError), transaction.atomic():
            CurrentValue.objects.filter(appliance=self.a).update(value=2)
            raise RuntimeError
        self.assertEqual(self.stored_rev(), before + 1)
        with transaction.atomic():
            try:
                with transaction.atomic():
                    CurrentValue.objects.filter(appliance=self.a).update(value=3)
                    raise RuntimeError
            except RuntimeError:
                pass
            Appliance.objects.filter(pk=self.a.pk).update(name="Big tank")
        self.assertEqual(self.stored_rev(), before + 2)
        self.assertFalse(FeedTouch.objects.exists())

    def test_rows_from_before_a_restart_go_out(self):
        CurrentValue.objects.create(appliance=self.a, sensor="t", value=1, observed_at=timezone.now(),
                                    source="esphome")
        sent = []
        with mock.patch.object(events_bridge, "push_now", side_effect=lambda row, *a: sent.append((row.pk, *a)) or True):
            feed.flush()
        self.assertEqual([(s[0], s[2], s[3]["keys"]) for s in sent], [(self.app.pk, feed.TOPIC, ["tank"])])
        self.assertFalse(PendingChange.objects.exists())

    def test_a_write_in_the_view_snapshot_fails_at_once(self):
        """Not a serialization failure at some later commit: the view's snapshot is read-only for its tables."""
        from django.db import DatabaseError

        from appliances.control import view

        with self.assertRaisesRegex(DatabaseError, "appliances feed"):
            with view.snapshot():
                CurrentValue.objects.create(appliance=self.a, sensor="t", value=1, observed_at=timezone.now(),
                                            source="esphome")
