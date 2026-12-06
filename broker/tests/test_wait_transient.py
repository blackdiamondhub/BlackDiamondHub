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

from .base import skip_sleep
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
        skip_sleep(self)  # the shared virtual clock: each sleep moves services.time on
        virtual = services.sleep
        self.slept = []

        def record(seconds):
            self.slept.append(seconds)
            virtual(seconds)

        patcher = patch.object(services, "sleep", record)
        patcher.start()
        self.addCleanup(patcher.stop)

    def puts(self):
        return [r for r in self.sup.requests if r.method == "PUT" and r.url.path == "/apps/hello"]

    # -- through the real paths --------------------------------------------------------------------

    def test_an_install_rides_out_a_busy_supervisor(self):
        self.publish(version())
        self.sup.busy = 5
        record = services.install("hello")
        self.assertEqual(self.sup.answered_unknown, 5)
        self.assertEqual(len(self.puts()), 1)  # asking again never resends the install
        record.refresh_from_db()
        self.assertTrue(record.enabled)
        self.assertEqual(AppInstall.objects.get().version, "1.0.0")

    def test_an_install_rides_out_a_supervisor_restart(self):
        """Busy, then restarting (connection refused, lost replies), then back: the install finishes."""
        self.publish(version())
        self.sup.busy, self.sup.down = 2, 4
        record = services.install("hello")
        self.assertEqual((self.sup.answered_unknown, self.sup.unreachable), (2, 4))
        self.assertEqual(len(self.puts()), 1)  # lost status replies never resend the install
        record.refresh_from_db()
        self.assertTrue(record.enabled)

    def test_a_rebuild_rides_out_a_supervisor_restart_and_is_not_outcome_unknown(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()
        self.sup.finish_after = 2
        self.sup.down = 3
        before = len(self.puts())
        services.update_build("hello")
        self.assertEqual(self.sup.unreachable, 3)
        self.assertEqual(len(self.puts()) - before, 1)  # one rebuild PUT, however many GETs failed
        self.assertEqual(self.sup.state["hello"]["image"], IMG_B)
        self.assertIn(f"updated to {IMG_B}", self.ops()[-1][2])

    def test_a_rebuild_rides_out_a_busy_supervisor_and_is_not_outcome_unknown(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()
        self.sup.finish_after = 2
        self.sup.busy = 4
        before = len(self.puts())
        services.update_build("hello")
        self.assertEqual(self.sup.answered_unknown, 4)
        self.assertEqual(len(self.puts()) - before, 1)
        self.assertEqual(self.sup.state["hello"]["image"], IMG_B)
        self.assertIn(f"updated to {IMG_B}", self.ops()[-1][2])

    # -- the wait itself ---------------------------------------------------------------------------

    def answers(self, *items):
        """``supervisor.get_app`` answering ``items`` in turn (an exception is raised; a callable is
        called first, e.g. to move the clock on as a slow reply would). Returns the calls as
        ``(app_id, timeout)``."""
        seq = list(items)
        calls = []

        def get_app(app_id, timeout=supervisor.TIMEOUT):
            calls.append((app_id, timeout))
            item = seq.pop(0)
            if callable(item) and not isinstance(item, Exception):
                item = item()
            if isinstance(item, Exception):
                raise item
            return item

        patcher = patch.object(supervisor, "get_app", get_app)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def clock(self, start=1000.0):
        """A clock of our own for ``services`` (``now[0]``), moved on by every recorded sleep."""
        now = [start]

        def sleep(s):
            self.slept.append(s)
            now[0] += s

        for name, value in (("time", types.SimpleNamespace(monotonic=lambda: now[0])), ("sleep", sleep)):
            patcher = patch.object(services, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return now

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
                now = self.clock()
                calls = self.bounded_answers(now, 1030.0, *[exc for _ in range(100)])
                with self.assertRaises(services.ServiceError) as ctx:
                    services.wait_installed("hello", timeout=30)
                self.assertEqual(str(ctx.exception),
                                 f"hello: the supervisor couldn't say how the install went within 30s: {exc}")
                self.assertEqual(now[0], 1030.0)  # waited the whole timeout, and never past it
                self.assertLessEqual(max(self.slept), services.UNKNOWN_BACKOFF[1])
                self.assertTrue(calls)

    def bounded_answers(self, now, deadline, *items):
        """Like :meth:`answers`, but checks as each GET starts that it starts before ``deadline`` and its
        timeout (read and connect) ends by it."""
        def check(item):
            def call():
                left = deadline - now[0]
                timeout = calls[-1][1]
                self.assertGreater(left, 0, "a GET started at or after the deadline")
                self.assertLessEqual(timeout.read, left + 1e-9)
                self.assertLessEqual(timeout.connect, left + 1e-9)
                return item() if callable(item) and not isinstance(item, Exception) else item
            return call
        calls = self.answers(*[check(i) for i in items])
        return calls

    def test_normal_polling_never_sleeps_or_asks_past_the_deadline(self):
        """Installing, installing...: the last sleep is cut to the time left and no GET follows it."""
        now = self.clock()
        timeout = 7.0  # not a multiple of POLL: the last sleep must be cut short
        calls = self.bounded_answers(now, 1000.0 + timeout, *[{"status": "installing"} for _ in range(50)])
        with self.assertRaisesMessage(services.ServiceError, "hello is still installing after 7s"):
            services.wait_installed("hello", timeout=timeout)
        self.assertEqual(now[0], 1000.0 + timeout)
        self.assertEqual(sum(self.slept), timeout)
        self.assertEqual(len(calls), len(self.slept))  # every sleep followed a GET; none came after the last

    def test_transient_polling_is_bounded_by_the_deadline_too(self):
        now = self.clock()
        timeout = 5.0
        calls = self.bounded_answers(now, 1000.0 + timeout, *[_unknown() for _ in range(50)])
        with self.assertRaises(services.ServiceError):
            services.wait_installed("hello", timeout=timeout)
        self.assertEqual(now[0], 1000.0 + timeout)
        self.assertTrue(all(t.read <= services.supervisor.TIMEOUT.read for _, t in calls))

    def test_each_get_timeout_shrinks_to_the_time_left(self):
        now = self.clock()

        def installing_slowly():
            now[0] += 1.5  # a GET that takes 1.5 s to answer
            return {"status": "installing"}

        calls = self.answers(*[installing_slowly for _ in range(50)])
        with self.assertRaisesMessage(services.ServiceError, "hello is still installing after 10s"):
            services.wait_installed("hello", timeout=10)
        # GETs at 0, 3.5 and 7 (each 1.5 s, then a 2 s poll): the third only had 3 s left.
        self.assertEqual([t.read for _, t in calls], [supervisor.TIMEOUT.read, supervisor.TIMEOUT.read, 3.0])
        self.assertEqual(now[0], 1010.0)

    def test_a_reply_after_the_deadline_is_not_taken_even_installed(self):
        """A slow final GET: started in time, answered after the deadline. Too late: not installed."""
        now = self.clock()

        def late_installed():
            now[0] += 3.0  # answered 1 s after the deadline
            return {"status": "installed", "image": "x"}

        self.answers({"status": "installing"}, late_installed)
        with self.assertRaisesMessage(services.ServiceError,
                                      "hello: the supervisor's answer (installed) came after the 4s deadline"):
            services.wait_installed("hello", timeout=4)
        self.assertEqual(self.slept, [services.POLL])

    def test_negative_control_an_answer_just_in_time_is_taken(self):
        now = self.clock()

        def just_in_time():
            now[0] += services.POLL  # still within the deadline
            return {"status": "installed", "image": "x"}

        self.answers({"status": "installing"}, just_in_time)
        self.assertEqual(services.wait_installed("hello", timeout=services.POLL * 3)["status"], "installed")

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
