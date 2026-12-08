"""M8a-1 (f2, plan §2.10): hub wakes of sleeping on-demand apps (``broker.wake``).

- at most one wake per install per window: a flood is one cold start, and the rest fold into one deferred
  wake at the window's end, counted (not audited one by one);
- every wake is rechecked when it runs, and each reason not to wake drops it, audited: the admin's stop, a
  crash backoff, a token change, a disabled install, an app with no status hook, an app that is awake already
  (absorbed: only its tile is read again), and for a scoped wake a key it can no longer see (r1 H2: revoked
  after the request, kept with the deferred wake and merged when coalesced);
- the start is conditional (``if_desired: idle``) on the supervisor's own route: a supervisor that changed its
  mind (409) wins, and one without the route (old, or rolled back after a capability probe) starts nothing and
  is never sent a plain start instead (r1 H4);
- claimed, not consumed (r1 M5): a crash between the claim and the outcome runs the wake again after the
  lease, at most MAX_TRIES times;
- only the hub wakes: ``events.publish`` can't carry ``wake``; ``status.refresh`` only re-reads the app's tile.
"""
import json
import threading
import time
from datetime import timedelta
from unittest import mock

import httpx
from django.db import transaction
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from broker import ratelimit, rpc, supervisor, wake
from broker.models import AppInstall, AuditEntry, WakeState
from broker.tests.base import TEST_IMAGE, make_install, manifest, reset_broker, supervisor_runs_installs

READ = "appliances.read:water_heater/1"
#: The real one, before WakeBase patches it.
REAL_START = supervisor.start
#: What the scope check below says the app can see now.
VISIBLE = set()
CHECK = "broker.tests.test_wake.visible"


def visible(install, keys):
    return any(k in VISIBLE for k in keys)


def scoped(*keys):
    return {CHECK: list(keys)}


class _WakeSetup:
    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        m = manifest(id="appl", permissions=[READ], wake_every=900)
        m["hooks"] = sorted(set(m.get("hooks") or ()) | {"status"})
        self.install = make_install("appl", runtime="container", lifecycle="on_demand", manifest=m,
                                    manifest_image=TEST_IMAGE, generation=3)
        supervisor_runs_installs(self)
        self.view = {"running": False, "desired": "idle"}
        self.healthy = True
        self.started, self.pulled = [], []
        for p in (mock.patch("broker.supervisor.enabled", return_value=True),
                  mock.patch("broker.supervisor.get_app", side_effect=lambda app_id, **kw: dict(self.view)),
                  mock.patch("broker.supervisor.start", side_effect=self.start),
                  mock.patch("broker.supervisor.health", side_effect=lambda app_id: {"healthy": self.healthy}),
                  mock.patch("hub.status.pull", side_effect=lambda app_id, **kw: self.pulled.append(app_id) or 1)):
            p.start()
            self.addCleanup(p.stop)
        self.t0 = timezone.now()

    def start(self, app_id, wait=True, if_desired=None, not_after=None):
        self.started.append((app_id, if_desired))
        self.view = {"running": True, "desired": "running"}
        return {"healthy": True}

    def at(self, seconds):
        return self.t0 + timedelta(seconds=seconds)

    def audits(self):
        return list(AuditEntry.objects.filter(op=wake.OP).order_by("id").values_list("allowed", "detail"))


class WakeBase(_WakeSetup, TestCase):
    pass


