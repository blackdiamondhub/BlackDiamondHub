"""Class tests for the eighth review round: HA writes are bound to the build
and token the supervisor runs (a rollback never inherits access), the CLI
rotates through the one rotation path, the gate's window is anchored to log
mode, Save stores the admin's selection exactly, ha.targets sits behind the
same fence as a write, a container's first call of any kind settles its swap,
and broker 0013 reverses only when it loses nothing."""
import datetime
import io
import json
import os
import tempfile
import time
from unittest import mock

from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase

from broker import ha_policy, leases, services, supervisor, tokens
from broker.models import (AppInstall, AuditEntry, HaDeclinedGrant, HaGateWaiver,
                           HaPickState, HaSceneApproval, HaTargetUse, IssuedGeneration)
from broker.ratelimit import limiter
from broker.tokens import authenticate, token_for

from .base import make_install, save_all, start_logging
from .test_ha_access import HALL, KITCHEN, LEGACY, AccessBase, v, version
from .test_ha_delta import token_of
from .test_ha_review import CallMixin
from .test_supervisor import supervisor_down_for

OLD_BUILD = "ghcr.io/blackdiamondhub/bdh-app-hello@sha256:" + "d" * 64
NEW_BUILD = "ghcr.io/blackdiamondhub/bdh-app-hello@sha256:" + "e" * 64


