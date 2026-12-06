"""Class tests for the ninth review round: HA writes are judged on the
container's own evidence (its running state, image and token fingerprint
from one inspection) and a supervisor rollback pin is never adopted; the
gate reopens after seven clean days, can't race a write into Block, and its
evidence is bound to both builds; every supervisor lookup on the write path
is bounded (one pooled client, a 500 ms deadline, a 1 s outage backoff, the
last good view for outages only)."""
import datetime
import json
import tempfile
import threading
import time
from unittest import mock

from django.db import connection
from django.test import TestCase, TransactionTestCase

from broker import ha_policy, services, supervisor
from broker.models import AuditEntry, HaPolicyState, HaShadowCount
from broker.tokens import token_for

from .base import make_install, start_logging
from .test_ha_access import KITCHEN, LEGACY, v
from .test_ha_bound import NEW_BUILD, OLD_BUILD, BoundBase
from .test_supervisor import supervisor_down_for, version

A_BUILD = version("1.0.0")["image"]


def gets(sup, app_id="hello"):
    return sum(1 for r in sup.requests if r.method == "GET" and r.url.path == f"/apps/{app_id}")


# --- 1. the fence trusts the container, not the record ----------------------------------

class ContainerEvidenceTests(BoundBase):
    def installed(self, *perms):
        self.publish(v("1.0.0", *(perms or (KITCHEN,))))
        services.install("hello")
        token = token_for(self.record())
        self.assertEqual(self.light(token).status_code, 200)
        self.assertEqual(self.record().ha_image, A_BUILD)
        return token

    def test_an_older_build_in_the_container_gets_no_writes_whatever_the_record_says(self):
        token = self.installed()
        # The supervisor's record still names the approved build; the
        # container it inspects runs an older one.
        self.sup.container_image_for = lambda app_id, ver: OLD_BUILD
        self.assert_no_writes(token, "light.kitchen")
        record = self.record()
        self.assertEqual(ha_policy.current_grants(record), [])
        self.assertEqual(record.ha_image, OLD_BUILD)
        self.assertTrue(json.loads(AuditEntry.objects.filter(op="ha.reconciled").latest("pk").detail)["build"])

    def test_a_container_that_isnt_running_is_unconfirmed(self):
        token = self.installed()
        self.sup.running = False
        self.assertEqual(self.reason(self.light(token)), "not_ready")
        self.assertEqual(ha_policy.current_grants(self.record()), [KITCHEN])  # nothing dropped on a guess

    def test_the_token_in_the_container_must_be_the_callers(self):
        token = self.installed()
        self.sup.container_token = "y" * 64  # the record names the right token; the container runs another
        self.assertEqual(self.reason(self.light(token)), "not_ready")
        self.sup.container_token = None
        self.assertEqual(self.light(token).status_code, 200)

    def test_an_old_supervisor_without_container_evidence_gets_scoped_calls_refused(self):
        token = self.installed()
        self.sup.evidence = False
        self.assertEqual(self.reason(self.light(token)), "not_ready")
        self.assertEqual(ha_policy.current_grants(self.record()), [KITCHEN])

    def test_an_old_supervisor_leaves_a_legacy_grant_in_log_mode_alone(self):
        self.sup.evidence = False
        self.publish(v("1.0.0", LEGACY))
        services.install("hello")
        token = token_for(self.record())
        self.assertEqual(ha_policy.mode(), "log")
        self.assertEqual(self.light(token, "light.hall").status_code, 200)

    def test_a_rolled_back_build_that_later_becomes_the_catalog_head_is_not_adopted(self):
        token = self.installed()
        # The supervisor's own same-version rebuild to NEW (the catalog's head): adopted.
        self.sup.image_for = self.sup.catalog_image_for = lambda app_id, ver: NEW_BUILD
        self.assertEqual(self.light(token).status_code, 200)
        self.assertEqual(self.record().ha_image, NEW_BUILD)
        adopted = AuditEntry.objects.filter(op="ha.build_adopted").count()
        # It rolls NEW back to A (pinned), and the catalog's head goes back to A too.
        self.sup.image_for = self.sup.catalog_image_for = lambda app_id, ver: A_BUILD
        self.sup.pinned = True
        self.assert_no_writes(token, "light.kitchen")
        record = self.record()
        self.assertEqual(ha_policy.current_grants(record), [])
        self.assertEqual(AuditEntry.objects.filter(op="ha.build_adopted").count(), adopted)
        self.assertTrue(AuditEntry.objects.filter(op="ha.reconciled").exists())

    def test_the_same_change_without_a_pin_is_an_admitted_rebuild(self):
        token = self.installed()
        self.sup.image_for = self.sup.catalog_image_for = lambda app_id, ver: NEW_BUILD
        self.assertEqual(self.light(token).status_code, 200)
        self.sup.image_for = self.sup.catalog_image_for = lambda app_id, ver: A_BUILD
        self.assertEqual(self.light(token).status_code, 200)  # the supervisor rebuilt to the catalog's head
        self.assertEqual(self.record().ha_image, A_BUILD)

    def test_the_hubs_own_install_never_binds_to_a_pinned_build(self):
        self.installed()
        record = self.record()
        view = {**self.sup.view("hello"), "image": NEW_BUILD, "catalog_image": NEW_BUILD, "pinned": True}
        services._bind_installed_build(record, view)
        self.assertEqual(self.record().ha_image, A_BUILD)
        services._bind_installed_build(record, {**view, "pinned": False})
        self.assertEqual(self.record().ha_image, NEW_BUILD)

    def test_the_autoupdate_pass_reads_each_app_for_its_evidence(self):
        token = self.installed()
        self.sup.container_image_for = lambda app_id, ver: OLD_BUILD  # /apps would still say A
        before = gets(self.sup)
        self.assertEqual(services.reconcile_all(), ["hello"])
        self.assertGreater(gets(self.sup), before)
        self.assert_no_writes(token, "light.kitchen")



