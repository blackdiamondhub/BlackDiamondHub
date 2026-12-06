"""A supervisor that can't say how an install is going right now never fails the install early.

``wait_installed`` (every install, update and rebuild waits in it) treats the supervisor's 503
``app_state_unknown`` (its Docker inspections busy or backed up, Docker slow to answer) as "ask again": it
retries with backoff until its own deadline. Only a definitive answer (failed, another build, an app the
supervisor doesn't know, any other error) ends the wait early. stack-e2e (caps) failed an install on one
such 503 while the supervisor was merely busy with concurrent installs.
"""
import types
from unittest.mock import patch

import httpx

from broker import services, supervisor
from broker.models import AppInstall

from .test_rebuilds import IMG_B, NewSupervisor, RebuildTestCase
from .test_supervisor import version

UNKNOWN = {"error": "app_state_unknown", "app": "hello", "detail": "hello: Docker inspections are backed up"}


def _unknown():
    return supervisor.SupervisorError(UNKNOWN["detail"], 503, dict(UNKNOWN))


class BusySupervisor(NewSupervisor):
    """Once the install or rebuild was taken (so only while the hub waits for it), answers ``busy`` GETs
    of the app with 503 app_state_unknown, then is ``down`` for that many more (restarting: ``ConnectError``
    or, every other one, a lost reply), then answers as usual."""

    def __init__(self):
        super().__init__()
        self.busy = 0
        self.down = 0
        self.answered_unknown = 0
        self.unreachable = 0

    def __call__(self, request):
        taken = any(r.method == "PUT" for r in self.requests)
        if request.method == "GET" and request.url.path == "/apps/hello" and taken:
            if self.busy > 0:
                self.busy -= 1
                self.answered_unknown += 1
                self.requests.append(request)
                return httpx.Response(503, json=UNKNOWN)
            if self.down > 0:
                self.down -= 1
                self.unreachable += 1
                if self.unreachable % 2:
                    raise httpx.ConnectError("connection refused", request=request)
                raise httpx.ReadTimeout("no reply", request=request)
        return super().__call__(request)


