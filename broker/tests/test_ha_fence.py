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
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from django.db import connection
from django.test import TestCase, TransactionTestCase

from django.utils import timezone

from broker import ha_policy, leases, services, supervisor, tokens
from broker.models import AppInstall, AppLease, AuditEntry, HaPolicyState, HaShadowCount
from broker.ratelimit import limiter
from broker.tokens import token_for

from .base import make_install, start_logging
from .test_ha_access import HALL, KITCHEN, LEGACY, v
from .test_ha_bound import NEW_BUILD, OLD_BUILD, BoundBase
from .test_supervisor import supervisor_down_for, version

A_BUILD = version("1.0.0")["image"]
THIRD_BUILD = "ghcr.io/blackdiamondhub/bdh-app-hello@sha256:" + "3" * 64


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
        self.admit(A_BUILD)  # what admit_running records after the hub's install
        # The supervisor's own same-version rebuild to NEW (the catalog's head),
        # once the hub admits it: adopted.
        self.sup.image_for = self.sup.catalog_image_for = lambda app_id, ver: NEW_BUILD
        self.admit(NEW_BUILD)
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
        self.admit(A_BUILD)
        self.sup.image_for = self.sup.catalog_image_for = lambda app_id, ver: NEW_BUILD
        self.admit(NEW_BUILD)
        self.assertEqual(self.light(token).status_code, 200)
        # Another rebuild, unpinned, which the hub admits after NEW: adopted.
        self.sup.image_for = self.sup.catalog_image_for = lambda app_id, ver: THIRD_BUILD
        self.admit(THIRD_BUILD)
        self.assertEqual(self.light(token).status_code, 200)  # the supervisor rebuilt to the catalog's head
        self.assertEqual(self.record().ha_image, THIRD_BUILD)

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