# --- 4. every lookup on the write path is bounded -----------------------------------------

class BoundedLookupTests(BoundBase):
    def setUp(self):
        super().setUp()
        self.addCleanup(self.sup.release.set)  # no worker left waiting after the test

    def installed(self, *perms):
        self.publish(v("1.0.0", *(perms or (KITCHEN,))))
        services.install("hello")
        return token_for(self.record())

    def timed(self, fn):
        t0 = time.monotonic()
        out = fn()
        return out, time.monotonic() - t0

    def test_every_check_asks_the_supervisor(self):
        token = self.installed()
        before = gets(self.sup)
        for _ in range(3):
            self.assertEqual(self.light(token).status_code, 200)
        self.assertGreaterEqual(gets(self.sup) - before, 3)  # no positive cache

    def test_a_hung_supervisor_holds_a_scoped_write_at_most_the_deadline(self):
        token = self.installed()
        self.assertEqual(self.light(token).status_code, 200)  # a last good view
        self.sup.hang = True
        resp, took = self.timed(lambda: self.light(token))
        self.assertEqual(resp.status_code, 200, resp.content)  # the outage stand-in (< VIEW_STALE)
        self.assertLess(took, supervisor.FENCE_DEADLINE + 0.4)
        asked = gets(self.sup)
        resp, took = self.timed(lambda: self.light(token))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(gets(self.sup), asked)  # backing off: not asked again
        self.assertLess(took, 0.3)

    def test_after_the_backoff_it_asks_again(self):
        token = self.installed()
        self.assertEqual(self.light(token).status_code, 200)
        self.sup.hang = True
        with mock.patch.object(supervisor, "OUTAGE_BACKOFF", 0.05):
            self.light(token)
            asked = gets(self.sup)
            time.sleep(0.1)
            self.light(token)
        self.assertEqual(gets(self.sup), asked + 1)

    def test_after_the_backoff_one_caller_probes_and_the_others_stand_in(self):
        token = self.installed()
        self.assertEqual(self.light(token).status_code, 200)
        self.sup.hang = True
        with mock.patch.object(supervisor, "OUTAGE_BACKOFF", 0.05):
            self.light(token)  # the outage starts
            time.sleep(0.1)
            asked = gets(self.sup)
            results = []
            threads = [threading.Thread(target=lambda: results.append(supervisor.running_view("hello")))
                       for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(gets(self.sup), asked + 1)  # one probe
        self.assertEqual(len(results), 6)
        self.assertTrue(all(r is not None for r in results))  # the last good view, < VIEW_STALE
        self.sup.hang = False
        self.sup.release.set()
        supervisor._outage_until = time.monotonic() - 1  # the backoff is over
        self.assertIsNotNone(supervisor.running_view("hello"))
        self.assertEqual(supervisor._outage_until, 0.0)  # it answered: the outage is over

    def test_a_legacy_write_in_log_mode_is_never_held_past_the_deadline(self):
        token = self.installed(LEGACY)
        supervisor.forget_views()  # no last good view
        self.sup.hang = True
        resp, took = self.timed(lambda: self.light(token, "light.hall"))
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertLess(took, supervisor.FENCE_DEADLINE + 0.4)

    def test_a_scoped_write_with_no_good_view_is_refused_by_the_deadline(self):
        token = self.installed()
        supervisor.forget_views()
        self.sup.hang = True
        resp, took = self.timed(lambda: self.light(token))
        self.assertEqual(self.reason(resp), "not_ready")
        self.assertLess(took, supervisor.FENCE_DEADLINE + 0.4)

    def test_the_last_good_view_stands_in_for_outages_only(self):
        self.installed()
        with supervisor_down_for("hello", 60):
            self.assertIsNotNone(supervisor.running_view("hello"))
        with supervisor_down_for("hello", 300):
            self.assertIsNone(supervisor.running_view("hello"))
        # A definite refusal is no outage: nothing stands in, no backoff.
        supervisor.running_view("hello")
        refused = supervisor.SupervisorError("refused the token", 401)
        with mock.patch.object(supervisor, "get_app_bounded", side_effect=refused):
            self.assertIsNone(supervisor.running_view("hello"))
        self.assertEqual(supervisor._outage_until, 0.0)
        # An app the supervisor doesn't know: None, and its last view is forgotten.
        with mock.patch.object(supervisor, "get_app_bounded", side_effect=supervisor.NotFound("gone", 404)):
            self.assertIsNone(supervisor.running_view("hello"))
        self.assertNotIn("hello", supervisor._views)

    def test_one_deadline_covers_every_ask_of_a_write(self):
        token = self.installed()
        self.assertEqual(self.light(token).status_code, 200)
        # A rollback seen (MISMATCH) whose re-read hangs: still one deadline in all.
        self.sup.container_image_for = lambda app_id, ver: OLD_BUILD
        real = supervisor.get_app_bounded
        calls = []

        def slow_second(app_id, deadline=None):
            calls.append(deadline)
            if len(calls) == 2:
                time.sleep(max(0.0, deadline - time.monotonic()) + 0.05)
                raise supervisor.SupervisorNoReply("late")
            return real(app_id, deadline)

        with mock.patch.object(supervisor, "get_app_bounded", side_effect=slow_second):
            resp, took = self.timed(lambda: self.light(token))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])  # the same deadline
        self.assertEqual(self.reason(resp), "not_ready")
        self.assertLess(took, supervisor.FENCE_DEADLINE + 0.4)