class CapTests(WakeBase):
    def test_a_flood_is_one_wake_per_window(self):
        self.assertEqual(wake.request(self.install, "appliances_changed", now=self.t0), "due")
        self.assertEqual(wake.run_due(now=self.t0), [("appl", "woken")])
        self.assertEqual(self.started, [("appl", "idle")])
        self.assertEqual(self.pulled, ["appl"])
        self.view = {"running": False, "desired": "idle"}  # back to sleep
        for i in range(999):
            self.assertEqual(wake.request(self.install, "appliances_changed", now=self.at(1 + i * 0.06)),
                             "coalesced")
        self.assertEqual(wake.run_due(now=self.at(60)), [])
        self.assertEqual(wake.run_due(now=self.at(299)), [])
        self.assertEqual(wake.run_due(now=self.at(300)), [("appl", "woken")])
        self.assertEqual(len(self.started), 2)
        audits = self.audits()
        self.assertEqual([a for a, _d in audits], [True, True])
        self.assertIn("coalesced=0", audits[0][1])
        self.assertIn("coalesced=999", audits[1][1])
        self.assertIn("actor=hub", audits[1][1])
        state = WakeState.objects.get(install_id=self.install.pk)
        self.assertIsNone(state.deferred_until)
        self.assertEqual(state.coalesced, 0)

    def test_after_the_window_a_request_is_due_at_once(self):
        wake.request(self.install, "x", now=self.t0)
        wake.run_due(now=self.t0)
        self.view = {"running": False, "desired": "idle"}
        self.assertEqual(wake.request(self.install, "x", now=self.at(301)), "due")
        self.assertEqual(wake.run_due(now=self.at(301)), [("appl", "woken")])

    def test_a_dropped_wake_still_starts_the_window(self):
        self.view = {"running": False, "desired": "stopped"}
        wake.request(self.install, "x", now=self.t0)
        self.assertEqual(wake.run_due(now=self.t0), [("appl", "desired_stopped")])
        self.view = {"running": False, "desired": "idle"}
        self.assertEqual(wake.request(self.install, "x", now=self.at(10)), "coalesced")
        self.assertEqual(wake.run_due(now=self.at(10)), [])


class RecheckTests(WakeBase):
    """Each reason not to wake, as a table: the change lands between the request and the wake."""

    def test_every_reason_drops_it_and_is_audited(self):
        def no_status():
            m = dict(self.install.manifest, hooks=[h for h in self.install.manifest["hooks"] if h != "status"])
            AppInstall.objects.filter(pk=self.install.pk).update(manifest=m)

        def no_supervisor():
            supervisor.get_app.side_effect = supervisor.SupervisorError("down")

        cases = (
            ("an admin's stop", lambda: setattr(self, "view", {"running": False, "desired": "stopped"}),
             "desired_stopped"),
            ("a crash backoff", lambda: setattr(self, "view", {"running": False, "desired": "running",
                                                                "failures": 3}), "desired_running"),
            ("the key it was for is no longer visible", VISIBLE.clear, "out_of_scope"),
            ("a token change", lambda: AppInstall.objects.filter(pk=self.install.pk).update(
                generation=self.install.generation + 1),
             "generation_changed"),
            ("disabled", lambda: AppInstall.objects.filter(pk=self.install.pk).update(enabled=False), "disabled"),
            ("always on", lambda: AppInstall.objects.filter(pk=self.install.pk).update(lifecycle="always"),
             "not_on_demand"),
            ("no status hook", no_status, "no_status"),
            ("no supervisor view", no_supervisor, "supervisor_unavailable"),
        )
        for i, (name, change, reason) in enumerate(cases):
            with self.subTest(name):
                AppInstall.objects.filter(pk=self.install.pk).update(
                    granted_permissions=[READ], enabled=True, lifecycle="on_demand",
                    manifest=self.install.manifest)
                self.install.refresh_from_db()  # the update may move the token generation
                supervisor.get_app.side_effect = lambda app_id, **kw: dict(self.view)
                self.view = {"running": False, "desired": "idle"}
                WakeState.objects.all().delete()
                AuditEntry.objects.all().delete()
                self.started.clear()
                VISIBLE.clear()
                VISIBLE.add("heater")
                self.addCleanup(VISIBLE.clear)
                wake.request(self.install, "appliances_changed", now=self.at(i), scope=scoped("heater"))
                change()
                self.assertEqual(wake.run_due(now=self.at(i)), [("appl", reason)])
                self.assertEqual(self.started, [])
                self.assertEqual(len(self.audits()), 1)
                allowed, detail = self.audits()[0]
                self.assertFalse(allowed)
                self.assertIn(f"reason={reason}", detail)

    def test_an_awake_app_is_not_started_but_its_tile_is_read(self):
        self.view = {"running": True, "desired": "running"}
        wake.request(self.install, "x", now=self.t0)
        self.assertEqual(wake.run_due(now=self.t0), [("appl", "awake")])
        self.assertEqual(self.started, [])
        self.assertEqual(self.pulled, ["appl"])