class WaitInstalledTransientTests(RebuildTestCase):
    supervisor_class = BusySupervisor

    def setUp(self):
        super().setUp()
        self.slept = []
        patcher = patch.object(services, "sleep", self.slept.append)
        patcher.start()
        self.addCleanup(patcher.stop)

    # -- through the real paths --------------------------------------------------------------------

    def test_an_install_rides_out_a_busy_supervisor(self):
        self.publish(version())
        self.sup.busy = 5
        record = services.install("hello")
        self.assertEqual(self.sup.answered_unknown, 5)
        record.refresh_from_db()
        self.assertTrue(record.enabled)
        self.assertEqual(AppInstall.objects.get().version, "1.0.0")

    def test_an_install_rides_out_a_supervisor_restart(self):
        """Busy, then restarting (connection refused, lost replies), then back: the install finishes."""
        self.publish(version())
        self.sup.busy, self.sup.down = 2, 4
        record = services.install("hello")
        self.assertEqual((self.sup.answered_unknown, self.sup.unreachable), (2, 4))
        record.refresh_from_db()
        self.assertTrue(record.enabled)

    def test_a_rebuild_rides_out_a_supervisor_restart_and_is_not_outcome_unknown(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()
        self.sup.finish_after = 2
        self.sup.down = 3
        services.update_build("hello")
        self.assertEqual(self.sup.unreachable, 3)
        self.assertEqual(self.sup.state["hello"]["image"], IMG_B)
        self.assertIn(f"updated to {IMG_B}", self.ops()[-1][2])

    def test_a_rebuild_rides_out_a_busy_supervisor_and_is_not_outcome_unknown(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()
        self.sup.finish_after = 2
        self.sup.busy = 4
        services.update_build("hello")
        self.assertEqual(self.sup.answered_unknown, 4)
        self.assertEqual(self.sup.state["hello"]["image"], IMG_B)
        self.assertIn(f"updated to {IMG_B}", self.ops()[-1][2])

    # -- the wait itself ---------------------------------------------------------------------------

    def answers(self, *items):
        """``supervisor.get_app`` answering ``items`` in turn (an exception is raised)."""
        seq = list(items)
        calls = []

        def get_app(app_id):
            calls.append(app_id)
            item = seq.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        patcher = patch.object(supervisor, "get_app", get_app)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_backs_off_while_unknown_or_unreachable_and_starts_over_after_an_answer(self):
        self.answers(_unknown(), supervisor.NotSent("supervisor unreachable: refused"),
                     supervisor.SupervisorNoReply("no reply"), supervisor.SupervisorUnavailable("timed out"),
                     _unknown(), _unknown(), {"status": "installing"}, supervisor.NotSent("refused"),
                     {"status": "installed", "image": "x"})
        self.assertEqual(services.wait_installed("hello")["status"], "installed")
        low, high = services.UNKNOWN_BACKOFF
        self.assertEqual(self.slept, [low, low * 2, low * 4, low * 8, high, high, services.POLL, low])

    def test_definitive_errors_still_end_the_wait_at_once(self):
        definitive = [
            supervisor.NotFound("unknown app hello", 404, {"error": "app_not_found", "app": "hello"}),
            supervisor.SupervisorError("docker", 500, {"detail": "docker"}),
            supervisor.SupervisorError("bad gateway", 503, {"detail": "proxy"}),  # a 503 that isn't the state
            supervisor.SupervisorError("refused the token (HTTP 401)", 401, None),
            supervisor.SupervisorDisabled("the supervisor isn't configured"),
            supervisor.Unpaired("the hub won't send it"),  # a NotSent the hub chose: never transient
        ]
        for exc in definitive:
            with self.subTest(exc=exc):
                self.slept.clear()
                calls = self.answers(exc)
                with self.assertRaises(type(exc)):
                    services.wait_installed("hello")
                self.assertEqual((len(calls), self.slept), (1, []))

    def test_a_failed_install_after_unknown_is_still_a_failure(self):
        self.answers(_unknown(), _unknown(), {"status": "failed", "error": "boom"})
        with self.assertRaisesMessage(services.InstallFailed, "install failed: boom"):
            services.wait_installed("hello")

    def test_unknown_until_the_deadline_gives_up_at_the_deadline_not_before(self):
        for name, exc in (("unknown", _unknown()),
                          ("unreachable", supervisor.NotSent("supervisor unreachable: connection refused"))):
            with self.subTest(name):
                self.slept.clear()
                now = [1000.0]

                def sleep(s, now=now):
                    self.slept.append(s)
                    now[0] += s

                fake_time = types.SimpleNamespace(monotonic=lambda now=now: now[0])
                self.answers(*[exc for _ in range(100)])
                with patch.object(services, "time", fake_time), patch.object(services, "sleep", sleep):
                    with self.assertRaises(services.ServiceError) as ctx:
                        services.wait_installed("hello", timeout=30)
                self.assertEqual(str(ctx.exception),
                                 f"hello: the supervisor couldn't say how the install went within 30s: {exc}")
                self.assertEqual(now[0], 1030.0)  # waited the whole timeout, and never past it
                self.assertLessEqual(max(self.slept), services.UNKNOWN_BACKOFF[1])

    def test_negative_control_without_the_retry_a_busy_supervisor_fails_the_install(self):
        """The fault this replaces: a wait that raises the 503 (no retry) fails the same install."""
        self.publish(version())
        self.sup.busy = 1
        with patch.object(services, "_wait_transient", lambda exc: False):
            with self.assertRaisesMessage(supervisor.SupervisorError, "backed up"):
                services.install("hello")

    def test_negative_control_without_the_retry_a_restart_fails_the_install(self):
        self.publish(version())
        self.sup.down = 1
        with patch.object(services, "_wait_transient", supervisor.state_unknown):
            with self.assertRaises(supervisor.SupervisorUnavailable):
                services.install("hello")


class StateUnknownTests(RebuildTestCase):
    supervisor_class = NewSupervisor

    def test_only_the_typed_503_is_state_unknown(self):
        self.assertTrue(supervisor.state_unknown(_unknown()))
        for exc in (supervisor.SupervisorError("x", 503, {"error": "other"}),
                    supervisor.SupervisorError("x", 500, dict(UNKNOWN)),
                    supervisor.SupervisorError("x", 503, None),
                    ValueError("x")):
            self.assertFalse(supervisor.state_unknown(exc), exc)