# --- 2. the gate ---------------------------------------------------------------------------

class GateRecoveryTests(TestCase):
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
        start_logging(self.day(30))
        self.app = make_install(app_id="frame", requested=["ha.call:switch.turn_on@switch.a"],
                                grants=["ha.call:switch.turn_on@switch.a"],
                                manifest={"id": "frame", "ha_paths": ["scheduled:nightly"]})

    def day(self, n):
        return self.today - datetime.timedelta(days=n)

    def write(self, n, **kw):
        with mock.patch.object(ha_policy, "today", return_value=self.day(n)):
            ha_policy.record(self.app, kind="scoped", instance="ha", domain="switch", service="turn_on",
                             targets=("switch.a",), **{"ok": True, "path": "scheduled:nightly", **kw})

    def kinds(self, day=None):
        return [p["kind"] for p in ha_policy.gate(day or self.today)["problems"]]

    def test_seven_clean_days_after_a_bad_day_open_the_gate(self):
        self.write(20)
        self.write(15, would_refuse=True)  # one bad day, long before pruning
        for n in range(14, 0, -1):
            self.write(n)
        g = ha_policy.gate(self.today)
        self.assertTrue(g["ok"], g)
        self.assertEqual(g["clean_since"], self.day(14))
        self.assertEqual(g["last_bad_day"], self.day(15))

    def test_a_recent_bad_day_restarts_the_clock(self):
        for n in range(20, 0, -1):
            self.write(n, would_refuse=(n == 5))
        self.assertEqual(self.kinds(), ["refusals", "too_new"])
        # Seven complete clean days after it (days 4..-2), the gate opens.
        later = self.today + datetime.timedelta(days=3)
        with mock.patch.object(ha_policy, "today", return_value=later):
            self.assertEqual(self.kinds(later), [])

    def test_a_gap_or_eval_error_day_is_a_bad_day_too(self):
        for n in range(20, 0, -1):
            self.write(n, eval_error=(n == 3))
        self.assertEqual(self.kinds(), ["refusals", "too_new"])
        HaShadowCount.objects.filter(eval_errors__gt=0).update(eval_errors=0, telemetry_gaps=1)
        self.assertEqual(self.kinds(), ["refusals", "too_new"])

    def test_a_build_change_before_the_manifest_refresh_resets_the_evidence(self):
        self.write(9)
        self.assertEqual(self.kinds(), [])
        # The hub adopts a rebuild (ha_image moves); the manifest is fetched
        # from it only on the next refresh (manifest_image unchanged).
        type(self.app).objects.filter(pk=self.app.pk).update(ha_image=NEW_BUILD)
        self.assertEqual(self.kinds(), ["unexercised"])
        self.app.refresh_from_db()
        self.write(1)
        self.assertEqual(self.kinds(), [])
        type(self.app).objects.filter(pk=self.app.pk).update(manifest_image="ghcr.io/x/frame@sha256:" + "f" * 64)
        self.assertEqual(self.kinds(), ["unexercised"])