class BoundBase(CallMixin, AccessBase):
    def setUp(self):
        super().setUp()
        # The scoped-grant supervisor reports the catalog's current image for
        # the installed version (it doesn't change on its own rollback).
        self.sup.catalog_image_for = lambda app_id, ver: version(ver)["image"]

    def light(self, token, entity="light.kitchen"):
        return self.ha_call(token, "light", "turn_on", entity)

    def catalog_not_current(self):
        """The hub's catalog copy can't speak for a build now (#584): it waits."""
        aged = mock.patch("broker.catalog.confirmed_age", lambda: float("inf"))
        aged.start()
        self.addCleanup(aged.stop)

    def admit(self, image, publisher="blackdiamondhub"):
        """What appliances.bindings.admit_running records for the build that runs."""
        from broker.models import AdmittedBuild

        rec = self.record()
        AppInstall.objects.filter(pk=rec.pk).update(publisher=publisher, admitted_image=image)
        AdmittedBuild.objects.create(install_id=rec.pk, app_id="hello", image=image, publisher=publisher)

    def targets(self, token, domain="light", service="turn_on"):
        limiter.reset()
        resp = self.client.post("/_broker/rpc/ha.targets", json.dumps({"domain": domain, "service": service}),
                                content_type="application/json", SERVER_PORT="8099",
                                HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(resp.status_code, 200, resp.content)
        result = resp.json()["result"]
        return None if result is None else [t["entity_id"] for t in result]

    def promoted(self, old=(KITCHEN,), new=(KITCHEN, HALL)):
        """1.0.0 installed, then 2.0.0 promoted by its container's first call."""
        self.publish(v("1.0.0", *old))
        services.install("hello")
        self.publish(v("2.0.0", *new), v("1.0.0", *old))
        services.update_to("hello", approve=True)
        token = token_for(self.record())
        self.assertEqual(self.light(token, "light.kitchen").status_code, 200)
        self.assertIsNone(self.record().pending_access)
        return token

    def native_rollback(self):
        """The supervisor's own rollback to 1.0.0: same token, no PUT, and
        the hub's cached view of the app still says 2.0.0 (warm)."""
        supervisor.running_view("hello")
        self.sup.apps["hello"]["version"] = "1.0.0"

    def assert_no_writes(self, token, *entities):
        posted = len(self.ha.posted)
        for entity in entities:
            self.assertNotEqual(self.light(token, entity).status_code, 200, entity)
        self.assertEqual(len(self.ha.posted), posted)


# --- 1. a rollback never inherits access -------------------------------------------

class RunningBuildTests(BoundBase):
    def test_a_native_rollback_after_promotion_with_a_warm_cache_gets_no_writes(self):
        token = self.promoted()
        self.assertEqual(self.light(token, "light.hall").status_code, 200)  # the cache is warm now
        self.native_rollback()
        self.assert_no_writes(token, "light.hall", "light.kitchen")
        record = self.record()
        self.assertEqual(record.version, "1.0.0")
        self.assertEqual(ha_policy.current_grants(record), [])
        self.assertEqual(record.ha_image, version("1.0.0")["image"])
        self.assertTrue(AuditEntry.objects.filter(app_id="hello", op="ha.reconciled").exists())

    def test_the_same_version_on_an_older_build_gets_no_writes(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        token = token_for(self.record())
        self.assertEqual(self.light(token).status_code, 200)
        self.assertEqual(self.record().ha_image, version("1.0.0")["image"])
        # The supervisor restores an older build of 1.0.0 (same version, another digest).
        self.sup.image_for = lambda app_id, ver: OLD_BUILD
        self.assert_no_writes(token, "light.kitchen")
        record = self.record()
        self.assertEqual((record.version, record.ha_image), ("1.0.0", OLD_BUILD))
        self.assertEqual(ha_policy.current_grants(record), [])
        detail = json.loads(AuditEntry.objects.filter(op="ha.reconciled").latest("pk").detail)
        self.assertTrue(detail["build"])
        # The admin approves it again: then it writes, bound to that build.
        services.save_ha_access("hello", permissions=[KITCHEN])
        self.assertEqual(self.light(token).status_code, 200)

    def test_a_catalog_rebuild_of_the_same_version_is_adopted_once_the_hub_admits_it(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        token = token_for(self.record())
        self.assertEqual(self.light(token).status_code, 200)
        self.admit(self.record().ha_image)

        # The supervisor's own same-version rebuild: the catalog's image now. Its
        # head alone isn't the hub's admission: it waits (grants kept, no writes).
        self.sup.image_for = self.sup.catalog_image_for = lambda app_id, ver: NEW_BUILD
        self.assertEqual(self.reason(self.light(token)), "not_ready")
        self.assertEqual(ha_policy.current_grants(self.record()), [KITCHEN])
        # The hub admits it (appliances.bindings.admit_running): adopted, writes again.
        self.admit(NEW_BUILD)

        self.assertEqual(self.light(token).status_code, 200)
        self.assertEqual(self.record().ha_image, NEW_BUILD)
        self.assertTrue(AuditEntry.objects.filter(app_id="hello", op="ha.build_adopted").exists())

    def test_another_build_the_hub_cant_tie_to_the_catalog_waits(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        token = token_for(self.record())
        self.assertEqual(self.light(token).status_code, 200)
        self.sup.catalog_image_for = lambda app_id, ver: ""  # unknown
        self.sup.image_for = lambda app_id, ver: OLD_BUILD
        self.catalog_not_current()  # and the hub's own copy can't say what it is either
        self.assertEqual(self.reason(self.light(token)), "not_ready")
        self.assertEqual(ha_policy.current_grants(self.record()), [KITCHEN])  # nothing dropped on a guess

    def test_a_rollback_to_a_legacy_version_once_legacy_acceptance_is_off(self):
        token = self.promoted(old=(LEGACY,), new=(KITCHEN,))
        ha_policy.set_legacy_accept(False)
        resp = self.client.get("/_broker/level", SERVER_PORT="8099")
        self.assertEqual(resp.json()["legacy_ha"], False)  # what the supervisor asks before restoring
        self.native_rollback()  # an older supervisor did it anyway
        self.assert_no_writes(token, "light.hall", "light.kitchen")
        record = self.record()
        self.assertEqual((record.version, record.ha_held), ("1.0.0", []))
        self.assertNotIn(LEGACY, record.granted_permissions)

    def test_a_rollback_to_a_legacy_version_in_log_mode_gets_no_writes_either(self):
        token = self.promoted(old=(LEGACY,), new=(KITCHEN,))
        self.assertTrue(ha_policy.accepts_legacy())
        self.assertEqual(self.client.get("/_broker/level", SERVER_PORT="8099").json()["legacy_ha"], True)
        self.native_rollback()
        self.assert_no_writes(token, "light.hall")
        self.assertEqual(ha_policy.current_grants(self.record()), [])

    def test_the_level_route_leaves_legacy_out_when_it_cant_tell(self):
        with mock.patch.object(ha_policy, "accepts_legacy", side_effect=RuntimeError("db down")):
            body = self.client.get("/_broker/level", SERVER_PORT="8099").json()
        self.assertNotIn("legacy_ha", body)
        self.assertIn("hub_level", body)

    def test_a_token_the_supervisor_doesnt_run_is_unconfirmed(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        token = token_for(self.record())
        self.sup.apps["hello"]["token"] = "x" * 64  # the container runs another token
        self.assertEqual(self.reason(self.light(token)), "not_ready")

    def test_the_outage_grace_still_holds(self):
        # A legacy grant in log mode writes through a supervisor outage; a
        # scoped one is refused once the view is past its grace.
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        token = token_for(self.record())
        self.assertEqual(self.light(token).status_code, 200)
        with supervisor_down_for("hello", 300):
            self.assertEqual(self.reason(self.light(token)), "not_ready")
        self.assertEqual(self.light(token).status_code, 200)
        with supervisor_down_for("hello", 60):  # inside the grace
            self.assertEqual(self.light(token).status_code, 200)


# --- 5. ha.targets behind the same fence -------------------------------------------

class TargetsFenceTests(BoundBase):
    def test_targets_after_a_native_rollback_are_empty(self):
        token = self.promoted()
        self.assertEqual(sorted(self.targets(token)), ["light.hall", "light.kitchen"])
        self.native_rollback()
        self.assertEqual(self.targets(token), [])

    def test_targets_on_an_older_build_are_empty(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        token = token_for(self.record())
        self.assertEqual(self.targets(token), ["light.kitchen"])
        self.sup.image_for = lambda app_id, ver: OLD_BUILD
        self.assertEqual(self.targets(token), [])

    def test_targets_while_unconfirmed_are_empty(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        token = token_for(self.record())
        self.sup.catalog_image_for = lambda app_id, ver: ""
        self.sup.image_for = lambda app_id, ver: OLD_BUILD
        self.catalog_not_current()  # nothing says what OLD_BUILD is
        self.assertEqual(self.targets(token), [])
        self.assertEqual(ha_policy.current_grants(self.record()), [KITCHEN])

    def test_targets_mid_swap_follow_each_token(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        old = token_for(self.record())
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        services.update_to("hello", approve=True, wait=False)
        new = token_for(self.record())
        self.sup.status = "installing"
        self.assertEqual(self.targets(old), ["light.kitchen"])
        self.assertEqual(self.targets(new), [])

    def test_a_legacy_grant_in_log_mode_still_reads_as_none(self):
        self.publish(v("1.0.0", LEGACY))
        services.install("hello")
        self.assertIsNone(self.targets(token_for(self.record())))

    def test_refusal_names_need_the_running_build(self):
        self.ha.add("light.hall", friendly_name="Hall Light")
        self.publish(v("1.0.0", KITCHEN, HALL))
        services.install("hello")
        token = token_for(self.record())
        services.save_ha_access("hello", permissions=[KITCHEN, HALL])
        self.sup.catalog_image_for = lambda app_id, ver: ""
        self.sup.image_for = lambda app_id, ver: OLD_BUILD
        self.catalog_not_current()  # nothing says what OLD_BUILD is
        resp = self.light(token, "light.hall")
        self.assertEqual(resp.status_code, 403)
        self.assertNotEqual(resp.json()["error"].get("entity_name"), "Hall Light")
        record, gen = self.record(), self.record().generation
        self.assertTrue(ha_policy.controls(record, "light.hall", "ha", gen))
        self.assertFalse(ha_policy.controls(record, "light.hall", "ha", gen, running=False))

    def test_usage_rows_keep_only_validated_strings(self):
        app = make_install(app_id="frame", requested=["ha.call:switch.turn_on@switch.a"],
                           grants=["ha.call:switch.turn_on@switch.a"])
        ha_policy.record(app, kind="scoped", instance="ha", domain="switch/../x", service="turn on\n",
                         targets=("switch.a", "../etc", "switch.b?x=1", 7), would_refuse=True,
                         reason="Traceback: /secret/path")
        rows = list(HaTargetUse.objects.filter(app_id="frame").values_list("domain", "service", "target",
                                                                             "reason"))
        self.assertEqual(rows, [(ha_policy.INVALID, ha_policy.INVALID, "switch.a", ha_policy.INVALID)])


# --- 2. the CLI rotates through the one rotation path -------------------------------

class CliRotateTests(BoundBase):
    def test_rotate_after_an_abandoned_swap_never_reissues_its_generation(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        before = self.record().generation
        abandoned = tokens.next_generation("hello", before, image="")  # a swap that never finished
        dead = token_of("hello", abandoned)
        self.assertIsNone(authenticate(dead))
        with mock.patch.object(supervisor, "capabilities", return_value=supervisor.NEW):
            call_command("broker_app", "hello", "--rotate", stdout=io.StringIO())
        record = self.record()
        self.assertNotIn(record.generation, (before, abandoned))
        self.assertTrue(IssuedGeneration.objects.filter(app_id="hello", generation=record.generation).exists())
        self.assertIsNone(authenticate(dead))
        self.assertEqual(self.sup.apps["hello"]["token"], token_for(record))  # sent to the supervisor

    def test_rotate_refused_by_an_old_supervisor_changes_nothing(self):
        from django.core.management import CommandError

        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        before = self.record().generation
        with mock.patch.object(supervisor, "capabilities", return_value=supervisor.OLD):
            with self.assertRaisesMessage(CommandError, "the token wasn't changed"):
                call_command("broker_app", "hello", "--rotate", stdout=io.StringIO())
        self.assertEqual(self.record().generation, before)

    def test_rotate_of_an_external_app_never_reissues_a_generation(self):
        app = make_install(app_id="ext")
        abandoned = tokens.next_generation("ext", app.generation, image="")
        with mock.patch.object(supervisor, "capabilities", return_value=supervisor.NEW):
            call_command("broker_app", "ext", "--rotate", stdout=io.StringIO())
        self.assertNotIn(AppInstall.objects.get(app_id="ext").generation, (app.generation, abandoned))


# --- 4. Save stores the selection exactly ----------------------------------------------

class SaveSelectionTests(BoundBase):
    def test_unticking_an_existing_grant_records_a_decline(self):
        self.publish(v("1.0.0", KITCHEN, HALL))
        services.install("hello")
        services.save_ha_access("hello", permissions=[KITCHEN, HALL])
        self.assertEqual(sorted(self.access()), [HALL, KITCHEN])
        services.save_ha_access("hello", permissions=[KITCHEN])  # HALL unticked on Manage
        self.assertEqual(self.access(), [KITCHEN])
        self.assertEqual(list(HaDeclinedGrant.objects.values_list("permission", flat=True)), [HALL])
        # Kept through an update and a Save of the card as shown.
        self.publish(v("1.1.0", KITCHEN, HALL), v("1.0.0", KITCHEN, HALL))
        services.update_to("hello", approve=True)
        token = token_for(self.record())
        self.assertEqual(self.light(token).status_code, 200)
        services.save_ha_access("hello")
        self.assertEqual(self.access(), [KITCHEN])

    def test_reapprove_names_one_scene_on_one_instance(self):
        grants = ("ha.call:scene.turn_on@approve:scene", "ha.call:scene.turn_on@other:approve:scene")
        reach = {("ha", "scene.movie"): (["light.kitchen"], "h-ha"),
                 ("other", "scene.movie"): (["light.hall"], "h-other")}
        reader = lambda inst, scene: reach[(inst, scene)]  # noqa: E731
        with mock.patch("hub_settings.ha.exists", lambda i: i in ("ha", "other")):
            self.publish(v("1.0.0", *grants))
            services.install("hello")
            picks = {("ha", "approve:scene"): ["scene.movie"], ("other", "approve:scene"): ["scene.movie"]}
            services.save_ha_access("hello", picks=picks, reader_for=reader)
            hashes = lambda: dict(((a.instance, a.scene), a.members_hash)  # noqa: E731
                                  for a in HaSceneApproval.objects.all())
            self.assertEqual(hashes(), {("ha", "scene.movie"): "h-ha", ("other", "scene.movie"): "h-other"})
            reach[("ha", "scene.movie")] = (["light.kitchen", "light.x"], "h-ha-2")
            reach[("other", "scene.movie")] = (["light.hall", "light.y"], "h-other-2")
            # A bare id names no instance: nothing is reapproved.
            services.save_ha_access("hello", picks=picks, reader_for=reader, reapprove=["scene.movie"])
            self.assertEqual(hashes(), {("ha", "scene.movie"): "h-ha", ("other", "scene.movie"): "h-other"})
            services.save_ha_access("hello", picks=picks, reader_for=reader, reapprove=["other|scene.movie"])
            self.assertEqual(hashes(), {("ha", "scene.movie"): "h-ha", ("other", "scene.movie"): "h-other-2"})


# --- 7. a container's first call settles its swap ----------------------------------------

class SettleOnFirstCallTests(BoundBase):
    def waiting_swap(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        services.update_to("hello", approve=True)
        self.new = token_for(self.record())
        self.assertIsNotNone(self.record().pending_access)

    def announce(self, token):
        """The SDK runtime's startup read (bdh_sdk.rpc.ANNOUNCE_OP)."""
        limiter.reset()
        return self.client.post("/_broker/rpc/state.keys", '{"app": "hello"}', content_type="application/json",
                                SERVER_PORT="8099", HTTP_AUTHORIZATION=f"Bearer {token}")

    def test_the_startup_announce_settles_it(self):
        self.waiting_swap()
        resp = self.announce(self.new)
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self.record().pending_access)
        self.assertEqual(self.access(), [HALL])
        self.assertEqual(self.light(self.new, "light.hall").status_code, 200)

    def test_held_by_the_lease_it_settles_once_the_lease_is_free(self):
        self.waiting_swap()
        queued = []
        with mock.patch.object(services, "_run_later", queued.append), \
                mock.patch.object(leases, "held", side_effect=services.Busy("hello", "update")):
            self.assertEqual(self.announce(self.new).status_code, 200)  # the call itself never fails
        self.assertIsNotNone(self.record().pending_access)
        self.assertEqual(len(queued), 1)
        # A second call while queued doesn't queue another.
        with mock.patch.object(services, "_run_later", queued.append), \
                mock.patch.object(leases, "held", side_effect=services.Busy("hello", "update")):
            self.announce(self.new)
        self.assertEqual(len(queued), 1)
        queued[0]()  # the lease is free now
        self.assertIsNone(self.record().pending_access)
        self.assertEqual(self.access(), [HALL])
        self.assertNotIn("hello", services._settling)

    def test_the_old_token_settles_nothing(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        old = token_for(self.record())
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        services.update_to("hello", approve=True)
        self.assertEqual(self.announce(old).status_code, 200)
        self.assertIsNotNone(self.record().pending_access)


# --- 3. the gate's window ------------------------------------------------------------

class GateWindowTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(self.settings(BDH_CATALOG_CACHE_DIR=tmp.name))
        ha_policy._gaps.clear()
        self.addCleanup(ha_policy._gaps.clear)
        self.today = datetime.date(2026, 12, 20)
        today = mock.patch.object(ha_policy, "today", return_value=self.today)
        today.start()
        self.addCleanup(today.stop)
        start_logging(self.day(10))
        self.app = make_install(app_id="frame", requested=["ha.call:switch.turn_on@switch.a"],
                                grants=["ha.call:switch.turn_on@switch.a"],
                                manifest={"id": "frame", "ha_paths": ["scheduled:nightly", "seasonal:winter"]})

    def day(self, n):
        return self.today - datetime.timedelta(days=n)

    def write(self, n, **kw):
        with mock.patch.object(ha_policy, "today", return_value=self.day(n)):
            ha_policy.record(self.app, kind="scoped", instance="ha", domain="switch", service="turn_on",
                             targets=("switch.a",), **{"ok": True, "path": "scheduled:nightly", **kw})

    def week(self):
        for n in range(9, 0, -1):
            self.write(n)

    def gate(self):
        return ha_policy.gate(self.today)

    def kinds(self):
        return [p["kind"] for p in self.gate()["problems"]]

    def test_days_before_entering_log_mode_dont_count(self):
        start_logging(self.day(3))
        self.week()
        HaGateWaiver.objects.create(app_id="frame", path="seasonal:winter", revision=ha_policy.revision(self.app))
        g = self.gate()
        self.assertEqual([p["kind"] for p in g["problems"]], ["too_new"])
        self.assertEqual(g["clean_since"], self.day(2))

    def test_the_window_is_the_entry_into_log_mode_not_any_setting(self):
        self.week()
        ha_policy.waive("frame", by="stefan")
        self.assertTrue(self.gate()["ok"], self.gate())
        ha_policy.set_legacy_accept(False, by="stefan")  # another setting: the window stays
        self.assertTrue(self.gate()["ok"], self.gate())
        ha_policy._store_mode("enforce")
        self.assertIsNone(ha_policy.log_since())
        self.assertIn("not_logging", [p["kind"] for p in ha_policy.gate(self.today)["problems"]])
        ha_policy._store_mode("log")
        self.assertIsNotNone(ha_policy.state().log_since)
        self.assertGreater(ha_policy.state().log_since, timezone_now() - datetime.timedelta(minutes=1))

    def test_a_waiver_covers_only_the_missing_path(self):
        self.week()  # nightly seen, winter never
        self.assertEqual(self.gate()["apps"][0]["missing_paths"], ["seasonal:winter"])
        self.assertEqual(ha_policy.waive("frame", by="stefan"), ["seasonal:winter"])
        self.assertTrue(self.gate()["ok"], self.gate())
        self.assertFalse(HaGateWaiver.objects.filter(path="").exists())  # it was seen calling

    def test_a_path_waiver_doesnt_stand_in_for_no_calls(self):
        ha_policy.waive("frame", by="stefan", paths=["scheduled:nightly", "seasonal:winter", "made:up"])
        self.assertEqual(set(HaGateWaiver.objects.values_list("path", flat=True)),
                         {"scheduled:nightly", "seasonal:winter"})
        self.assertIn({"kind": "unexercised", "app_id": "frame"}, self.gate()["problems"])

    def test_a_waiver_is_bound_to_the_revision(self):
        self.week()
        ha_policy.waive("frame", by="stefan")
        self.assertTrue(self.gate()["ok"])
        self.app.requested_permissions = self.app.granted_permissions = [
            "ha.call:switch.turn_on@switch.a", "ha.call:switch.turn_off@switch.a"]
        save_all(self.app)
        self.assertIn({"kind": "unexercised", "app_id": "frame"}, self.gate()["problems"])

    def test_a_call_in_flight_holds_the_gate(self):
        self.week()
        ha_policy.waive("frame", by="stefan")
        marker = ha_policy.begin(self.app)
        self.assertEqual(self.kinds(), ["in_flight"])
        with self.assertRaises(ha_policy.GateClosed) as closed:
            ha_policy.set_mode("enforce", by="stefan")
        self.assertIn("in_flight", str(closed.exception))
        self.write(1, marker=marker)
        self.assertEqual(self.kinds(), [])
        old = time.time() - ha_policy.MARKER_STALE_S - 5
        stuck = ha_policy.begin(self.app)
        os.utime(stuck.path, (old, old))
        self.assertEqual(self.kinds(), ["telemetry_gap"])  # past 120 s: a lost write, not in flight


def timezone_now():
    from django.utils import timezone

    return timezone.now()


# --- 8. reversing broker 0013 -----------------------------------------------------------

class Migration0016ReverseTests(TransactionTestCase):
    before = [("broker", "0015_ha_cascade")]

    def setUp(self):
        self.latest = MigrationExecutor(connection).loader.graph.leaf_nodes("broker")
        self.addCleanup(self.forward)

    def forward(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(self.latest)

    def back(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.before)

    def test_reverse_is_refused_when_a_list_is_on_two_instances(self):
        app = make_install("scoped")
        for inst in ("ha", "other"):
            HaPickState.objects.create(install=app, instance=inst, cap="pick:switch.*", confirmed_by="admin")
        with self.assertRaisesMessage(Exception, "Run the older hub image on this schema instead"):
            self.back()

    def test_reverse_works_when_each_list_is_on_one_instance(self):
        app = make_install("scoped")
        HaPickState.objects.create(install=app, instance="ha", cap="pick:switch.*", confirmed_by="admin")
        HaPickState.objects.create(install=app, instance="ha", cap="pick:light.*", confirmed_by="admin")
        self.back()
        with connection.cursor() as c:
            c.execute("SELECT cap FROM broker_hapickstate ORDER BY cap")
            self.assertEqual([r[0] for r in c.fetchall()], ["pick:light.*", "pick:switch.*"])
