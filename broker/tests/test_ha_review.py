"""Class tests for the scoped Home Assistant review's blockers: who may
install what in which mode, proposals vs. picks, the swap fence, what a
target reaches, media and audit, and the gate to Block."""
import datetime
import io
import json
import tempfile
from unittest import mock

from bdh_sdk import ha_scope, plugins
from django.core.management import CommandError, call_command
from django.test import TestCase
from django.utils import timezone

from broker import ha_policy, services, supervisor
from broker.models import (AppInstall, AuditEntry, HaDeclinedGrant, HaPickState, HaSceneApproval,
                           HaShadowCount, HaTargetPick)
from broker.ratelimit import limiter
from broker.tokens import previous_token, token_for

from .base import make_install, save_all, start_logging
from .test_ha_access import HALL, KITCHEN, LEGACY, AccessBase, v
from .test_ha_scope import HATestCase

SCENE = "ha.call:scene.turn_on@approve:scene"


class CallMixin:
    def ha_call(self, token, domain, service, entity_id=None, extra=None, **more):
        limiter.reset()
        payload = {"domain": domain, "service": service, **more}
        if entity_id is not None:
            payload["entity_id"] = entity_id
        if extra is not None:
            payload["extra_data"] = extra
        return self.client.post("/_broker/rpc/ha.call_service", json.dumps(payload),
                                content_type="application/json", SERVER_PORT="8099",
                                HTTP_AUTHORIZATION=f"Bearer {token}")

    def reason(self, resp):
        self.assertEqual(resp.status_code, 403, resp.content)
        return resp.json()["error"].get("reason")


# --- 1. unlimited access is refused once the hub blocks ---------------------------

class EnforceRefusesUnlimitedTests(AccessBase):
    def test_enforce_refuses_install_and_update_even_while_legacy_is_accepted(self):
        ha_policy._store_mode("enforce")
        self.assertTrue(ha_policy.legacy_accept())
        self.publish(v("1.0.0", LEGACY))
        with self.assertRaises(services.UnlimitedRefused):
            services.install("hello")
        self.assertFalse(AppInstall.objects.exists())
        self.assertFalse(any(r.method == "PUT" for r in self.sup.requests))

        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        self.publish(v("2.0.0", LEGACY), v("1.0.0", KITCHEN))
        self.assertIsNone(services.update_available(self.record()))
        for kw in ({}, {"approve": True}):
            with self.subTest(**kw), self.assertRaisesMessage(services.UnlimitedRefused, "stays on v1.0.0"):
                services.update_to("hello", "2.0.0", **kw)
        self.assertEqual((self.record().version, self.access()), ("1.0.0", [KITCHEN]))

    def test_log_mode_installs_a_legacy_version_shadowed(self):
        self.publish(v("1.0.0", LEGACY))
        services.install("hello")
        self.assertEqual(self.access(), [LEGACY])

    def test_ha_ws_is_no_permission(self):
        self.assertFalse(plugins.valid_permission("ha.ws"))
        self.assertEqual(services._grantable(["alerts", "ha.ws"]), ["alerts"])
        with self.assertRaises(CommandError):
            call_command("broker_app", "hello", "--grant", "ha.ws", stdout=io.StringIO())


# --- 2. proposals are not picks; Save keeps declines; scenes need reapproval ------

