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
from broker.models import (AdmittedBuild, AppInstall, AuditEntry, HaDeclinedGrant, HaPickState,
                           HaShadowCount, HaTargetPick, IssuedGeneration)
from broker.tokens import app_token, token_for

from .base import make_install, save_all, start_logging
from .test_ha_access import HALL, KITCHEN, LEGACY, PICK, AccessBase, v
from .test_supervisor import supervisor_down_for, version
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
        issued = set(IssuedGeneration.objects.filter(app_id="hello").values_list("generation", flat=True))
        (abandoned,) = issued - {before}  # the failed attempt's one mint
        dead = token_of("hello", abandoned)
        # Still accepted for calls until the old token is seen in use (it may have been handed over), but
        # it was minted for the build that failed: no Home Assistant access.
        self.assertEqual(self.ha_call(dead, "light", "turn_on", "light.hall").status_code, 403)
        self.assertEqual(self.ha_call(token_for(self.record()), "light", "turn_on", "light.kitchen").status_code, 200)

        self.sup.status = "installed"
        services.update_to("hello", approve=True)
        new = self.record().generation
        self.assertNotIn(new, issued)  # never the abandoned one (or any earlier one) again
        resp = self.ha_call(token_for(self.record()), "light", "turn_on", "light.hall")
        self.assertEqual(resp.status_code, 200, resp.content)  # the new container's call promotes
        self.assertIsNone(self.record().pending_access)
        self.not_a_token(self.ha_call(dead, "light", "turn_on", "light.hall"))
        self.assertTrue(IssuedGeneration.objects.filter(app_id="hello", generation=new).exists())

    def test_a_reinstall_starts_above_every_earlier_generation(self):
        first = make_install(app_id="again", requested=[KITCHEN])
        old_token = token_for(first)
        tokens.switch_generation(first, tokens.next_generation("again", first.generation, image=""),
                                 pending=False)  # a token rotation
        issued = set(IssuedGeneration.objects.filter(app_id="again").values_list("generation", flat=True))
        first.delete()
        second = make_install(app_id="again", requested=[KITCHEN])
        self.assertNotIn(second.generation, issued)
        self.assertNotEqual(token_for(second), old_token)
        self.assertIsNone(tokens.authenticate(old_token))

    def test_a_drawn_generation_is_never_drawn_again(self):
        # IssuedGeneration replaces the old high-water mark: a collision with
        # anything issued before is drawn again.
        first = tokens.next_generation("x", image="")
        with mock.patch.object(tokens, "_draw", side_effect=[first, first, first + 1 if first < tokens.GENERATION_MAX
                                                             else first - 1]):
            again = tokens.next_generation("x", image="")
        self.assertNotEqual(again, first)
        self.assertEqual(IssuedGeneration.objects.filter(app_id="x").count(), 2)