class ConditionalStartTests(WakeBase):
    def test_a_supervisor_that_changed_its_mind_wins(self):
        for exc, reason in ((supervisor.Conflict("x", 409, {"kind": "desired_changed", "desired": "stopped"}),
                             "desired_changed"),
                            (supervisor.Conflict("x", 409, {"kind": "busy"}), "conflict"),
                            (supervisor.Unsupported("old"), "supervisor_unsupported"),
                            (supervisor.SupervisorError("boom", 500), "start_failed")):
            with self.subTest(reason):
                WakeState.objects.all().delete()
                AuditEntry.objects.all().delete()
                with mock.patch("broker.supervisor.start", side_effect=exc):
                    wake.request(self.install, "x", now=self.t0)
                    self.assertEqual(wake.run_due(now=self.t0), [("appl", reason)])
                self.assertEqual([a for a, _d in self.audits()], [False])
                self.assertEqual(self.pulled, [])

    def real_supervisor(self, routes):
        """The real ``supervisor.start`` over HTTP to a fake supervisor that has ``routes`` ({path suffix:
        reply}); every request it gets is kept in ``self.sent``."""
        self.sent = []

        def handle(req):
            self.sent.append((req.method, req.url.path, req.content))
            for suffix, (status, body) in routes.items():
                if req.url.path.endswith(suffix):
                    return httpx.Response(status, json=body)
            return httpx.Response(404, json={"detail": "Not Found"})  # FastAPI: no such route

        for p in (mock.patch.object(supervisor, "transport", httpx.MockTransport(handle)),
                  mock.patch.object(supervisor, "_token", return_value="t"),
                  mock.patch.object(supervisor, "socket_path", return_value="/x.sock")):
            p.start()
            self.addCleanup(p.stop)

    NEW = {"/start": (200, {"healthy": True}), "/wake": (200, {"healthy": True})}
    OLD = {"/start": (200, {"healthy": True})}  # a supervisor from before conditional starts
    OLD_405 = {"/start": (200, {"healthy": True}), "/wake": (405, {"detail": "Method Not Allowed"})}

    def test_a_conditional_start_goes_only_to_the_conditional_route(self):
        self.real_supervisor(self.NEW)
        REAL_START("appl", if_desired="idle")
        self.assertEqual([(m, path) for m, path, _b in self.sent], [("POST", "/apps/appl/wake")])
        body = json.loads(self.sent[0][2])
        self.assertEqual(set(body), {"if_desired", "not_after"})
        self.assertEqual(body["if_desired"], "idle")
        # f2 r3 H1: a near deadline, inside the request's own timeout.
        self.assertLess(abs(body["not_after"] - (time.time() + supervisor.WAKE_DEADLINE)), 1.0)
        self.assertLess(supervisor.WAKE_DEADLINE, supervisor.TIMEOUT.read)
        REAL_START("appl")  # unconditional: as before, no body
        self.assertEqual(self.sent[-1][:2], ("POST", "/apps/appl/start"))
        self.assertEqual(self.sent[-1][2], b"")

    def test_a_supervisor_without_the_route_starts_nothing(self):
        """Whatever a capability probe said before (here: it said yes, then the supervisor was rolled back):
        the request itself is refused, and nothing falls back to /start."""
        for name, routes in (("404", self.OLD), ("405", self.OLD_405)):
            with self.subTest(name):
                self.real_supervisor(routes)
                with mock.patch.object(supervisor, "health_info", return_value={"conditional_start": 1}):
                    with self.assertRaises(supervisor.Unsupported):
                        REAL_START("appl", if_desired="idle")
                self.assertEqual([path for _m, path, _b in self.sent], ["/apps/appl/wake"])

    def test_capability_then_downgrade_drops_the_wake(self):
        """End to end through ``run_due``: a new supervisor wakes it; the same hub process then talks to a
        rolled-back one; the next wake is dropped (audited) and the app isn't started."""
        supervisor.start.side_effect = REAL_START
        self.real_supervisor(self.NEW)
        wake.request(self.install, "x", now=self.t0)
        self.assertEqual(wake.run_due(now=self.t0), [("appl", "woken")])
        self.real_supervisor(self.OLD)
        wake.request(self.install, "x", now=self.at(400))
        self.assertEqual(wake.run_due(now=self.at(400)), [("appl", "supervisor_unsupported")])
        self.assertEqual([path for _m, path, _b in self.sent], ["/apps/appl/wake"])
        self.assertFalse(self.audits()[-1][0])

    def test_a_supervisor_without_the_deadline_field_starts_nothing(self):
        """f2 r3 H1: a supervisor that takes the condition but not the deadline (``extra=forbid``: 422) is
        refused as unsupported: an undeadlined start is never sent instead."""
        self.real_supervisor({"/start": (200, {}), "/wake": (422, {"detail": [
            {"type": "extra_forbidden", "loc": ["body", "not_after"], "msg": "Extra inputs are not permitted"}]})})
        with self.assertRaises(supervisor.Unsupported):
            REAL_START("appl", if_desired="idle")
        self.assertEqual([path for _m, path, _b in self.sent], ["/apps/appl/wake"])

    def test_a_deadline_refusal_keeps_the_claim(self):
        """409 ``deadline_passed``: the supervisor got to it too late and started nothing; try again later."""
        with mock.patch("broker.supervisor.start",
                        side_effect=supervisor.Conflict("late", 409, {"kind": "deadline_passed"})):
            wake.request(self.install, "x", now=self.t0)
            self.assertEqual(wake.run_due(now=self.t0), [("appl", "busy")])
        self.assertIsNotNone(WakeState.objects.get().claim)
        self.assertEqual(self.started, [])

    def test_the_supervisors_own_no_such_app_stays_not_found(self):
        self.real_supervisor({"/wake": (404, {"error": "app_not_found", "app": "appl"})})
        with self.assertRaises(supervisor.NotFound) as caught:
            REAL_START("appl", if_desired="idle")
        self.assertNotIsInstance(caught.exception, supervisor.Unsupported)


