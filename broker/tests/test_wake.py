"""M8a-1 (f2, plan §2.10): hub wakes of sleeping on-demand apps (``broker.wake``).

- at most one wake per install per window: a flood is one cold start, and the rest fold into one deferred
  wake at the window's end, counted (not audited one by one);
- every wake is rechecked when it runs, and each reason not to wake drops it, audited: the admin's stop, a
  crash backoff, a lost grant, a token change, a disabled install, an app with no status hook, an app that is
  awake already (absorbed: only its tile is read again);
- the start is conditional (``if_desired: idle``): a supervisor that changed its mind (409) wins, and an old
  supervisor gets no wake at all (nothing sent);
- only the hub wakes: ``events.publish`` can't carry ``wake``; ``status.refresh`` only re-reads the app's tile.
"""
from datetime import timedelta
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from broker import ratelimit, rpc, supervisor, wake
from broker.models import AppInstall, AuditEntry, WakeState
from broker.tests.base import TEST_IMAGE, make_install, manifest, reset_broker, supervisor_runs_installs

READ = "appliances.read:water_heater/1"
#: The real one, before WakeBase patches it.
REAL_START = supervisor.start


class WakeBase(TestCase):
    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        m = manifest(id="appl", permissions=[READ], wake_every=900)
        m["hooks"] = sorted(set(m.get("hooks") or ()) | {"status"})
        self.install = make_install("appl", runtime="container", lifecycle="on_demand", manifest=m,
                                    manifest_image=TEST_IMAGE, generation=3)
        supervisor_runs_installs(self)
        self.view = {"running": False, "desired": "idle"}
        self.started, self.pulled = [], []
        for p in (mock.patch("broker.supervisor.enabled", return_value=True),
                  mock.patch("broker.supervisor.get_app", side_effect=lambda app_id, **kw: dict(self.view)),
                  mock.patch("broker.supervisor.start", side_effect=self.start),
                  mock.patch("hub.status.pull", side_effect=lambda app_id, **kw: self.pulled.append(app_id) or 1)):
            p.start()
            self.addCleanup(p.stop)
        self.t0 = timezone.now()

    def start(self, app_id, wait=True, if_desired=None):
        self.started.append((app_id, if_desired))
        self.view = {"running": True, "desired": "running"}
        return {"healthy": True}

    def at(self, seconds):
        return self.t0 + timedelta(seconds=seconds)

    def audits(self):
        return list(AuditEntry.objects.filter(op=wake.OP).order_by("id").values_list("allowed", "detail"))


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
        def lose_grant():
            AppInstall.objects.filter(pk=self.install.pk).update(granted_permissions=[])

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
            ("a lost grant", lose_grant, "not_recipient"),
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
                wake.request(self.install, "appliances_changed", now=self.at(i))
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

    def test_start_sends_the_condition_only_to_a_supervisor_that_compares_it(self):
        sent = []  # the real supervisor.start, over a fake transport
        with mock.patch("broker.supervisor.request", side_effect=lambda *a, **kw: sent.append((a, kw)) or {}):
            with mock.patch("broker.supervisor.health_info", return_value={}):
                with self.assertRaises(supervisor.Unsupported):
                    REAL_START("appl", if_desired="idle")
                self.assertEqual(sent, [])
                REAL_START("appl")  # unconditional: as before
                self.assertIsNone(sent[-1][1]["json"])
            with mock.patch("broker.supervisor.health_info", return_value={"conditional_start": 1}):
                REAL_START("appl", if_desired="idle")
                self.assertEqual(sent[-1][1]["json"], {"if_desired": "idle"})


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