class MintOnceTests(CallMixin, AccessBase):
    """An update that changes Home Assistant access mints the attempt's ONE token generation, at
    ``_mint_for_build`` (the update's mint point), with the swap's fields in the same write; promotion
    keeps that generation (it mints nothing). A generation adopted only if it was minted for the build
    the container runs (``IssuedGeneration.image``), else the access stays fenced."""

    def issued(self):
        return dict(IssuedGeneration.objects.filter(app_id="hello").values_list("generation", "image"))

    def update(self, new_version):
        self.publish(new_version, v("1.0.0", KITCHEN))
        before, issued = self.record().generation, self.issued()
        with mock.patch.object(tokens, "switch_generation", wraps=tokens.switch_generation) as switch, \
                mock.patch.object(tokens, "next_generation", wraps=tokens.next_generation) as draw:
            services.update_to("hello", approve=True, wait=False)
        record = self.record()
        minted = {g: i for g, i in self.issued().items() if g not in issued}
        self.assertEqual(draw.call_count, 1, "one mint per attempt")
        self.assertEqual(list(minted), [record.generation])
        # The swap's fence written by the same switch_generation call that wrote the generation.
        writes = [kw.get("also") for (_a, kw) in switch.call_args_list]
        self.assertEqual(len(writes), 1, writes)
        self.assertEqual(writes[0]["pending_access"]["generation"], record.generation)
        self.assertEqual(writes[0]["ha_generation"], before)
        self.assertTrue(record.settings_pending)
        self.assertEqual(record.previous_generation, before)
        self.assertEqual(record.pending_access["generation"], record.generation)
        self.assertEqual(record.ha_generation, before)  # the old access stays with the old token
        return before, record.generation, minted[record.generation]

    def promote(self, new):
        count = IssuedGeneration.objects.filter(app_id="hello").count()
        self.ha_call(token_for(self.record()), "light", "turn_on", "light.hall")  # the container's own call
        services.settle_ha_access(self.record(), supervisor.get_app("hello"))
        record = self.record()
        self.assertIsNone(record.pending_access)
        self.assertEqual((record.generation, record.settings_pending, record.previous_generation),
                         (new, False, None))
        self.assertEqual(record.ha_generation, new)
        self.assertEqual(IssuedGeneration.objects.filter(app_id="hello").count(), count)  # nothing more minted
        self.assertEqual(self.access(), [HALL])

    def test_an_update_with_an_image_change_mints_once_and_promotes_that_generation(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        _old, new, image = self.update(v("2.0.0", HALL))
        self.assertEqual(image, v("2.0.0")["image"])  # minted for the new build
        self.promote(new)

    def test_an_update_with_no_image_change_still_mints_exactly_once(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        same = v("1.0.0")["image"]
        self.sup.image_for = lambda app_id, ver: same
        _old, new, image = self.update(version("2.0.0", image=same, permissions=["alerts", HALL]))
        self.assertEqual(image, same)
        self.promote(new)

    def test_a_generation_minted_for_another_build_is_never_promoted(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        _old, new, _image = self.update(v("2.0.0", HALL))
        IssuedGeneration.objects.filter(app_id="hello", generation=new).update(
            image="ghcr.io/blackdiamondhub/bdh-app-hello@sha256:" + "e" * 64)
        self.ha_call(token_for(self.record()), "light", "turn_on", "light.hall")
        services.settle_ha_access(self.record(), supervisor.get_app("hello"))
        self.assertIsNotNone(self.record().pending_access)  # fenced: the new access never starts
        self.assertEqual(self.record().ha_generation, _old)

    def test_a_generation_with_no_recorded_build_is_never_adopted(self):
        # The discard path: the container runs (and presents) the new token, but on a build that token
        # wasn't minted for (here with no recorded image): stays fenced. A swap's new token is never
        # adopted as one an older hub made (services._grandfather), even on the catalog's build.
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        old, new, _image = self.update(v("2.0.0", HALL))
        self.ha_call(token_for(self.record()), "light", "turn_on", "light.hall")
        IssuedGeneration.objects.filter(app_id="hello", generation=new).update(image="")
        self.sup.apps["hello"]["version"] = "1.0.0"  # not the pending version: the discard path
        supervisor.forget_view("hello")
        services.settle_ha_access(self.record(), supervisor.get_app("hello"))
        record = self.record()
        self.assertIsNotNone(record.pending_access)
        self.assertEqual(record.ha_generation, old)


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
        return supervisor_down_for(app_id, seconds)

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

    def admitted(self, image):
        rec = self.record()
        AppInstall.objects.filter(pk=rec.pk).update(publisher="blackdiamondhub", admitted_image=image)
        AdmittedBuild.objects.create(install_id=rec.pk, app_id="hello", image=image, publisher="blackdiamondhub")

    def test_an_update_in_flight_is_not_mistaken_for_a_rollback(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        token = token_for(self.record())
        self.admitted(version("1.0.0")["image"])  # what admit_running records after the install
        self.publish(v("1.1.0", KITCHEN), v("1.0.0", KITCHEN))
        # The update (another request) holds the app and has written 1.1.0
        # before the supervisor runs it.
        AppInstall.objects.filter(app_id="hello").update(version="1.1.0")
        with mock.patch.object(services.leases, "held", side_effect=services.Busy("hello", "update")):
            self.assertEqual(self.ha_call(token, "light", "turn_on", "light.kitchen").status_code, 200)
            self.assertEqual(services.reconcile_all(), [])
        # It finished: a view cached while it ran is not taken for a rollback,
        # and the catalog's build of 1.1.0, once the hub admits it, is adopted.
        self.sup.catalog_image_for = lambda app_id, ver: version(ver)["image"]
        supervisor.running_view("hello")  # a last good view of 1.0.0
        self.sup.apps["hello"]["version"] = "1.1.0"
        self.admitted(version("1.1.0")["image"])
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
        self.assertEqual(status, {"state": "waiting", "text": "Saved. Hello starts using this list when it restarts, "
                                            "usually within a few seconds."})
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
