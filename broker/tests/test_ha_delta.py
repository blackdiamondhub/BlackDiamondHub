"""Class tests for the last backend delta review of scoped Home Assistant
access: token generations are never reused, a swap is promoted only on
evidence from the running container, the hub follows what the supervisor
really runs, Save keeps the admin's selection per instance and list, the
gate's evidence is bound to what it is about, and refusals and audits
disclose only what they may."""
import datetime
import json
import os
import tempfile
import time
from unittest import mock

from django.conf import settings
from django.test import TestCase

from broker import ha_policy, services, supervisor, tokens
from broker.catalog import HUB_LEVEL
from broker.models import (AppGenerationMark, AppInstall, AuditEntry, HaDeclinedGrant, HaPickState,
                           HaShadowCount, HaTargetPick)
from broker.tokens import app_token, token_for

from .base import make_install, save_all, start_logging
from .test_ha_access import HALL, KITCHEN, LEGACY, PICK, AccessBase, v
from .test_supervisor import version
from .test_ha_review import CallMixin
from .test_ha_scope import HATestCase


def token_of(app_id, generation):
    return app_token(settings.SECRET_KEY, app_id, generation)


# --- 1. generations are never reused ----------------------------------------------

class GenerationTests(CallMixin, AccessBase):
    def not_a_token(self, resp):
        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertIsNone(resp.json()["error"].get("reason"))

    def test_an_abandoned_swaps_token_stays_dead_through_the_next_swap(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        before = self.record().generation
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        self.sup.status = "failed"
        with self.assertRaises(services.InstallFailed):
            services.update_to("hello", approve=True)
        self.assertEqual(self.record().generation, before)
        abandoned = AppGenerationMark.objects.get(app_id="hello").high
        self.assertGreater(abandoned, before)
        dead = token_of("hello", abandoned)
        self.not_a_token(self.ha_call(dead, "light", "turn_on", "light.hall"))

        self.sup.status = "installed"
        services.update_to("hello", approve=True)
        new = self.record().generation
        self.assertGreater(new, abandoned)  # never the abandoned one again
        resp = self.ha_call(token_for(self.record()), "light", "turn_on", "light.hall")
        self.assertEqual(resp.status_code, 200, resp.content)  # the new container's call promotes
        self.assertIsNone(self.record().pending_access)
        self.not_a_token(self.ha_call(dead, "light", "turn_on", "light.hall"))
        self.assertGreaterEqual(AppGenerationMark.objects.get(app_id="hello").high, new)

    def test_a_reinstall_starts_above_every_earlier_generation(self):
        first = make_install(app_id="again", requested=[KITCHEN])
        old_token = token_for(first)
        from broker.models import next_generation

        first.generation = next_generation("again", first.generation)  # a token rotation
        first.save(update_fields=["generation"])
        high = AppGenerationMark.objects.get(app_id="again").high
        first.delete()
        second = make_install(app_id="again", requested=[KITCHEN])
        self.assertGreater(second.generation, high)
        self.assertNotEqual(token_for(second), old_token)
        self.assertIsNone(tokens.authenticate(old_token))

    def test_the_mark_is_never_lowered(self):
        from broker.models import mark_generation, next_generation

        self.assertEqual(mark_generation("x", 5), 5)
        self.assertEqual(mark_generation("x", 3), 5)
        self.assertEqual(next_generation("x", 2), 6)
        self.assertEqual(next_generation("x", 9), 10)


# --- 2. activation evidence and the supervisor's own rollback ----------------------

class ActivationTests(CallMixin, AccessBase):
    def swap(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        self.old = token_for(self.record())
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        services.update_to("hello", approve=True, wait=False)
        self.new = token_for(self.record())

    def settle(self):
        services.settle_ha_access(self.record(), supervisor.get_app("hello"))

    def test_the_put_token_is_no_evidence_on_its_own(self):
        self.swap()
        # The supervisor shows the attempt installed, on the new image and
        # token: still no promotion until the container itself presents it.
        self.settle()
        self.assertIsNotNone(self.record().pending_access)
        services.settle_pending_access()
        self.assertIsNotNone(self.record().pending_access)

    def test_a_hub_to_app_call_is_no_evidence(self):
        self.swap()
        record = self.record()
        tokens.confirm_token(record, record.generation)  # the app accepted a hub-signed call
        self.assertFalse(self.record().pending_access.get("seen"))
        self.settle()
        self.assertIsNotNone(self.record().pending_access)

    def test_the_containers_own_call_promotes(self):
        self.swap()
        self.assertIsNotNone(tokens.authenticate(self.new))
        self.assertTrue(self.record().pending_access["seen"])
        self.settle()
        self.assertIsNone(self.record().pending_access)

    def test_seen_without_the_supervisor_confirming_doesnt_promote(self):
        self.swap()
        self.sup.status = "installing"
        self.assertEqual(self.reason(self.ha_call(self.new, "light", "turn_on", "light.hall")), "not_ready")
        self.assertTrue(self.record().pending_access["seen"])
        self.sup.apps["hello"]["token"] = self.old  # 2.0.0 shown, but on the old token
        self.sup.status = "installed"
        self.settle()
        self.assertIsNotNone(self.record().pending_access)

    def native_rollback_after_promotion(self, start=LEGACY):
        self.publish(v("1.0.0", start))
        services.install("hello")
        self.publish(v("2.0.0", KITCHEN), v("1.0.0", start))
        services.update_to("hello", approve=True)
        token = token_for(self.record())
        if self.record().pending_access:  # a swap: the new container presents its token
            self.ha_call(token, "light", "turn_on", "light.kitchen")
            self.assertIsNone(self.record().pending_access)
        services.save_ha_access("hello", by="stefan")
        self.assertEqual(self.access(), [KITCHEN])
        self.assertEqual(self.ha_call(token, "light", "turn_on", "light.kitchen").status_code, 200)
        # The supervisor rolls back by itself (the hub sent nothing): 1.0.0
        # runs, on the token the container already has.
        self.sup.apps["hello"]["version"] = "1.0.0"
        supervisor.forget_view("hello")
        return token

    def assert_no_writes(self, token):
        for entity in ("light.kitchen", "light.hall"):
            resp = self.ha_call(token, "light", "turn_on", entity)
            self.assertEqual(resp.status_code, 403, resp.content)
        record = self.record()
        self.assertEqual(record.version, "1.0.0")
        self.assertFalse([p for p in record.granted_permissions if p.startswith("ha.call")])
        self.assertEqual(record.ha_held, [])
        self.assertEqual(self.access(), [])
        self.assertEqual(self.ha.posted, self.posted_before)
        self.assertEqual(self.ha.legacy, self.legacy_before)
        row = AuditEntry.objects.filter(op="ha.reconciled").latest("pk")
        self.assertEqual(json.loads(row.detail)["to"], "1.0.0")

    def mark_sent(self):
        self.posted_before, self.legacy_before = list(self.ha.posted), list(self.ha.legacy)

    def test_a_native_rollback_to_a_legacy_version_gets_no_writes_in_log_mode(self):
        token = self.native_rollback_after_promotion()
        self.assertEqual(ha_policy.mode(), "log")
        self.mark_sent()
        self.assert_no_writes(token)

    def test_a_native_rollback_is_refused_when_legacy_is_no_longer_accepted(self):
        token = self.native_rollback_after_promotion()
        ha_policy.set_legacy_accept(False)
        self.mark_sent()
        self.assert_no_writes(token)

    def test_the_autoupdate_pass_reconciles_without_a_call(self):
        token = self.native_rollback_after_promotion()
        self.assertEqual(services.reconcile_all(), ["hello"])
        self.assertEqual(self.record().version, "1.0.0")
        self.assertEqual(self.access(), [])
        self.mark_sent()
        self.assert_no_writes(token)
        self.assertEqual(services.reconcile_all(), [])  # once

    def test_a_native_rollback_between_scoped_versions_needs_approval_again(self):
        token = self.native_rollback_after_promotion(start=HALL)
        self.mark_sent()
        self.assert_no_writes(token)

    def supervisor_down_for(self, app_id, seconds):
        """The supervisor stops answering (a Watchtower restart, a crash) and
        the hub's last view of ``app_id`` is ``seconds`` old."""
        supervisor.running_view(app_id, fresh=True)
        with supervisor._caps_lock:
            when, view = supervisor._views[app_id]
            supervisor._views[app_id] = (when - seconds, view)
        return mock.patch.object(supervisor, "get_app", side_effect=supervisor.SupervisorUnavailable("down"))

    def test_a_legacy_grant_in_log_mode_writes_while_the_supervisor_is_down(self):
        self.publish(v("1.0.0", LEGACY))
        services.install("hello")
        token = token_for(self.record())
        self.assertEqual(ha_policy.mode(), "log")
        self.mark_sent()
        with self.supervisor_down_for("hello", 300):
            self.assertIsNone(supervisor.running_view("hello"))
            for _ in range(2):
                resp = self.ha_call(token, "light", "turn_on", "light.hall")
                self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(len(self.ha.legacy), len(self.legacy_before) + 2)  # today's dispatch
        self.assertEqual(self.ha.posted, self.posted_before)
        self.assertTrue(any(p.startswith("ha.call") for p in self.record().granted_permissions))

    def test_a_scoped_grant_waits_while_the_supervisor_is_down(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        token = token_for(self.record())
        with self.supervisor_down_for("hello", 60):  # within VIEW_STALE: the last view holds
            self.assertEqual(self.ha_call(token, "light", "turn_on", "light.kitchen").status_code, 200)
        self.mark_sent()
        with self.supervisor_down_for("hello", 300):
            self.assertEqual(self.reason(self.ha_call(token, "light", "turn_on", "light.kitchen")), "not_ready")
        self.assertEqual(self.ha.posted, self.posted_before)
        self.assertEqual(AuditEntry.objects.filter(op="ha.reconciled").count(), 0)  # nothing dropped
        self.assertEqual(self.ha_call(token, "light", "turn_on", "light.kitchen").status_code, 200)

    def test_enforce_still_refuses_a_legacy_grant_while_the_supervisor_is_down(self):
        self.publish(v("1.0.0", LEGACY))
        services.install("hello")
        token = token_for(self.record())
        ha_policy._store_mode("enforce")
        self.mark_sent()
        with self.supervisor_down_for("hello", 300):
            self.assertEqual(self.reason(self.ha_call(token, "light", "turn_on", "light.hall")), "legacy_grant")
        self.assertEqual(self.ha.legacy, self.legacy_before)

    def test_an_update_in_flight_is_not_mistaken_for_a_rollback(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        token = token_for(self.record())
        self.publish(v("1.1.0", KITCHEN), v("1.0.0", KITCHEN))
        # The update (another request) holds the app and has written 1.1.0
        # before the supervisor runs it.
        AppInstall.objects.filter(app_id="hello").update(version="1.1.0")
        with mock.patch.object(services.leases, "held", side_effect=services.Busy("hello", "update")):
            self.assertEqual(self.ha_call(token, "light", "turn_on", "light.kitchen").status_code, 200)
            self.assertEqual(services.reconcile_all(), [])
        # It finished: a view cached while it ran is not taken for a rollback,
        # and the catalog's build of 1.1.0 (as the supervisor reports it) is adopted.
        self.sup.catalog_image_for = lambda app_id, ver: version(ver)["image"]
        supervisor.running_view("hello")  # caches 1.0.0
        self.sup.apps["hello"]["version"] = "1.1.0"
        resp = self.ha_call(token, "light", "turn_on", "light.kitchen")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self.record().granted_permissions[-1], KITCHEN)
        self.assertFalse(AuditEntry.objects.filter(op="ha.reconciled").exists())


# --- an update waiting for an on_demand app to start: Save wakes it ---------------

class WakeTests(CallMixin, AccessBase):
    def waiting_swap(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        services.update_to("hello", approve=True)
        self.new = token_for(self.record())
        self.assertIsNotNone(self.record().pending_access)
        self.assertFalse(self.record().pending_access.get("seen"))

    def starts(self):
        return [r for r in self.sup.requests if r.url.path == "/apps/hello/start"]

    def test_manage_says_it_waits_for_the_app_to_start(self):
        self.waiting_swap()
        status = services.ha_access_status(self.record())
        self.assertEqual(status, {"state": "waiting", "text": "Waiting for Hello to start"})
        self.sup.status = "installing"
        supervisor.forget_view("hello")
        self.assertEqual(services.ha_access_status(self.record())["state"], "updating")
        self.sup.status = "installed"
        supervisor.forget_view("hello")

    def test_save_wakes_an_on_demand_app_and_goes_ahead_on_its_first_call(self):
        self.waiting_swap()
        before = len(self.starts())
        # The container's startup call (bdh_sdk rpc.announce) presents its token.
        self.sup.on_start = lambda app_id: tokens.authenticate(self.new)
        services.save_ha_access("hello", by="stefan")
        self.assertEqual(len(self.starts()), before + 1)
        record = self.record()
        self.assertIsNone(record.pending_access)
        self.assertEqual(self.access(), [HALL])
        self.assertEqual(self.sup.holds, {})  # the wake's hold is released
        self.assertIsNone(services.ha_access_status(record))
        self.assertEqual(self.ha_call(self.new, "light", "turn_on", "light.hall").status_code, 200)

    def test_an_app_that_never_calls_stays_waiting_and_save_says_so(self):
        self.waiting_swap()
        with mock.patch.object(services, "ANNOUNCE_WAIT", 0.3):
            with self.assertRaisesMessage(services.AccessChangePending, "Waiting for Hello to start"):
                services.save_ha_access("hello", by="stefan")
        self.assertTrue(self.starts())
        self.assertIsNotNone(self.record().pending_access)
        self.assertEqual(self.sup.holds, {})

    def test_an_always_app_is_not_restarted_for_it(self):
        self.waiting_swap()
        self.sup.lifecycle = "always"
        supervisor.forget_view("hello")
        before = len(self.starts())
        with self.assertRaises(services.AccessChangePending):
            services.save_ha_access("hello", by="stefan")
        self.assertEqual(len(self.starts()), before)

    def test_nothing_is_woken_mid_install(self):
        self.waiting_swap()
        self.sup.status = "installing"
        supervisor.forget_view("hello")
        before = len(self.starts())
        with self.assertRaisesMessage(services.AccessChangePending, "is being updated"):
            services.save_ha_access("hello", by="stefan")
        self.assertEqual(len(self.starts()), before)
        self.assertEqual(self.sup.holds, {})


# --- 3. the hub's level for the supervisor's live check ----------------------------

class LevelRouteTests(TestCase):
    def test_the_broker_port_serves_the_level(self):
        resp = self.client.get("/_broker/level", SERVER_PORT="8099")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"hub_level": HUB_LEVEL, "legacy_ha": True})
        self.assertGreaterEqual(HUB_LEVEL, 1)
        self.assertEqual(resp["Cache-Control"], "no-store")
        self.assertEqual(self.client.head("/_broker/level", SERVER_PORT="8099").status_code, 200)
        self.assertEqual(self.client.post("/_broker/level", SERVER_PORT="8099").status_code, 405)

    def test_nowhere_else(self):
        self.assertEqual(self.client.get("/_broker/level").status_code, 404)
        self.assertEqual(self.client.get("/_broker/level/", SERVER_PORT="8099").status_code, 404)


# --- 4. the admin's selection, per instance and list ------------------------------

class SelectionTests(CallMixin, AccessBase):
    def test_declines_of_waiting_strings_are_kept(self):
        self.publish(v("1.0.0", LEGACY))
        services.install("hello")
        self.publish(v("2.0.0", KITCHEN, HALL), v("1.0.0", LEGACY))
        services.update_to("hello")
        record = self.record()
        self.assertNotIn(HALL, record.granted_permissions)  # waiting for Save
        services.save_ha_access("hello", permissions=["alerts", KITCHEN], by="stefan")
        self.assertTrue(HaDeclinedGrant.objects.filter(install=self.record(), permission=HALL).exists())
        self.assertEqual(self.access(), [KITCHEN])
        # The next update and Save (as shown) keep HALL off.
        self.publish(v("2.1.0", KITCHEN, HALL), v("2.0.0", KITCHEN, HALL), v("1.0.0", LEGACY))
        services.update_to("hello")
        services.save_ha_access("hello")
        self.assertEqual(self.access(), [KITCHEN])
        # Ticking it again grants it.
        services.save_ha_access("hello", permissions=["alerts", KITCHEN, HALL])
        self.assertEqual(sorted(self.access()), sorted([KITCHEN, HALL]))
        self.assertFalse(HaDeclinedGrant.objects.filter(install=self.record(), permission=HALL).exists())

    def test_the_same_list_on_two_instances_is_saved_independently(self):
        other = "ha.call:light.turn_on@other:pick:light.*"
        with mock.patch("hub_settings.ha.exists", lambda i: i in ("ha", "other")):
            self.publish(v("1.0.0", PICK, other))
            services.install("hello")
            services.save_ha_access("hello", picks={("ha", "pick:light.*"): ["light.kitchen"],
                                                    "other|pick:light.*": ["light.hall"]})
            rows = set(HaTargetPick.objects.values_list("instance", "cap", "target"))
            self.assertEqual(rows, {("ha", "pick:light.*", "light.kitchen"),
                                    ("other", "pick:light.*", "light.hall")})
            states = set(HaPickState.objects.values_list("instance", "cap"))
            self.assertEqual(states, {("ha", "pick:light.*"), ("other", "pick:light.*")})
            # Saving one leaves the other as it is.
            services.save_ha_access("hello", picks={"other|pick:light.*": ["light.kitchen"]})
            rows = set(HaTargetPick.objects.values_list("instance", "target"))
            self.assertEqual(rows, {("ha", "light.kitchen"), ("other", "light.kitchen")})
            services.save_ha_access("hello", picks={"pick:light.*": []})  # a bare list: this hub's HA
            rows = set(HaTargetPick.objects.values_list("instance", "target"))
            self.assertEqual(rows, {("other", "light.kitchen")})
            token = token_for(self.record())
            self.assertEqual(self.reason(self.ha_call(token, "light", "turn_on", "light.kitchen")),
                             "out_of_scope")
            resp = self.ha_call(token, "light", "turn_on", "light.kitchen", instance="other")
            self.assertEqual(resp.status_code, 200, resp.content)


# --- 5. the gate's evidence -------------------------------------------------------

class EvidenceTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(self.settings(BDH_CATALOG_CACHE_DIR=tmp.name))
        ha_policy._gaps.clear()
        self.addCleanup(ha_policy._gaps.clear)
        self.today = datetime.date(2026, 12, 20)
        start_logging(self.day(10))
        self.app = make_install(app_id="frame", requested=["ha.call:switch.turn_on@switch.a"],
                                grants=["ha.call:switch.turn_on@switch.a"],
                                manifest={"id": "frame", "ha_paths": ["scheduled:nightly"]})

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

    def test_a_clean_week_passes(self):
        self.week()
        self.assertTrue(self.gate()["ok"], self.gate())

    def test_only_successful_calls_in_log_mode_cover_a_path(self):
        for n in range(9, 0, -1):
            self.write(n, ok=False)
        self.assertIn({"kind": "unexercised", "app_id": "frame"}, self.gate()["problems"])
        self.assertFalse(HaShadowCount.objects.filter(kind__startswith="path:").exists())
        with mock.patch.object(ha_policy, "mode", return_value="enforce"):
            self.write(1)
        self.assertFalse(HaShadowCount.objects.filter(kind__startswith="path:").exists())

    def test_a_reinstall_or_replacement_starts_the_evidence_again(self):
        self.week()
        self.assertTrue(self.gate()["ok"])
        AppInstall.objects.filter(pk=self.app.pk).update(install_attempt="00000000-0000-0000-0000-00000000000a")
        self.app.refresh_from_db()
        self.assertIn({"kind": "unexercised", "app_id": "frame"}, self.gate()["problems"])
        self.week()
        self.assertTrue(self.gate()["ok"])
        AppInstall.objects.filter(pk=self.app.pk).update(manifest_image="ghcr.io/x/frame@sha256:" + "e" * 64)
        self.app.refresh_from_db()
        self.assertFalse(self.gate()["ok"])
        self.week()
        perms = self.app.requested_permissions
        self.app.delete()
        self.app = make_install(app_id="frame", requested=perms, grants=perms,
                                manifest={"id": "frame", "ha_paths": ["scheduled:nightly"]})
        self.assertIn({"kind": "unexercised", "app_id": "frame"}, self.gate()["problems"])

    def test_a_new_log_window_starts_the_evidence_again(self):
        self.week()
        ha_policy._store_mode("enforce")
        ha_policy._store_mode("log")
        start_logging(self.day(11))  # the new window (an earlier day keeps the dates simple)
        self.assertIn({"kind": "unexercised", "app_id": "frame"}, self.gate()["problems"])
        self.week()
        self.assertTrue(self.gate()["ok"])
        ha_policy._store_mode("log")  # not a change: the window stays
        self.assertTrue(self.gate()["ok"])

    def test_a_call_cut_off_by_a_crash_blocks_even_if_the_app_never_calls_again(self):
        self.week()
        marker = ha_policy.begin(self.app)  # ... and the process dies here
        g = self.gate()  # a call still running is not a gap, but it holds the gate
        self.assertEqual([p["kind"] for p in g["problems"]], ["in_flight"])
        old = time.time() - ha_policy.MARKER_STALE_S - 5
        os.utime(marker.path, (old, old))
        ha_policy._gaps.clear()  # the restart
        g = self.gate()
        self.assertIn({"kind": "telemetry_gap", "apps": ["frame"]}, g["problems"])
        self.assertIsNone(g["clean_since"])
        # The app's next call stores the lost one as a gap, durably.
        self.write(0)
        self.assertFalse(marker.path.exists())
        self.assertEqual(HaShadowCount.objects.filter(day=self.today, kind="scoped").get().telemetry_gaps, 1)

    def test_a_failed_count_keeps_its_marker(self):
        self.week()
        marker = ha_policy.begin(self.app)
        with mock.patch.object(ha_policy, "_count", side_effect=RuntimeError("db down")):
            with mock.patch.object(ha_policy, "today", return_value=self.day(1)):
                ha_policy.record(self.app, kind="scoped", instance="ha", domain="switch", service="turn_on",
                                 targets=("switch.a",), ok=True, marker=marker)
        self.assertFalse(marker.path.exists())
        self.assertTrue(marker.path.with_suffix(".failed").exists())
        ha_policy._gaps.clear()  # the restart
        self.assertIn({"kind": "telemetry_gap", "apps": ["frame"]}, self.gate()["problems"])

    def test_a_clean_restart_is_no_gap(self):
        self.week()
        for n in (3, 2, 1):
            marker = ha_policy.begin(self.app)
            self.write(n, marker=marker)
            self.assertFalse(marker.path.exists())
            ha_policy._save_gaps_at_exit()
            ha_policy._gaps.clear()  # a deploy
        self.assertEqual(ha_policy.pending_gaps(), {})
        self.assertTrue(self.gate()["ok"], self.gate())

    def test_an_rpc_call_leaves_no_marker(self):
        save_all(self.app)
        with mock.patch("bdh_sdk.ha.post_service", return_value=(True, None)), \
                mock.patch("hub_settings.ha.default_id", lambda: "ha"), \
                mock.patch("hub_settings.ha.exists", lambda i: i == "ha"):
            resp = self.client.post("/_broker/rpc/ha.call_service",
                                    json.dumps({"domain": "switch", "service": "turn_on", "entity_id": "switch.a"}),
                                    content_type="application/json", SERVER_PORT="8099",
                                    HTTP_AUTHORIZATION=f"Bearer {token_for(self.app)}")
        self.assertIn(resp.status_code, (200, 403), resp.content)
        d = ha_policy._marker_dir()
        self.assertEqual([p.name for p in d.iterdir()] if d.is_dir() else [], [])


# --- 6. disclosure: names and audits -----------------------------------------------

class DisclosureTests(HATestCase):
    def setUp(self):
        super().setUp()
        self.ha.add("switch.office_tv", friendly_name="Office TV Socket")
        self.ha.add("switch.hot_tub", friendly_name="Basement Master Gecko Hot Tub Controller")
        self.ha.add("switch.lamp", friendly_name="Den Lamp")

    def test_an_exact_grant_may_name_its_entity(self):
        self.grant("ha.call:switch.turn_on@switch.office_tv")
        err = self.assert_refused(self.call("switch", "turn_off", "switch.office_tv"))
        self.assertIn(err.get("entity_name"), (None, "Office TV Socket"))
        self.assertTrue(ha_policy.controls(self.app, "switch.office_tv", "ha", self.app.generation))
        self.assertFalse(ha_policy.controls(self.app, "switch.hot_tub", "ha", self.app.generation))

    def test_picks_count_only_under_a_live_grant(self):
        self.grant("ha.call:switch.turn_on@pick:switch.*")
        self.pick("pick:switch.*", "switch.lamp")
        self.assertTrue(ha_policy.controls(self.app, "switch.lamp", "ha", self.app.generation))
        self.assertFalse(ha_policy.controls(self.app, "switch.lamp", "other", self.app.generation))
        self.grant("ha.call:switch.turn_on@switch.office_tv")  # the pick list's grant is gone
        self.assertFalse(ha_policy.controls(self.app, "switch.lamp", "ha", self.app.generation))
        err = self.assert_refused(self.call("switch", "turn_on", "switch.lamp"), "out_of_scope")
        self.assertIsNone(err.get("entity_name"))

    def test_another_instance_is_not_this_one(self):
        self.grant("ha.call:switch.turn_on@other:switch.office_tv")
        self.assertFalse(ha_policy.controls(self.app, "switch.office_tv", "ha", self.app.generation))
        self.assertTrue(ha_policy.controls(self.app, "switch.office_tv", "other", self.app.generation))
        err = self.assert_refused(self.call("switch", "turn_on", "switch.office_tv"), "out_of_scope")
        self.assertIsNone(err.get("entity_name"))

    def test_a_token_with_no_ha_access_names_nothing(self):
        self.grant("ha.call:switch.turn_on@switch.office_tv")
        with mock.patch.object(ha_policy, "grants_for_call",
                               side_effect=ha_policy.ScopeError("not_ready", "x")):
            self.assertFalse(ha_policy.controls(self.app, "switch.office_tv", "ha", self.app.generation))

    def test_audit_has_no_exception_text_paths_or_filenames(self):
        self.grant("media", "ha.call:switch.turn_on@switch.office_tv")
        bad = [("ha.upload_media", {"folder": "SECRETFOLDER/../x", "filename": "SECRETFILE.png",
                                    "data": "aGk="}),
               ("ha.get_static", {"path": "/local/SECRETPATH?token=SIGNED"}),
               ("ha.call_service", {"domain": "switch", "service": "turn_on", "entity_id": "switch.office_tv",
                                    "extra_data": {"SECRETKEY with spaces": "SECRETVALUE"}})]
        for op, payload in bad:
            self.client.post(f"/_broker/rpc/{op}", json.dumps(payload), content_type="application/json",
                             SERVER_PORT="8099", HTTP_AUTHORIZATION=f"Bearer {token_for(self.app)}")
        details = " ".join(AuditEntry.objects.values_list("detail", flat=True))
        self.assertTrue(details)
        for secret in ("SECRETFOLDER", "SECRETFILE", "SECRETPATH", "SIGNED", "SECRETKEY", "SECRETVALUE"):
            self.assertNotIn(secret, details)
        from broker import views

        out = json.loads(views._ha_summary("ha.call_service", {"domain": "switch"}, "bad reason: /etc/x"))
        self.assertEqual(out["reason"], "<invalid>")