class ScopeTests(WakeBase):
    """r1 H2: a wake for a change is justified only by keys the app may still see when it runs."""

    def setUp(self):
        super().setUp()
        VISIBLE.clear()
        VISIBLE.update({"heater", "pump"})
        self.addCleanup(VISIBLE.clear)

    def test_revoked_after_the_request_wakes_nothing(self):
        for when in ("due", "deferred"):
            with self.subTest(when):
                WakeState.objects.all().delete()
                VISIBLE.update({"heater", "pump"})
                now = self.at(0)
                if when == "deferred":
                    WakeState.objects.create(install_id=self.install.pk, last_wake_at=self.at(-10))
                self.assertEqual(wake.request(self.install, "x", now=now, scope=scoped("heater")),
                                 "due" if when == "due" else "coalesced")
                VISIBLE.discard("heater")  # an unshare, an unbind, a removal, a lost grant
                self.assertEqual(wake.run_due(now=self.at(400)), [("appl", "out_of_scope")])
                self.assertEqual(self.started, [])

    def test_the_deferred_wake_keeps_every_coalesced_key(self):
        WakeState.objects.create(install_id=self.install.pk, last_wake_at=self.t0)
        wake.request(self.install, "x", now=self.at(1), scope=scoped("heater"))
        wake.request(self.install, "x", now=self.at(2), scope=scoped("pump"))
        self.assertEqual(WakeState.objects.get().deferred_scope, {CHECK: ["heater", "pump"]})
        VISIBLE.discard("heater")
        self.assertEqual(wake.run_due(now=self.at(300)), [("appl", "woken")])  # pump still justifies it

    def test_merge_rules(self):
        self.assertIsNone(wake.merge_scope(None, scoped("a")))
        self.assertIsNone(wake.merge_scope(scoped("a"), None))
        self.assertEqual(wake.merge_scope(scoped("a", "b"), scoped("b", "c")), {CHECK: ["a", "b", "c"]})
        many = wake.merge_scope(scoped(*map(str, range(200))), scoped(*map(str, range(150, 400))))
        self.assertEqual(len(many[CHECK]), wake.MAX_KEYS)
        self.assertEqual(wake.request(self.install, "x", scope={CHECK: []}), "empty")
        self.assertFalse(WakeState.objects.exists())

    def test_a_token_rotation_never_merges_old_scope(self):
        """r2 M3: deferred work asked for one generation isn't merged into a request for the next; only the
        new request stands (whatever the old one was: scoped or unscoped)."""
        for old in (scoped("heater"), None):
            with self.subTest(old=old):
                WakeState.objects.all().delete()
                AppInstall.objects.filter(pk=self.install.pk).update(generation=3)
                self.install.refresh_from_db()
                WakeState.objects.create(install_id=self.install.pk, last_wake_at=self.t0)
                wake.request(self.install, "old", now=self.at(1), scope=old)
                AppInstall.objects.filter(pk=self.install.pk).update(generation=4)  # a token rotation
                self.install.refresh_from_db()
                wake.request(self.install, "new", now=self.at(2), scope=scoped("pump"))
                state = WakeState.objects.get()
                self.assertEqual((state.deferred_gen, state.deferred_scope, state.deferred_event),
                                 (4, scoped("pump"), "new"))
                VISIBLE.discard("pump")
                self.assertEqual(wake.run_due(now=self.at(300)), [("appl", "out_of_scope")])  # never "heater"
                VISIBLE.add("pump")
        # Same generation: still merged.
        WakeState.objects.all().delete()
        WakeState.objects.create(install_id=self.install.pk, last_wake_at=self.t0)
        wake.request(self.install, "a", now=self.at(1), scope=scoped("heater"))
        wake.request(self.install, "b", now=self.at(2), scope=scoped("pump"))
        self.assertEqual(WakeState.objects.get().deferred_scope, scoped("heater", "pump"))

    def test_an_unscoped_wake_is_not_narrowed_by_a_scoped_one(self):
        WakeState.objects.create(install_id=self.install.pk, last_wake_at=self.t0)
        wake.request(self.install, "status_read", now=self.at(1))
        wake.request(self.install, "x", now=self.at(2), scope=scoped("heater"))
        self.assertIsNone(WakeState.objects.get().deferred_scope)
        VISIBLE.clear()
        self.assertEqual(wake.run_due(now=self.at(300)), [("appl", "woken")])

    def test_a_check_that_fails_wakes_nothing(self):
        for check in (CHECK + "_missing", "no.such.module.check"):
            with self.subTest(check):
                WakeState.objects.all().delete()
                wake.request(self.install, "x", now=self.at(0), scope={check: ["heater"]})
                self.assertEqual(wake.run_due(now=self.at(0)), [("appl", "out_of_scope")])
        with mock.patch(f"{__name__}.visible", side_effect=RuntimeError("boom")):
            WakeState.objects.all().delete()
            wake.request(self.install, "x", now=self.at(0), scope=scoped("heater"))
            self.assertEqual(wake.run_due(now=self.at(0)), [("appl", "out_of_scope")])
        self.assertEqual(self.started, [])