class ProposalTests(CallMixin, AccessBase):
    def test_a_proposal_never_authorizes_until_save_on_a_named_instance(self):
        other_pick = "ha.call:light.turn_on@other:pick:light.*"
        with mock.patch("hub_settings.ha.exists", lambda i: i in ("ha", "other")), \
                mock.patch.dict(ha_policy.SEEDS_BY_SITE, {ha_policy.site(): {"hello": {"pick:light.*": ("light.kitchen",)}}}):
            self.publish(v("1.0.0", other_pick))
            services.install("hello")
            token = token_for(self.record())
            st = HaPickState.objects.get()
            self.assertEqual(st.proposed, ["light.kitchen"])
            self.assertEqual(self.reason(self.ha_call(token, "light", "turn_on", "light.kitchen",
                                                      instance="other")), "out_of_scope")
            self.assertEqual(self.ha.posted, [])
            services.save_ha_access("hello", by="stefan")
            self.assertEqual(list(HaTargetPick.objects.values_list("instance", "target")),
                             [("other", "light.kitchen")])
            resp = self.ha_call(token, "light", "turn_on", "light.kitchen", instance="other")
            self.assertEqual(resp.status_code, 200, resp.content)
            self.assertEqual(self.ha.posted[-1][3], "other")

    def test_save_keeps_explicitly_declined_permissions(self):
        self.publish(v("1.0.0", KITCHEN, HALL))
        services.install("hello")
        services.set_permissions("hello", ["alerts", KITCHEN])  # the admin left HALL off
        self.assertTrue(HaDeclinedGrant.objects.filter(permission=HALL).exists())
        services.save_ha_access("hello")
        self.assertEqual(self.access(), [KITCHEN])
        self.publish(v("1.1.0", KITCHEN, HALL), v("1.0.0", KITCHEN, HALL))
        services.update_to("hello")
        services.save_ha_access("hello")
        self.assertEqual(self.access(), [KITCHEN])
        services.save_ha_access("hello", permissions=[KITCHEN, HALL])  # ticked again on Manage
        self.assertEqual(sorted(self.access()), [HALL, KITCHEN])
        self.assertFalse(HaDeclinedGrant.objects.exists())

    def test_a_changed_scene_is_not_rehashed_by_save(self):
        self.ha.add("scene.movie", platform="homeassistant", entity_id=["light.kitchen"])
        self.publish(v("1.0.0", SCENE))
        services.install("hello")
        token = token_for(self.record())
        services.save_ha_access("hello", picks={"approve:scene": ["scene.movie"]})
        first = HaSceneApproval.objects.get().members_hash
        self.assertEqual(self.ha_call(token, "scene", "turn_on", "scene.movie").status_code, 200)
        self.ha.states["scene.movie"]["entity_id"].append("light.hall")
        services.save_ha_access("hello")  # Save of the card as shown
        services.save_ha_access("hello", picks={"approve:scene": ["scene.movie"]})  # still ticked
        self.assertEqual(HaSceneApproval.objects.get().members_hash, first)
        self.assertEqual(ha_policy.changed_scenes(self.record()), [("ha", "scene.movie")])
        self.assertEqual(self.reason(self.ha_call(token, "scene", "turn_on", "scene.movie")), "changed")
        services.save_ha_access("hello", picks={"approve:scene": ["scene.movie"]}, reapprove=[("ha", "scene.movie")])
        self.assertNotEqual(HaSceneApproval.objects.get().members_hash, first)
        self.assertEqual(self.ha_call(token, "scene", "turn_on", "scene.movie").status_code, 200)

    def test_notify_seeds_are_looked_up_as_services(self):
        grant = "ha.call:notify.*@pick:notify.*"
        self.ha.services = {"notify": {"mobile_app_stefan": {}, "mobile_app_guest": {}}}
        with mock.patch.dict(ha_policy.SEEDS_BY_SITE, {ha_policy.site(): {"hello": {"pick:notify.*": ("notify.mobile_app_stefan",
                                                                           "notify.mobile_app_gone")}}}):
            self.publish(v("1.0.0", grant))
            services.install("hello")
        st = HaPickState.objects.get()
        self.assertEqual((st.proposed, st.missing), (["notify.mobile_app_stefan"], ["notify.mobile_app_gone"]))
        services.save_ha_access("hello")
        token = token_for(self.record())
        ok = self.ha_call(token, "notify", "mobile_app_stefan", extra={"message": "Door open"})
        self.assertEqual(ok.status_code, 200, ok.content)
        self.assertEqual(self.reason(self.ha_call(token, "notify", "mobile_app_guest",
                                                  extra={"message": "Door open"})), "out_of_scope")

    def test_notify_seeds_wait_while_services_cant_be_read(self):
        self.ha.services = {}
        with mock.patch.dict(ha_policy.SEEDS_BY_SITE, {ha_policy.site(): {"hello": {"pick:notify.*": ("notify.mobile_app_stefan",)}}}):
            self.publish(v("1.0.0", "ha.call:notify.*@pick:notify.*"))
            services.install("hello")
        self.assertFalse(HaPickState.objects.exists())


# --- 3. the swap fence -------------------------------------------------------------