class SettleEvidenceTests(BoundBase):
    """A swap settles only on the app's own status (its container inspected),
    never on the /apps list, which inspects nothing."""

    def swap(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        services.update_to("hello", approve=True)
        self.new = token_for(self.record())
        self.assertIsNotNone(tokens.authenticate(self.new))  # the container presented it
        self.assertTrue(self.record().pending_access["seen"])

    def backfill(self):
        with mock.patch.object(supervisor, "capabilities", return_value=supervisor.NEW):
            services.backfill_auto_update()

    def list_view(self):
        view = next(a for a in supervisor.list_apps() if a["app_id"] == "hello")
        self.assertNotIn("container_image", view)
        return view

    def test_a_matching_list_view_with_a_stopped_container_settles_nothing(self):
        self.swap()
        self.sup.running = False
        services.settle_ha_access(self.record(), self.list_view())  # the list alone: nothing
        self.assertIsNotNone(self.record().pending_access)
        self.backfill()
        self.assertIsNotNone(self.record().pending_access)
        self.sup.running = True
        self.backfill()
        self.assertIsNone(self.record().pending_access)
        self.assertEqual(self.access(), [HALL])

    def test_a_matching_list_view_with_another_inspected_token_settles_nothing(self):
        self.swap()
        self.sup.container_token = "y" * 64
        services.settle_ha_access(self.record(), self.list_view())
        self.assertIsNotNone(self.record().pending_access)
        self.backfill()
        pending = self.record().pending_access
        self.assertIsNotNone(pending)  # neither promoted nor put back on a guess
        self.assertEqual(self.record().version, "2.0.0")

    def test_the_backfill_reads_the_apps_own_status(self):
        self.swap()
        before = gets(self.sup)
        self.backfill()
        self.assertGreater(gets(self.sup), before)
        self.assertIsNone(self.record().pending_access)

    def test_a_list_view_settles_nothing_when_the_supervisor_cant_say_what_it_can_do(self):
        self.swap()
        view = self.list_view()
        with mock.patch.object(supervisor, "inspects_containers", return_value=None):
            services.settle_ha_access(self.record(), view)
        self.assertIsNotNone(self.record().pending_access)

    def test_an_old_supervisor_still_settles_from_its_view(self):
        self.sup.evidence = False  # no inspection to ask for: the old path stands
        supervisor.forget_capabilities()
        self.swap()
        services.settle_ha_access(self.record(), self.list_view())
        self.assertIsNone(self.record().pending_access)


class PendingSwapDeadlineTests(BoundBase):
    """An HA call on the pending token settles at most once, inside the
    RPC's one fence deadline."""

    def setUp(self):
        super().setUp()
        self.addCleanup(self.sup.release.set)
        self.queued = []
        later = mock.patch.object(services, "_run_later", self.queued.append)
        later.start()
        self.addCleanup(later.stop)
        self.addCleanup(services._settling.discard, "hello")

    def swap(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        services.update_to("hello", approve=True)
        self.new = token_for(self.record())
        self.assertIsNotNone(self.record().pending_access)

    def asks(self):
        real, calls = supervisor.get_app_bounded, []

        def timed(app_id, deadline=None):
            t0 = time.monotonic()
            try:
                return real(app_id, deadline)
            finally:
                calls.append((deadline, time.monotonic() - t0))

        return mock.patch.object(supervisor, "get_app_bounded", side_effect=timed), calls

    def test_a_hung_supervisor_holds_a_pending_swap_call_at_most_the_deadline(self):
        self.swap()
        self.sup.hang = True
        patch, calls = self.asks()
        unbounded = []

        def unbounded_ask(app_id, *a, **kw):
            unbounded.append(app_id)
            raise supervisor.SupervisorUnavailable("an unbounded ask on the write path")

        with patch, mock.patch.object(supervisor, "get_app", side_effect=unbounded_ask):
            for _ in range(5):
                t0 = time.monotonic()
                resp = self.light(self.new, "light.hall")
                took = time.monotonic() - t0
                self.assertNotEqual(resp.status_code, 200)  # no access before it settles
                self.assertLess(took, 0.5 + 0.25, took)
        self.assertEqual(len(calls), 5)  # one ask per RPC: no second settlement, no unbounded lease check
        self.assertLessEqual(max(d for _, d in calls), 0.5)
        self.assertEqual(unbounded, [])
        self.assertIsNotNone(self.record().pending_access)
        self.assertEqual(len(self.queued), 1)  # settled later, once

    def test_after_settling_the_fence_shares_the_same_deadline(self):
        self.swap()
        patch, calls = self.asks()
        with patch:
            resp = self.light(self.new, "light.hall")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertIsNone(self.record().pending_access)
        self.assertGreaterEqual(len(calls), 2)  # the settlement, then the running check
        self.assertEqual(len({d for d, _ in calls}), 1)  # one deadline for the RPC
        self.assertLessEqual(sum(d for _, d in calls), supervisor.FENCE_DEADLINE + 0.05)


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
        # A 404 that doesn't say the supervisor doesn't know the app (an older route, a proxy): None, and
        # it confirms nothing, so the last view isn't forgotten either.
        with mock.patch.object(supervisor, "get_app_bounded", side_effect=supervisor.NotFound("no route", 404)):
            self.assertIsNone(supervisor.running_view("hello"))
        self.assertIn("hello", supervisor._views)
        # An app the supervisor says it doesn't know: None, and its last view is forgotten.
        gone = supervisor.NotFound("gone", 404, {"error": "app_not_found", "app": "hello"})
        with mock.patch.object(supervisor, "get_app_bounded", side_effect=gone):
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

    def test_a_refusal_committing_during_the_gate_check_is_never_missed(self):
        for n in range(14, 0, -1):
            self.write(n)
        self.assertTrue(ha_policy.gate(self.today)["ok"])
        # A refusal is in flight as the check starts; it commits its count
        # and drops its marker at each point of the check in turn.
        for name in ("in_flight", "pending_gaps", "_shadow_rows"):
            for when in ("before", "after"):
                with self.subTest(at=name, when=when):
                    HaShadowCount.objects.filter(day=self.today).delete()
                    marker = ha_policy.begin(self.app)
                    real = getattr(ha_policy, name)

                    def refusal_commits():
                        ha_policy.record(self.app, kind="scoped", instance="ha", domain="switch",
                                         service="turn_on", targets=("switch.b",), would_refuse=True,
                                         reason="not_granted", ok=False, marker=marker)

                    def hooked(*a, _real=real, _when=when, **kw):
                        if _when == "before":
                            refusal_commits()
                        out = _real(*a, **kw)
                        if _when == "after":
                            refusal_commits()
                        return out

                    with mock.patch.object(ha_policy, name, side_effect=hooked):
                        g = ha_policy.gate(self.today)
                    self.assertFalse(g["ok"], g)
                    self.assertTrue({"refusals", "in_flight"} & {p["kind"] for p in g["problems"]}, g)
                    self.assertFalse(marker.path.exists())  # it did commit and drop its marker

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


# --- 10. an inspected container's missing fingerprint promotes nothing -----------------------

class NullFingerprintTests(BoundBase):
    def test_a_running_matching_image_with_a_null_fingerprint_is_not_promoted(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        old = token_for(self.record())
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        services.update_to("hello", approve=True)
        new = token_for(self.record())
        # Inspected: running, the pending version's image, but no token
        # fingerprint (the supervisor's record still names the new token).
        self.sup.container_token = ""
        view = supervisor.get_app("hello")
        self.assertIs(view["running"], True)
        self.assertIsNone(view["container_token_id"])
        self.assertIsNotNone(tokens.authenticate(new))  # the new token was presented (seen)
        self.assertTrue(self.record().pending_access["seen"])
        self.assertNotEqual(self.light(new, "light.hall").status_code, 200)
        services.settle_ha_access(self.record(), supervisor.get_app("hello"))
        services.settle_pending_access()
        record = self.record()
        self.assertIsNotNone(record.pending_access)  # not promoted
        self.assertEqual(record.ha_generation, record.pending_access["old_generation"])
        self.assertIsNotNone(tokens.authenticate(old))  # the old credential is kept
        # The fingerprint that names the new generation does promote.
        self.sup.container_token = None
        services.settle_pending_access()
        self.assertIsNone(self.record().pending_access)
        self.assertEqual(self.light(new, "light.hall").status_code, 200)


# --- 11. no supervisor ask on the broker's request path escapes the RPC's deadline -----------

class RequestPathDeadlineTests(BoundBase):
    """Every supervisor ask an HA RPC can make (the capability probe on a
    cold cache, a stale lease's busy check, the running view) shares the
    RPC's one deadline: the fence (settle_presented + ha_access_now) never
    takes more than 500 ms, and nothing on it asks unbounded."""

    def setUp(self):
        super().setUp()
        self.gate = threading.Event()
        self.addCleanup(self.gate.set)
        self.addCleanup(self.sup.release.set)
        self.addCleanup(setattr, self.sup, "before", None)
        later = mock.patch.object(services, "_run_later", lambda fn: None)
        later.start()
        self.addCleanup(later.stop)
        self.addCleanup(services._settling.discard, "hello")
        self.fence, self.unbounded = [], []
        for name in ("settle_presented", "ha_access_now"):
            real = getattr(services, name)
            patch = mock.patch.object(services, name, side_effect=self._timed(real))
            patch.start()
            self.addCleanup(patch.stop)

    def _timed(self, real):
        def run(*args, **kwargs):
            t0 = time.monotonic()
            try:
                return real(*args, **kwargs)
            finally:
                self.fence.append(time.monotonic() - t0)
        return run

    def hang(self, *paths, answer_first=0):
        """GETs to ``paths`` hang (until the test ends), after the first
        ``answer_first`` of each RPC."""
        self.answered = 0

        def before(request):
            if request.method == "GET" and (not paths or request.url.path in paths):
                if self.answered < answer_first:
                    self.answered += 1
                    return
                self.gate.wait(5)
        self.sup.before = before

    def rpc(self, call):
        """``call()``'s response and the time its fence took."""
        self.fence.clear()
        self.answered = 0
        caller = threading.current_thread()

        def sync_client(timeout):
            # Only the request's own thread (background work, e.g. the guest
            # check lifecycle.seen queues, is off the request path).
            if threading.current_thread() is caller:
                import traceback
                self.unbounded.append((timeout, ''.join(traceback.format_stack(limit=14))))
            raise __import__("httpx").ConnectError("an unbounded supervisor ask on the request path")

        with mock.patch.object(supervisor, "_sync_client", side_effect=sync_client):
            resp = call()
        return resp, sum(self.fence)

    def asked(self, path):
        return sum(1 for r in self.sup.requests if r.url.path == path)

    def stale_lease(self):
        AppLease.objects.create(app_id="hello", op="update", token="gone", boot_id=leases.boot_id(),
                                heartbeat=timezone.now() - datetime.timedelta(seconds=2 * leases.STALE_AFTER),
                                holder="a worker that died")

    def swap(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        services.update_to("hello", approve=True)
        self.assertIsNotNone(self.record().pending_access)
        return token_for(self.record())

    def assert_bounded(self, call, times=3):
        resps = []
        for _ in range(times):
            resp, took = self.rpc(call)
            self.assertLessEqual(took, 0.5, took)
            resps.append(resp)
        self.assertEqual(self.unbounded, [])
        return resps

    def post_targets(self, token):
        limiter.reset()
        return self.client.post("/_broker/rpc/ha.targets", json.dumps({"domain": "light", "service": "turn_on"}),
                                content_type="application/json", SERVER_PORT="8099",
                                HTTP_AUTHORIZATION=f"Bearer {token}")

    def test_a_cold_capability_cache_against_a_hung_supervisor(self):
        # A view without container evidence makes the settlement ask what
        # the supervisor can do (an inspected view never needs to).
        self.sup.evidence = False
        supervisor.forget_capabilities()
        new = self.swap()
        supervisor.forget_capabilities()
        self.hang("/healthz")
        before = self.asked("/healthz")
        for resp in self.assert_bounded(lambda: self.light(new, "light.hall")):
            self.assertNotEqual(resp.status_code, 200)  # nothing settles on a guess
        self.assertGreater(self.asked("/healthz"), before)  # it was asked, bounded
        self.assertIsNotNone(self.record().pending_access)
        self.sup.before = None
        supervisor.forget_capabilities()
        self.light(new, "light.hall")  # it answers (too old to inspect): settled from its view
        self.assertIsNone(self.record().pending_access)

    def test_a_stale_lease_against_a_hung_supervisor_on_a_pending_swap(self):
        new = self.swap()
        self.stale_lease()
        self.hang("/apps/hello")
        before = self.asked("/apps/hello")
        for resp in self.assert_bounded(lambda: self.light(new, "light.hall")):
            self.assertNotEqual(resp.status_code, 200)
        self.assertGreater(self.asked("/apps/hello"), before)  # the busy check asked, bounded
        self.assertTrue(AppLease.objects.filter(app_id="hello", token="gone").exists())  # not taken on a guess
        self.sup.before = None
        supervisor.forget_views()
        self.assertEqual(self.light(new, "light.hall").status_code, 200)  # idle: taken over, settled
        self.assertIsNone(self.record().pending_access)

    def test_a_stale_lease_against_a_hung_supervisor_on_a_build_mismatch(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        token = token_for(self.record())
        self.sup.container_image_for = lambda app_id, ver: OLD_BUILD  # an older build runs
        self.stale_lease()
        self.hang("/apps/hello", answer_first=1)  # the running view answers; the busy check hangs
        for resp in self.assert_bounded(lambda: self.light(token)):
            self.assertEqual(self.reason(resp), "not_ready")
        self.assertEqual(ha_policy.current_grants(self.record()), [KITCHEN])  # nothing dropped on a guess
        self.sup.before = None
        time.sleep(supervisor.OUTAGE_BACKOFF + 0.05)  # the hung busy check started the backoff
        self.assert_no_writes(token, "light.kitchen")  # idle, asked again: reconciled
        self.assertEqual(ha_policy.current_grants(self.record()), [])

    def wholly_hung(self):
        """The class: a cold capability cache, a stale lease and every
        supervisor GET hung."""
        supervisor.forget_capabilities()
        self.stale_lease()
        self.hang()

    def test_a_legacy_write_and_targets_against_a_wholly_hung_supervisor(self):
        self.publish(v("1.0.0", LEGACY))
        services.install("hello")
        legacy = token_for(self.record())
        self.wholly_hung()
        self.assertEqual(ha_policy.mode(), "log")
        for resp in self.assert_bounded(lambda: self.light(legacy, "light.hall")):
            self.assertEqual(resp.status_code, 200, resp.content)  # legacy in log mode: never refused
        self.assert_bounded(lambda: self.post_targets(legacy), times=1)

    def test_a_scoped_write_and_targets_against_a_wholly_hung_supervisor(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        token = token_for(self.record())
        supervisor.forget_views()  # no last good view
        self.wholly_hung()
        for resp in self.assert_bounded(lambda: self.light(token)):
            self.assertEqual(self.reason(resp), "not_ready")
        self.assert_bounded(lambda: self.post_targets(token), times=1)

    def test_a_pending_swap_and_targets_against_a_wholly_hung_supervisor(self):
        new = self.swap()
        self.wholly_hung()
        for resp in self.assert_bounded(lambda: self.light(new, "light.hall")):
            self.assertNotEqual(resp.status_code, 200)
        self.assert_bounded(lambda: self.post_targets(new), times=1)
        self.assertIsNotNone(self.record().pending_access)

    def test_a_scoped_request_path_never_changes_anything_at_the_supervisor(self):
        with supervisor.asks_by(time.monotonic() + 1):
            with self.assertRaises(supervisor.NotSent):
                supervisor.request("POST", "/apps/hello/start")
        self.assertFalse(any(r.method != "GET" for r in self.sup.requests if r.url.path == "/apps/hello/start"))


# --- 12. ``seen`` is never evidence on an inspecting supervisor ---------------------------

class SeenIsNotEvidenceTests(BoundBase):
    """``seen`` says a container once presented the new token, not that one
    runs it now. On a supervisor that inspects containers only the running
    container's fingerprint binds a generation; without it the swap stays
    pending (the old credential keeps the old access, the new one none)."""

    def swap_seen(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        self.old = token_for(self.record())
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        services.update_to("hello", approve=True)
        self.new = token_for(self.record())
        self.assertIsNotNone(tokens.authenticate(self.new))  # presented once: seen
        self.assertTrue(self.record().pending_access["seen"])

    def assert_still_pending(self, old_kept=True):
        services.settle_ha_access(self.record(), supervisor.get_app("hello"))
        services.settle_pending_access()
        record = self.record()
        self.assertIsNotNone(record.pending_access)  # neither promoted nor put back on ``seen``
        self.assertEqual(record.ha_generation, record.pending_access["old_generation"])
        if old_kept:
            self.assertIsNotNone(tokens.authenticate(self.old))  # the old credential is kept
        self.assertNotEqual(self.light(self.new, "light.hall").status_code, 200)

    def test_a_failed_swap_running_with_no_fingerprint_stays_pending(self):
        self.swap_seen()
        self.sup.status, self.sup.container_token = "failed", ""
        self.assertIs(supervisor.get_app("hello")["running"], True)
        self.assert_still_pending()

    def test_a_failed_swap_whose_record_says_no_token_was_sent_stays_pending_while_one_runs(self):
        # A lost answer to the PUT put the row back (no token change on
        # record), but an inspected container runs, presenting no token the
        # hub can name: the record isn't evidence of what it runs.
        self.swap_seen()
        AppInstall.objects.filter(pk=self.record().pk).update(settings_pending=False)
        self.sup.status, self.sup.container_token = "failed", ""
        self.assert_still_pending(old_kept=False)

    def test_another_version_running_with_no_fingerprint_stays_pending(self):
        self.swap_seen()
        self.sup.apps["hello"]["version"] = "1.0.0"  # the old version runs, inspected, no token
        self.sup.container_token = ""
        self.assert_still_pending()

    def test_a_failed_swap_with_no_container_after_the_token_was_sent_stays_pending(self):
        self.swap_seen()
        self.sup.status, self.sup.running = "failed", False
        self.assertTrue(self.record().settings_pending)
        self.assert_still_pending()

    def test_the_fingerprint_settles_it(self):
        self.swap_seen()
        self.sup.status, self.sup.container_token = "failed", ""
        self.assert_still_pending()
        self.sup.container_token = None  # the container presents the token the supervisor holds
        services.settle_pending_access()
        record = self.record()
        self.assertIsNone(record.pending_access)  # put back, bound to the generation that runs
        self.assertEqual(record.ha_generation, record.generation)

    def test_an_old_supervisor_still_settles_on_its_record(self):
        self.sup.evidence = False
        supervisor.forget_capabilities()
        self.swap_seen()
        self.sup.status = "failed"
        services.settle_pending_access()
        self.assertIsNone(self.record().pending_access)


# --- 13. every bounded ask on the request path honours the outage backoff ----------------

class BackoffAskCountTests(RequestPathDeadlineTests):
    """Against a hung supervisor, consecutive HA RPCs ask it at most once or
    twice in a second, whatever path they take (the running view, a
    settlement, a stale lease's busy check, a cold capability probe)."""

    RPCS = 10

    def gets_now(self):
        return sum(1 for r in self.sup.requests if r.method == "GET")

    def burst(self, call):
        before, t0 = self.gets_now(), time.monotonic()
        for _ in range(self.RPCS):
            resp, took = self.rpc(call)
            self.assertLessEqual(took, 0.5, took)
        self.assertLess(time.monotonic() - t0, supervisor.OUTAGE_BACKOFF + 0.5)
        self.assertEqual(self.unbounded, [])
        return self.gets_now() - before

    def test_scoped_writes(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        token = token_for(self.record())
        self.light(token)
        self.hang()
        self.assertLessEqual(self.burst(lambda: self.light(token)), 2)

    def test_legacy_writes_in_log_mode(self):
        self.publish(v("1.0.0", LEGACY))
        services.install("hello")
        token = token_for(self.record())
        self.hang()
        self.assertLessEqual(self.burst(lambda: self.light(token, "light.hall")), 2)

    def test_a_pending_swap_settling_on_use(self):
        new = self.swap()
        self.hang()
        self.assertLessEqual(self.burst(lambda: self.light(new, "light.hall")), 2)
        self.assertIsNotNone(self.record().pending_access)

    def test_a_scoped_stale_lease_timeout_starts_the_backoff(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        token = token_for(self.record())
        self.sup.container_image_for = lambda app_id, ver: OLD_BUILD  # MISMATCH: the lease path
        self.stale_lease()
        self.hang("/apps/hello", answer_first=1)  # the view answers; the busy check hangs
        self.assertLessEqual(self.burst(lambda: self.light(token)), 2)
        self.assertEqual(ha_policy.current_grants(self.record()), [KITCHEN])

    def test_a_cold_capability_probe(self):
        self.sup.evidence = False
        supervisor.forget_capabilities()
        new = self.swap()
        supervisor.forget_capabilities()
        self.hang()
        self.assertLessEqual(self.burst(lambda: self.light(new, "light.hall")), 2)

    def test_targets(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        token = token_for(self.record())
        self.hang()
        self.assertLessEqual(self.burst(lambda: self.post_targets(token)), 2)

    def test_nothing_calls_the_bounded_transport_but_the_one_helper(self):
        import ast
        import inspect
        for module in (services, supervisor, ha_policy, tokens, leases):
            tree = ast.parse(inspect.getsource(module))
            for node in ast.walk(tree):
                if not isinstance(node, ast.FunctionDef) or node.name == "_ask":
                    continue
                for call in ast.walk(node):
                    if isinstance(call, ast.Call):
                        name = getattr(call.func, "attr", None) or getattr(call.func, "id", None)
                        self.assertNotEqual(name, "_bounded", f"{module.__name__}.{node.name} skips _ask")


# --- 14. a local condition is never a supervisor outage -----------------------------------

class LocalDeadlineTests(BoundBase):
    """The caller's own deadline running out (before the ask, or while it
    waits for a free worker) says nothing about the supervisor: that RPC
    fails closed, with no backoff and no stand-in view, and the next lookup
    (any app) still asks the supervisor fresh."""

    def gets_now(self):
        return sum(1 for r in self.sup.requests if r.method == "GET")

    def installed(self, *perms):
        self.publish(v("1.0.0", *(perms or (KITCHEN,))))
        services.install("hello")
        return token_for(self.record())

    def test_an_expired_deadline_with_a_healthy_supervisor_starts_no_backoff(self):
        self.installed()
        self.assertIsNotNone(supervisor.running_view("hello"))  # a last good view exists
        before = self.gets_now()
        self.assertIsNone(supervisor.running_view("hello", deadline=time.monotonic() - 1))  # no stand-in
        with self.assertRaises(supervisor.SupervisorError):
            supervisor.get_app_bounded("hello", time.monotonic() - 1)
        self.assertEqual(self.gets_now(), before)  # nothing was sent
        self.assertEqual(supervisor._outage_until, 0.0)  # no backoff
        # The next app's lookup asks the (healthy) supervisor fresh.
        with self.assertRaises(supervisor.NotFound):
            supervisor.get_app_bounded("other")
        self.assertEqual(self.gets_now(), before + 1)
        self.assertIsNotNone(supervisor.running_view("hello"))
        self.assertEqual(self.gets_now(), before + 2)

    def test_an_rpc_whose_deadline_is_spent_fails_closed_for_itself_only(self):
        token = self.installed()
        self.assertEqual(self.light(token).status_code, 200)
        install = self.record()
        install.fence_deadline = time.monotonic() - 1  # spent on local work (a lock wait, the DB)
        out = services.ha_access_now(install, install.generation)
        self.assertTrue(getattr(out, "running_unconfirmed", False))  # this RPC: refused
        self.assertEqual(supervisor._outage_until, 0.0)
        before = self.gets_now()
        self.assertEqual(self.light(token).status_code, 200)  # the next one asks and writes
        self.assertGreater(self.gets_now(), before)

    def test_an_ask_that_never_left_the_queue_is_not_an_outage(self):
        self.installed()
        client, _ = supervisor._fence_parts()
        busy = ThreadPoolExecutor(1)
        hold = threading.Event()
        self.addCleanup(busy.shutdown, wait=False)
        self.addCleanup(hold.set)
        busy.submit(hold.wait, 5)  # the only worker is taken (by local work)
        before = self.gets_now()
        with mock.patch.object(supervisor, "_fence_parts", return_value=(client, busy)):
            with self.assertRaises(supervisor.SupervisorError):
                supervisor.get_app_bounded("hello", time.monotonic() + 0.1)
        self.assertEqual(self.gets_now(), before)
        self.assertEqual(supervisor._outage_until, 0.0)
        self.assertIsNotNone(supervisor.running_view("hello"))  # the next ask goes out

    def test_a_real_timeout_still_starts_the_backoff(self):
        self.installed()
        self.addCleanup(self.sup.release.set)
        self.sup.hang = True
        with self.assertRaises(supervisor.SupervisorError):
            supervisor.get_app_bounded("hello")
        self.assertGreater(supervisor._outage_until, 0.0)

    def test_what_counts_as_an_outage(self):
        local = (supervisor.DeadlineSpent("spent"), supervisor.SupervisorDisabled("off"),
                 supervisor.SupervisorError("supervisor reply too big"), supervisor.SupervisorError("no", 401))
        real = (supervisor.SupervisorNoReply("late"), supervisor.NotSent("refused"),
                supervisor.SupervisorUnavailable("gone"), supervisor.SupervisorError("bad gateway", 502))
        for exc in local:
            self.assertFalse(supervisor._outage(exc), exc)
        for exc in real:
            self.assertTrue(supervisor._outage(exc), exc)


# --- 15. the deadline is checked first, and again where the GET would leave -----------------

class _LatePool:
    """A worker pool whose workers pick a job up only after ``delay``: a
    worker that claims the job and starts after the caller's deadline."""

    def __init__(self, pool, delay):
        self.pool, self.delay = pool, delay

    def submit(self, fn, *args):
        def late():
            time.sleep(self.delay)
            return fn(*args)
        return self.pool.submit(late)


class DeadlineOrderTests(BoundBase):
    """An expired RPC fails closed even while a backoff would hand out a
    cached view; a worker that starts after the deadline sends nothing."""

    gets_now = LocalDeadlineTests.gets_now
    installed = LocalDeadlineTests.installed

    def test_an_expired_rpc_during_a_backoff_gets_no_cached_view(self):
        self.installed()
        self.assertIsNotNone(supervisor.running_view("hello"))  # a cached view exists
        supervisor._start_outage()  # a real backoff is on
        self.assertGreater(supervisor._outage_until, time.monotonic())
        before = self.gets_now()
        self.assertIsNone(supervisor.running_view("hello", deadline=time.monotonic() - 1))
        with self.assertRaises(supervisor.DeadlineSpent):
            supervisor.get_app_bounded("hello", time.monotonic() - 1)
        self.assertEqual(self.gets_now(), before)
        # The backoff (a real outage's) still hands out the cached view to a live RPC.
        self.assertIsNotNone(supervisor.running_view("hello"))

    def test_a_worker_that_starts_after_the_deadline_sends_nothing(self):
        self.installed()
        self.assertIsNotNone(supervisor.running_view("hello"))
        client, pool = supervisor._fence_parts()
        before = self.gets_now()
        with mock.patch.object(supervisor, "_fence_parts", return_value=(client, _LatePool(pool, 0.3))):
            with self.assertRaises(supervisor.DeadlineSpent):
                supervisor.get_app_bounded("hello", time.monotonic() + 0.1)
            time.sleep(0.5)  # the late worker has run by now
        self.assertEqual(self.gets_now(), before)  # no GET left after the deadline
        self.assertEqual(supervisor._outage_until, 0.0)  # and no backoff
        self.assertIsNotNone(supervisor.running_view("hello"))
        self.assertEqual(self.gets_now(), before + 1)

    def test_a_worker_that_starts_in_time_and_gets_no_reply_is_a_timeout(self):
        self.installed()
        self.addCleanup(self.sup.release.set)
        self.sup.hang = True
        with self.assertRaises(supervisor.SupervisorNoReply):
            supervisor.get_app_bounded("hello", time.monotonic() + 0.1)
        self.assertGreater(supervisor._outage_until, 0.0)
