"""MCP's lifecycle word for an app matches Settings -> Apps, and a sleeping on-demand app is never reported
unhealthy (its container may be gone: the supervisor removes a stopped app's containers of an old build)."""
import httpx

from broker.tests.test_supervisor import FakeSupervisor
from hub_settings.apps_views import _STATE_DOTS, _status, app_state

from .test_tools import ToolCase


class LiveSupervisor(FakeSupervisor):
    """Answers the app view and ``/health`` like bdh-supervisor's ``Manager.view``/``Manager.health``."""

    live = {}  # app id -> {"running", "container_status", "lifecycle", "failures", "healthy"}

    def view(self, app_id):
        out = super().view(app_id)
        live = self.live.get(app_id)
        if live:
            out.update(running=live["running"], container_status=live["container_status"],
                       lifecycle=live["lifecycle"], failures=live["failures"])
        return out

    def __call__(self, request):
        parts = request.url.path.strip("/").split("/")
        live = self.live.get(parts[1]) if len(parts) == 3 and parts[0] == "apps" else None
        if live and parts[2] == "health" and request.headers.get("authorization") == "Bearer " + "t" * 64:
            self.requests.append(request)
            return httpx.Response(200, json={
                "app_id": parts[1], "running": live["running"], "healthy": live["healthy"],
                "status": live["container_status"], "exit_code": None if live["running"] else 0,
                "oom_killed": False, "failures": live["failures"]})
        return super().__call__(request)


def live(running=False, container_status="missing", lifecycle="on_demand", failures=0, healthy=False):
    return {"running": running, "container_status": container_status, "lifecycle": lifecycle,
            "failures": failures, "healthy": healthy}


# case -> (supervisor's answer, state, healthy as MCP reports it)
CASES = {
    "asleep, container removed": (live(), "sleeping", None),
    "asleep, container exited": (live(container_status="exited"), "sleeping", None),
    "running and healthy": (live(running=True, container_status="running", healthy=True), "running", True),
    "running but failing its check": (live(running=True, container_status="running"), "running", False),
    "on-demand, crashed": (live(container_status="exited", failures=2), "crashed", False),
    "always-on, not running": (live(lifecycle="always"), "stopped", False),
}


class AppStateTests(ToolCase):
    supervisor_class = LiveSupervisor

    def setUp(self):
        super().setUp()
        LiveSupervisor.live = {}
        self.addCleanup(setattr, LiveSupervisor, "live", {})

    def test_every_case(self):
        for case, (answer, state, healthy) in CASES.items():
            with self.subTest(case):
                LiveSupervisor.live["sentinel"] = answer
                got, is_error = self.tool("app_get", {"app": "sentinel"})
                self.assertFalse(is_error, got)
                self.assertEqual(got["state"], state)
                self.assertIs(got["health"]["healthy"], healthy)
                # The top-level verdict is the same one: a running app isn't left at null.
                self.assertIs(got["healthy"], healthy)
                # The raw facts are kept: a support reader still sees the container is gone.
                self.assertEqual(got["supervisor"]["container_status"], answer["container_status"])
                self.assertEqual(got["health"]["running"], answer["running"])
                self.assertEqual(got["health"]["status"], answer["container_status"])
                self.assertEqual(got["health"].get("expected"), "sleeping" if state == "sleeping" else None)
                row = {r["id"]: r for r in self.tool("apps_list")[0]["apps"]}["sentinel"]
                # The list inspects no container (like the real supervisor's GET /apps): never a guess.
                self.assertIsNone(row["state"])

    def test_mcp_and_settings_say_the_same_thing(self):
        """Settings -> Apps renders the same word MCP reports, for every case (one helper, no drift)."""
        self.sentinel.refresh_from_db()
        for case, (answer, state, _healthy) in CASES.items():
            with self.subTest(case):
                view = {**self.sup.view("sentinel"), **answer}
                self.assertEqual(app_state(self.sentinel, view), state)
                self.assertEqual(_status(self.sentinel, view, None), _STATE_DOTS[state])
        self.assertEqual(_status(self.sentinel, {"unreachable": "x"}, None), ("", "Unknown"))
        self.assertEqual(_status(self.sentinel, {"status": "upgrading"}, None), ("y", "Upgrading"))

    def test_no_answer_is_unknown_not_sleeping(self):
        LiveSupervisor.live["sentinel"] = live()
        self.sup.apps.pop("sentinel")  # the supervisor answers 404 for it
        got, is_error = self.tool("app_get", {"app": "sentinel"})
        self.assertFalse(is_error, got)
        self.assertEqual(got["state"], "unknown")
        self.assertIsNone(got["healthy"])  # no answer is no verdict