class ModeTransitionTests(TransactionTestCase):
    """set_mode('enforce') and a write that starts meanwhile."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(self.settings(BDH_CATALOG_CACHE_DIR=tmp.name))
        HaPolicyState.objects.update_or_create(pk=1, defaults={"mode": "log", "legacy_accept": True})
        self.app = make_install(app_id="frame", requested=["ha.call:switch.turn_on@switch.a"],
                                grants=["ha.call:switch.turn_on@switch.a"])

    def test_a_write_starting_during_the_transition_sees_block(self):
        if connection.vendor != "postgresql":
            self.skipTest("row locks need Postgres")
        seen, started, done = [], threading.Event(), threading.Event()

        def writer():
            try:
                marker = ha_policy.begin(self.app)  # after the gate's in_flight check
                started.set()
                seen.append(ha_policy.write_policy())
                ha_policy.finish(marker)
            finally:
                connection.close()
                done.set()

        def gate_then_write(*a, **kw):
            # The gate has been checked (open); a write starts before the store.
            thread = threading.Thread(target=writer)
            thread.start()
            started.wait(5)
            self.assertFalse(done.wait(0.5), "the write read the mode before the store")
            return {"ok": True, "problems": []}

        with mock.patch.object(ha_policy, "gate", side_effect=gate_then_write):
            ha_policy.set_mode("enforce", by="stefan")
        self.assertTrue(done.wait(5))
        self.assertEqual(seen, [("enforce", True)])

    def test_a_write_already_running_holds_the_gate(self):
        marker = ha_policy.begin(self.app)
        with mock.patch.object(ha_policy, "pending_gaps", return_value={}):
            with self.assertRaises(ha_policy.GateClosed) as closed:
                ha_policy.set_mode("enforce", by="stefan")
        self.assertIn("in_flight", str(closed.exception))
        self.assertEqual(ha_policy.mode(), "log")
        ha_policy.finish(marker)

    def test_write_policy_reads_both_settings_at_once(self):
        ha_policy.set_legacy_accept(False, by="stefan")
        self.assertEqual(ha_policy.write_policy(), ("log", False))