class LeaseTests(WakeBase):
    """r1 M5: claimed work survives a restart between the claim and its outcome."""

    def crash(self, *args):
        raise SystemExit("the process died mid-wake")

    def test_a_crash_after_the_claim_runs_again_after_the_lease(self):
        wake.request(self.install, "x", now=self.t0)
        with self.assertRaises(SystemExit):
            wake.run_due(now=self.t0, wake=self.crash)
        state = WakeState.objects.get()
        self.assertIsNotNone(state.claim)
        self.assertEqual(wake.run_due(now=self.at(wake.LEASE - 1)), [])  # still leased
        self.assertEqual(wake.run_due(now=self.at(wake.LEASE + 1)), [("appl", "woken")])
        state.refresh_from_db()
        self.assertIsNone(state.claim)
        self.assertEqual(self.started, [("appl", "idle")])

    def test_the_claim_keeps_the_scope_and_generation(self):
        VISIBLE.clear()
        VISIBLE.add("heater")
        self.addCleanup(VISIBLE.clear)
        wake.request(self.install, "x", now=self.t0, scope=scoped("heater"))
        with self.assertRaises(SystemExit):
            wake.run_due(now=self.t0, wake=self.crash)
        VISIBLE.clear()  # revoked while the claim was orphaned
        self.assertEqual(wake.run_due(now=self.at(wake.LEASE + 1)), [("appl", "out_of_scope")])
        WakeState.objects.all().delete()
        wake.request(self.install, "x", now=self.t0)
        with self.assertRaises(SystemExit):
            wake.run_due(now=self.t0, wake=self.crash)
        AppInstall.objects.filter(pk=self.install.pk).update(generation=self.install.generation + 1)
        self.assertEqual(wake.run_due(now=self.at(wake.LEASE + 1)), [("appl", "generation_changed")])

    def test_a_wake_that_keeps_crashing_is_abandoned(self):
        wake.request(self.install, "x", now=self.t0)
        t = 0
        for _ in range(wake.MAX_TRIES):
            with self.assertRaises(SystemExit):
                wake.run_due(now=self.at(t), wake=self.crash)
            t += wake.LEASE + 1
        self.assertEqual(wake.run_due(now=self.at(t)), [("appl", "abandoned")])
        self.assertIsNone(WakeState.objects.get().claim)
        self.assertEqual(self.started, [])
        self.assertIn("reason=abandoned", self.audits()[-1][1])

    def test_a_new_request_while_claimed_is_kept_for_later(self):
        wake.request(self.install, "x", now=self.t0)
        with self.assertRaises(SystemExit):
            wake.run_due(now=self.t0, wake=self.crash)
        self.assertEqual(wake.request(self.install, "y", now=self.at(5)), "coalesced")
        self.assertEqual(wake.run_due(now=self.at(wake.LEASE + 1)), [("appl", "woken")])
        self.view = {"running": False, "desired": "idle"}
        self.assertEqual(wake.run_due(now=self.at(wake.WINDOW)), [("appl", "woken")])

    def test_the_fake_wake_gets_the_scope(self):
        got = []
        wake.request(self.install, "x", now=self.t0, scope=scoped("heater"))
        wake.run_due(now=self.t0, wake=lambda *a: got.append(a) or ("appl", "ok"))
        self.assertEqual(got, [(self.install.pk, self.install.generation, "x", 0, scoped("heater"))])