class SwapFenceTests(CallMixin, AccessBase):
    def start(self, put=None, **kw):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        self.old = token_for(self.record())
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        try:
            with mock.patch.object(services, "_put", put or services._put):
                services.update_to("hello", approve=True, wait=False, **kw)
        finally:
            self.new = token_for(self.record())

    def restart_hub(self):
        """A hub restart: the update's lease (handed off, or left by a wait
        that timed out) belongs to a process that is gone."""
        from broker.models import AppLease

        AppLease.objects.update(boot_id="a-previous-boot")

    def light(self, token, entity="light.kitchen"):
        return self.ha_call(token, "light", "turn_on", entity)

    def assert_old_side(self):
        """Mid-swap: the old token has the old access, the new one none.
        The supervisor is still busy with it, so the new token's call can't
        promote it (its call is activation evidence only once the supervisor
        shows the update installed)."""
        status, self.sup.status = self.sup.status, "installing"
        try:
            self._assert_old_side()
        finally:
            self.sup.status = status

    def _assert_old_side(self):
        self.assertEqual(self.light(self.old).status_code, 200)
        self.assertEqual(self.reason(self.light(self.old, "light.hall")), "out_of_scope")
        self.assertEqual(self.reason(self.light(self.new, "light.hall")), "not_ready")
        self.assertEqual(self.reason(self.light(self.new)), "not_ready")

    def assert_new_side(self):
        self.assertIsNone(self.record().pending_access)
        self.assertEqual(self.light(self.new, "light.hall").status_code, 200)
        self.assertEqual(self.reason(self.light(self.new)), "out_of_scope")
        retired = self.light(self.old)  # retired: not a token at all any more
        self.assertEqual(retired.status_code, 403)
        self.assertIsNone(retired.json()["error"].get("reason"))

    def settle(self):
        services.settle_ha_access(self.record(), supervisor.get_app("hello"))

    def test_promotion_needs_this_attempt_image_and_token(self):
        self.start()
        good_image = self.sup.image_for
        self.sup.image_for = lambda a, ver: "ghcr.io/x/y@sha256:" + "f" * 64
        self.settle()
        self.assert_old_side()
        self.sup.image_for = good_image
        self.sup.apps["hello"]["token"] = self.old  # 2.0.0, but running the old token
        self.settle()
        self.assert_old_side()
        self.sup.apps["hello"]["token"] = self.new
        AppInstall.objects.filter(app_id="hello").update(install_attempt="00000000-0000-0000-0000-000000000000")
        self.settle()  # another attempt owns the row
        self.assertIsNotNone(self.record().pending_access)
        pending = self.record().pending_access
        AppInstall.objects.filter(app_id="hello").update(install_attempt=pending["attempt"])
        self.settle()
        self.assert_new_side()

    def test_the_new_token_seen_doesnt_retire_the_old_one_before_promotion(self):
        self.sup.token_ids = False  # an older supervisor: the app must be seen on the new token
        self.start()
        self.settle()
        self.assertIsNotNone(self.record().pending_access)
        self.assert_old_side()  # the new token's call marks it seen ...
        self.assertTrue(self.record().pending_access["seen"])
        self.assertEqual(previous_token(self.record()), self.old)  # ... and retires nothing
        self.assertEqual(self.light(self.old).status_code, 200)
        self.assertEqual(services.settle_pending_access(), [])  # finish still owns the lease
        self.restart_hub()
        self.assertEqual(services.settle_pending_access(), ["hello"])
        self.assert_new_side()

    def test_an_ambiguous_put_failure_accepts_only_the_old_access(self):
        real = services._put

        def lost_answer(record, *a, **kw):
            real(record, *a, **kw)
            raise supervisor.SupervisorError("connection reset")

        with self.assertRaises(supervisor.SupervisorError):
            self.start(put=lost_answer)
        record = self.record()
        self.assertEqual((record.version, record.settings_pending), ("1.0.0", True))
        self.assert_old_side()
        self.restart_hub()
        services.settle_pending_access()  # it did take: 2.0.0 runs the new token
        self.assertEqual(self.record().version, "2.0.0")
        self.assert_new_side()

    def test_an_ambiguous_put_that_didnt_take_keeps_the_old_access(self):
        def lost(record, *a, **kw):
            raise supervisor.SupervisorError("connection reset")

        with self.assertRaises(supervisor.SupervisorError):
            self.start(put=lost)
        self.assert_old_side()
        self.restart_hub()
        services.settle_pending_access()  # the supervisor runs 1.0.0 on the old token
        record = self.record()
        self.assertEqual((record.pending_access, record.settings_pending), (None, False))
        self.assertEqual(self.light(self.old).status_code, 200)
        self.assertNotEqual(self.light(self.new).status_code, 200)  # never ran: retired
        self.assertEqual(self.light(self.old).status_code, 200)

    def test_admin_access_changes_wait_for_the_swap(self):
        self.start()
        for change in (lambda: services.set_permissions("hello", ["alerts"]),
                       lambda: services.save_ha_access("hello")):
            with self.assertRaises(services.Busy):  # the update holds the app's lease
                change()
        self.restart_hub()  # its lease is gone; the swap isn't
        with self.assertRaises(services.AccessChangePending):
            services.set_permissions("hello", ["alerts"])
        with self.assertRaises(services.AccessChangePending):
            services.save_ha_access("hello")
        self.assertIsNotNone(self.record().pending_access)

    def test_a_timeout_then_the_next_pass_settles(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        self.old = token_for(self.record())
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        self.sup.status = "installing"
        with self.assertRaises(services.ServiceError):
            services.update_to("hello", approve=True, timeout=0)
        self.new = token_for(self.record())
        self.assert_old_side()
        services.settle_pending_access()  # still installing: nothing changes
        self.assert_old_side()
        self.sup.status = "installed"
        self.restart_hub()
        with mock.patch.object(services, "backfill_auto_update", return_value=[]):
            call_command("app_autoupdate", stdout=io.StringIO(), stderr=io.StringIO())
        self.assert_new_side()

    def test_a_hub_restart_mid_swap_keeps_the_fence(self):
        self.start()
        # A restart loses nothing: the fence is on the row, not in memory.
        self.restart_hub()
        self.assertIsNotNone(AppInstall.objects.get(app_id="hello").pending_access)
        self.assert_old_side()
        services.settle_pending_access()
        self.assert_new_side()

    def test_the_supervisors_own_rollback_binds_to_the_token_it_runs(self):
        self.start()
        old_gen = self.record().previous_generation
        self.sup.apps["hello"]["version"] = "1.0.0"  # it rolled back, on the old build's own token
        self.sup.apps["hello"]["token"] = self.old
        self.restart_hub()
        services.settle_pending_access()
        record = self.record()
        self.assertEqual((record.version, record.pending_access, record.ha_generation),
                         ("1.0.0", None, old_gen))
        self.assertEqual(self.light(self.old).status_code, 200)
        self.assertEqual(self.reason(self.light(self.old, "light.hall")), "out_of_scope")
        self.assertEqual(self.light(self.new).status_code, 403)  # minted for 2.0.0's build: no access

    def test_a_rollback_keeping_the_new_builds_token_stays_fenced(self):
        # The new token was minted for 2.0.0's build (IssuedGeneration.image), 1.0.0 runs it: adopted
        # for nothing (fail closed).
        self.start()
        self.sup.apps["hello"]["version"] = "1.0.0"  # it rolled back, keeping the new token
        self.restart_hub()
        services.settle_pending_access()
        self.assertIsNotNone(self.record().pending_access)
        self.assertEqual(self.light(self.new).status_code, 403)
        self.assertEqual(self.light(self.new, "light.hall").status_code, 403)


# --- 4. reach ---------------------------------------------------------------------

class ReachReviewTests(HATestCase):
    def test_a_scene_without_verifiable_members_is_refused(self):
        self.grant(SCENE)
        for name, attrs in (("absent", {}), ("empty", {"entity_id": []}), ("not a list", {"entity_id": "light.a"}),
                            ("bad id", {"entity_id": ["light.a", "Light A"]})):
            with self.subTest(name):
                self.ha.add("scene.x", platform="homeassistant", **attrs)
                with self.assertRaises(ha_scope.ScopeError):
                    ha_policy.save_picks(self.app, "approve:scene", ["scene.x"])
                with self.assertRaises(ha_scope.ScopeError):
                    ha_policy.store_exact_scenes(self.app, ["ha.call:scene.turn_on@scene.x"])
                self.assertFalse(HaSceneApproval.objects.exists())
                HaTargetPick.objects.create(install=self.app, instance="ha", cap="approve:scene", target="scene.x")
                HaSceneApproval.objects.create(install=self.app, instance="ha", scene="scene.x",
                                               members_hash=ha_policy.members_hash([]), members=[])
                self.assertEqual(self.reason_of(self.call("scene", "turn_on", "scene.x")), "indirect_target")
                HaSceneApproval.objects.all().delete()
                HaTargetPick.objects.all().delete()
        self.nothing_sent()

    def reason_of(self, resp):
        return self.assert_refused(resp)["reason"]

    def test_reciprocal_speaker_groups_but_not_real_cycles(self):
        self.grant("ha.call:media_player.volume_set@pick:media_player.*")
        self.pick("pick:media_player.*", "media_player.a", "media_player.b")
        both = ["media_player.a", "media_player.b"]
        self.ha.add("media_player.a", group_members=list(both))
        self.ha.add("media_player.b", group_members=list(both))
        self.assert_ok(self.call("media_player", "volume_set", "media_player.a", {"volume_level": 0.2}))
        self.ha.add("media_player.c", group_members=["media_player.b", "media_player.c"])
        self.ha.states["media_player.b"]["group_members"] = ["media_player.a", "media_player.b", "media_player.c"]
        self.assertEqual(self.reason_of(self.call("media_player", "volume_set", "media_player.a",
                                                  {"volume_level": 0.2})), "indirect_target")
        # A real cycle of groups is still refused.
        self.grant("ha.call:light.turn_on@pick:light.*")
        self.pick("pick:light.*", "light.g1", "light.g2")
        self.ha.add("light.g1", platform="group", entity_id=["light.g2"])
        self.ha.add("light.g2", platform="group", entity_id=["light.g1"])
        self.assertEqual(self.reason_of(self.call("light", "turn_on", "light.g1")), "indirect_target")
        self.assertEqual(len(self.ha.posted), 1)


# --- 5. media and audit ----------------------------------------------------------

class MediaAuditTests(HATestCase):
    def rpc(self, op, payload):
        limiter.reset()
        return self.client.post(f"/_broker/rpc/{op}", json.dumps(payload), content_type="application/json",
                                SERVER_PORT="8099", HTTP_AUTHORIZATION=f"Bearer {token_for(self.app)}")

    def test_own_media_is_never_fetched(self):
        self.grant("media")
        with mock.patch("bdh_sdk.ha.get_static") as static:
            for path in ("/media/local/bdh/apps/cams/x.png", "/media/local/bdh/apps/cams/x.png?authSig=s"):
                self.assertEqual(self.rpc("ha.get_static", {"path": path}).status_code, 403)
        static.assert_not_called()

    def test_tts_is_limited(self):
        self.grant("media")
        self.ha.add("tts.google_en_com", platform="google_translate")
        with mock.patch("bdh_sdk.ha.get_tts", return_value=(b"mp3", "audio/mpeg")) as tts:
            for name, payload in (
                    ("not tts", {"engine_id": "media_player.x", "message": "hi"}),
                    ("unknown engine", {"engine_id": "tts.nope", "message": "hi"}),
                    ("empty", {"engine_id": "tts.google_en_com", "message": "  "}),
                    ("too long", {"engine_id": "tts.google_en_com", "message": "x" * 201}),
                    ("free options", {"engine_id": "tts.google_en_com", "message": "hi",
                                      "options": {"voice": "a", "cache": False}}),
                    ("bad voice", {"engine_id": "tts.google_en_com", "message": "hi", "options": {"voice": "a b"}}),
                    ("other instance", {"engine_id": "tts.google_en_com", "message": "hi", "instance": "other"})):
                with self.subTest(name):
                    self.assertIn(self.rpc("ha.get_tts", payload).status_code, (400, 403))
            tts.assert_not_called()
            ok = self.rpc("ha.get_tts", {"engine_id": "tts.google_en_com", "message": "Dinner is ready",
                                         "options": {"voice": "en-GB"}})
            self.assertEqual(ok.status_code, 200, ok.content)
        self.assertEqual(tts.call_args.args, ("tts.google_en_com", "Dinner is ready", {"voice": "en-GB"}))

    def test_audit_keeps_no_signed_queries_or_payload_text(self):
        self.grant("media", "ha.read:camera.door", "ha.call:notify.mobile_app_stefan@none",
                   "ha.call:switch.turn_on@switch.granted")
        with mock.patch("bdh_sdk.ha.get_static", return_value=b"png"):
            self.rpc("ha.get_static", {"path": "/api/image_proxy/camera.door?token=SIGNEDSECRET"})
        self.call("notify", "mobile_app_stefan", extra={"message": "PRIVATE door code 1234", "title": "TITLETEXT"})
        self.call("switch", "turn_on", "switch.granted", {"brightness": "RAWVALUE", "entity_id": "Bad Id X"})
        details = " ".join(AuditEntry.objects.values_list("detail", flat=True))
        for secret in ("SIGNEDSECRET", "PRIVATE", "1234", "TITLETEXT", "RAWVALUE", "Bad Id X"):
            self.assertNotIn(secret, details)
        self.assertIn('"data_keys": ["message", "title"]', details)

    def test_a_refusal_names_only_entities_the_app_may_know(self):
        self.ha.add("switch.granted", friendly_name="Office TV Socket")
        self.ha.add("switch.secret", friendly_name="Basement Master Gecko Hot Tub Controller")
        self.ha.add("switch.readable", friendly_name="Deck Heaters")
        self.grant("ha.call:switch.turn_on@switch.granted", "ha.read:switch.readable")
        err = self.assert_refused(self.call("switch", "turn_on", "switch.secret"), "out_of_scope")
        self.assertIsNone(err.get("entity_name"))
        err = self.assert_refused(self.call("switch", "turn_on", "switch.readable"), "out_of_scope")
        self.assertEqual(err.get("entity_name"), "Deck Heaters")


# --- 6. the gate to Block --------------------------------------------------------

class GateReviewTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(self.settings(BDH_CATALOG_CACHE_DIR=tmp.name))
        ha_policy._gaps.clear()
        self.addCleanup(ha_policy._gaps.clear)
        self.today = datetime.date(2026, 12, 20)
        start_logging(self.day(10))
        self.app = make_install(app_id="frame", requested=["ha.call:switch.turn_on@switch.a"],
                                grants=["ha.call:switch.turn_on@switch.a"])

    def day(self, n):
        return self.today - datetime.timedelta(days=n)

    def write(self, n, **kw):
        with mock.patch.object(ha_policy, "today", return_value=self.day(n)):
            ha_policy.record(self.app, kind="scoped", instance="ha", domain="switch", service="turn_on",
                             targets=("switch.a",), **{"ok": True, **kw})

    def clean_week(self):
        for n in range(9, 0, -1):
            self.write(n)
        self.assertTrue(ha_policy.gate(self.today)["ok"], ha_policy.gate(self.today))

    def test_an_in_memory_gap_blocks(self):
        self.clean_week()
        ha_policy._gaps["frame"] = 1
        g = ha_policy.gate(self.today)
        self.assertIn({"kind": "telemetry_gap", "apps": ["frame"]}, g["problems"])
        self.assertIsNone(g["clean_since"])

    def test_a_lost_write_blocks_even_if_the_app_never_calls_again(self):
        self.clean_week()
        with mock.patch.object(ha_policy, "_count", side_effect=RuntimeError("db down")):
            self.write(1)
        ha_policy._save_gaps_at_exit()
        ha_policy._gaps.clear()  # a restart
        self.assertFalse(ha_policy.gate(self.today)["ok"])

    def test_saved_gaps_stay_until_the_count_is_stored(self):
        ha_policy._write_gap_file({"frame": 2})
        with mock.patch.object(ha_policy, "_count", side_effect=RuntimeError("db down")):
            self.write(1)
        self.assertEqual(ha_policy._read_gap_file(), {"frame": 2})
        self.assertEqual(ha_policy.pending_gaps(), {"frame": 3})
        self.write(1)
        self.assertEqual(ha_policy._read_gap_file(), {})
        self.assertEqual(ha_policy.pending_gaps(), {})
        self.assertEqual(HaShadowCount.objects.get(kind="scoped").telemetry_gaps, 3)

    def test_coverage_counts_only_under_the_current_approval(self):
        self.clean_week()
        self.app.requested_permissions = self.app.granted_permissions = [
            "ha.call:switch.turn_on@switch.a", "ha.call:switch.turn_on@switch.b"]
        save_all(self.app)
        self.assertIn({"kind": "unexercised", "app_id": "frame"}, ha_policy.gate(self.today)["problems"])

    def test_only_declared_paths_count(self):
        self.app.manifest = {"ha_paths": ["scheduled:nightly"]}
        save_all(self.app)
        self.write(1, path="scheduled:bogus")
        self.write(1, path="scheduled:nightly")
        kinds = set(HaShadowCount.objects.values_list("kind", flat=True))
        self.assertEqual(kinds, {"scoped", "path:scheduled:nightly"})

    def test_old_rows_are_pruned(self):
        HaShadowCount.objects.create(app_id="frame", day=self.day(ha_policy.KEEP_DAYS + 2), kind="scoped",
                                     policy_version=ha_scope.POLICY_VERSION, revision="", calls=1)
        ha_policy._pruned["day"] = None
        self.write(1)
        self.assertFalse(HaShadowCount.objects.filter(day__lt=self.day(ha_policy.KEEP_DAYS)).exists())

    def test_the_day_is_the_hubs_local_day(self):
        now = datetime.datetime(2026, 12, 20, 20, 0, tzinfo=datetime.timezone.utc)
        with mock.patch.object(timezone, "now", return_value=now):
            with mock.patch.object(services, "time_zone", return_value="America/Vancouver"):
                self.assertEqual(ha_policy.today(), datetime.date(2026, 12, 20))
            with mock.patch.object(services, "time_zone", return_value="Pacific/Auckland"):
                self.assertEqual(ha_policy.today(), datetime.date(2026, 12, 21))

    def test_switching_to_block_checks_the_gate(self):
        with self.assertRaises(ha_policy.GateClosed):
            ha_policy.set_mode("enforce", by="stefan")
        self.assertEqual(ha_policy.mode(), "log")
        with mock.patch.object(ha_policy, "gate", return_value={"ok": True, "problems": []}):
            ha_policy.set_mode("enforce", by="stefan")
        self.assertEqual(ha_policy.mode(), "enforce")
        ha_policy.set_mode("log", by="stefan")  # going back never needs the gate
        self.assertEqual(ha_policy.mode(), "log")


class DowngradeSchemaTests(TestCase):
    """The previous hub image must keep working on the migrated schema: it
    inserts installs without the new columns and deletes installs without
    knowing about the new child tables (blocker 7)."""

    def test_new_install_columns_are_nullable_in_the_database(self):
        from django.db import connection
        with connection.cursor() as c:
            c.execute("SELECT column_name, is_nullable FROM information_schema.columns "
                      "WHERE table_name = 'broker_appinstall' AND column_name = ANY(%s)",
                      [["ha_held", "ha_generation", "pending_access"]])
            self.assertEqual(dict(c.fetchall()), {"ha_held": "YES", "ha_generation": "YES",
                                                  "pending_access": "YES"})

    def test_a_raw_delete_of_an_install_cascades_to_its_ha_rows(self):
        from django.db import connection
        app = make_install("scoped")
        HaTargetPick.objects.create(install=app, instance="", cap="pick:switch.*", target="switch.x")
        HaPickState.objects.create(install=app, cap="pick:switch.*", confirmed_by="admin")
        HaDeclinedGrant.objects.create(install=app, permission="ha.call:light.turn_on@light.x")
        HaSceneApproval.objects.create(install=app, instance="", scene="scene.movie", members_hash="h")
        with connection.cursor() as c:
            c.execute("SET CONSTRAINTS ALL IMMEDIATE")  # check now, not at a commit TestCase never makes
            c.execute("DELETE FROM broker_appinstall WHERE id = %s", [app.pk])  # what an older image's ORM sends
        for model in (HaTargetPick, HaPickState, HaDeclinedGrant, HaSceneApproval):
            self.assertFalse(model.objects.exists(), model.__name__)