class HandoffTests(WakeBase):
    def test_the_start_is_handed_off_then_health_waited_for_outside_the_locks(self):
        calls = []
        self.start = lambda app_id, wait=True, if_desired=None, not_after=None: (
            calls.append(("start", wait, if_desired)) or {})
        supervisor.start.side_effect = self.start
        supervisor.health.side_effect = lambda app_id: calls.append(("health",)) or {"healthy": True}
        wake.request(self.install, "x", now=self.t0)
        self.assertEqual(wake.run_due(now=self.t0), [("appl", "woken")])
        self.assertEqual(calls, [("start", False, "idle"), ("health",)])

    def test_an_app_that_never_gets_healthy(self):
        self.healthy = False
        with mock.patch.object(wake, "HEALTH_WAIT", 0.05), mock.patch.object(wake, "HEALTH_POLL", 0.01):
            wake.request(self.install, "x", now=self.t0)
            self.assertEqual(wake.run_due(now=self.t0), [("appl", "unhealthy")])

    def test_a_check_that_says_busy_keeps_the_claim(self):
        VISIBLE.add("heater")
        self.addCleanup(VISIBLE.clear)
        wake.request(self.install, "x", now=self.t0, scope=scoped("heater"))
        with mock.patch(f"{__name__}.visible", side_effect=wake.Busy("fence")):
            self.assertEqual(wake.run_due(now=self.t0), [("appl", "busy")])
        self.assertIsNotNone(WakeState.objects.get().claim)
        self.assertEqual(self.started, [])
        self.assertEqual(wake.run_due(now=self.at(wake.LEASE + 1)), [("appl", "woken")])


class HandoffLockTests(_WakeSetup, TransactionTestCase):
    """r2 H2: the hand-off holds the install's row FOR SHARE; a writer holding it (a grant change in
    progress) makes the wake give up within the lock timeout and keep its claim, never wait or start."""

    def test_a_held_install_row_is_busy_quickly(self):
        from django.db import connection

        if connection.vendor != "postgresql":
            self.skipTest("Postgres only")
        import threading
        import time as _time

        held, release, errors = threading.Event(), threading.Event(), []

        def hold():
            try:
                with transaction.atomic():
                    list(AppInstall.objects.select_for_update().filter(pk=self.install.pk))
                    held.set()
                    release.wait(15)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connection.close()

        t = threading.Thread(target=hold, daemon=True)
        t.start()
        self.assertTrue(held.wait(15))
        try:
            wake.request(self.install, "x", now=self.t0)
            began = _time.monotonic()
            self.assertEqual(wake.run_due(now=self.t0), [("appl", "busy")])
            self.assertLess(_time.monotonic() - began, 2.0)
            self.assertEqual(self.started, [])
            self.assertIsNotNone(WakeState.objects.get().claim)
        finally:
            release.set()
            t.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(wake.run_due(now=self.at(wake.LEASE + 1)), [("appl", "woken")])


class TimedOutHandoffTests(_WakeSetup, TransactionTestCase):
    """f2 r3 H1: the hub gives up waiting for /wake (5 s timeout) while the supervisor still has the request
    queued on the app's lock. A revoke or an unshare that commits after the hub let go must not be followed
    by a start. The supervisor decides only by the request's ``not_after``, and after a lost reply the hub
    keeps its authority locks until then, so every writer commits after the last moment the app could start.

    The fake supervisor here takes the request, answers nothing (the hub's read timeout), and decides only
    once the writer has committed (or a few seconds pass), by the real rule: start if it's not past
    ``not_after``."""

    DEADLINE = 0.6

    def setUp(self):
        super().setUp()
        from django.db import connection

        if connection.vendor != "postgresql":
            self.skipTest("Postgres only")
        p = mock.patch.object(supervisor, "WAKE_DEADLINE", self.DEADLINE)
        p.start()
        self.addCleanup(p.stop)
        self.decided = []  # (started?, at)
        self.committed = []
        from hub_settings.models import GuestShares

        GuestShares.objects.get_or_create(pk=1, defaults={"apps": [], "revision": 0})  # an unshare edits a list

    def start(self, app_id, wait=True, if_desired=None, not_after=None):
        assert not_after is not None, "a conditional start without a deadline"
        written = self.writer_committed

        def supervisor_side():
            written.wait(5)  # queued behind something on the app's lock until the writer is done
            late = time.time() > not_after
            self.decided.append((not late, time.time()))
            if not late:
                self.started.append((app_id, if_desired))

        threading.Thread(target=supervisor_side, daemon=True).start()
        self.go.set()  # the writer starts trying now
        raise supervisor.SupervisorNoReply("no reply from the supervisor: timed out")

    def _writer(self, kind):
        """A revoke (the install's row) or an unshare (the guest list), each as its real path locks."""
        from django.db import connection

        from hub import guest_access

        try:
            self.go.wait(10)
            with transaction.atomic():
                if kind == "revoke":
                    list(AppInstall.objects.select_for_update().filter(pk=self.install.pk))
                else:
                    guest_access._locked_row("test")
            self.committed.append(time.time())
        finally:
            self.writer_committed.set()
            connection.close()

    def _run(self, kind):
        self.go, self.writer_committed = threading.Event(), threading.Event()
        w = threading.Thread(target=self._writer, args=(kind,), daemon=True)
        w.start()
        wake.request(self.install, "x", now=self.t0)
        out = wake.run_due(now=self.t0)
        w.join(15)
        for _ in range(100):
            if self.decided:
                break
            time.sleep(0.05)
        return out

    def test_a_revoke_or_unshare_after_the_hub_timed_out_never_starts_the_app(self):
        for kind in ("revoke", "unshare"):
            with self.subTest(kind):
                self.decided.clear(), self.committed.clear(), self.started.clear()
                WakeState.objects.all().delete()
                out = self._run(kind)
                self.assertEqual(out, [("appl", "start_failed")])
                self.assertEqual(len(self.committed), 1)
                self.assertEqual([s for s, _at in self.decided], [False])  # refused: past its deadline
                self.assertEqual(self.started, [])

    def test_negative_control_without_the_wait_the_app_starts_after_the_revoke(self):
        """The same timing with the hub letting go at once: the writer commits, then the queued start goes
        ahead under authority the app no longer has. This is the leak the deadline closes."""
        with mock.patch.object(wake, "WAIT_OUT", False):
            self._run("revoke")
        self.assertEqual(len(self.committed), 1)
        self.assertEqual(self.started, [("appl", "idle")])
        self.assertGreater(self.decided[0][1], self.committed[0])


class OnlyTheHubWakesTests(WakeBase):
    def test_events_publish_cannot_carry_a_wake(self):
        with self.assertRaises(rpc.OpError) as caught:
            rpc.events_publish(self.install, self.install.grants, {"topic": "x", "data": {}, "wake": True})
        self.assertEqual(caught.exception.code, "invalid")
        self.assertFalse(WakeState.objects.exists())

    def test_status_refresh_rereads_only_its_own_tile(self):
        with mock.patch("hub.status.invalidate") as invalidate:
            self.assertIsNone(rpc.status_refresh(self.install, self.install.grants, {"app_id": "other"}))
        invalidate.assert_called_once_with(["appl"], "app")
        self.assertIn("status.refresh", rpc.OPS)
        self.assertIn("status.refresh", ratelimit.SLOW)
        self.assertFalse(WakeState.objects.exists())  # never a wake
