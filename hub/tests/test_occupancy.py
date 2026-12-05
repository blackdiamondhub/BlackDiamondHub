"""Occupancy participants: the remote spec, hub.occupancy and the MCP tools."""
import json
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings

from broker import remote
from broker.models import AuditEntry
from broker.tests.base import make_install, manifest, reset_broker, save_all
from broker.tests.test_remote import FakeApp
from hub import occupancy
from hub_mcp import tokens
from hub_mcp.tests.base import McpTestCase

STATUS = {"state": "away", "phase": "working", "request_id": "r1", "detail": "clearing 2 TVs",
          "updated": "2026-11-24T01:00:00Z"}


def occupancy_manifest(app_id="frame", label="TV photos", hooks=("occupancy", "occupancy_status")):
    return manifest(id=app_id, hooks=list(hooks), occupancy_label=label)


class OccupancyApp(FakeApp):
    """FakeApp that can refuse an occupancy request (HTTP 422, like the SDK runtime)."""

    def __init__(self, install, replies=None, refuse=None):
        super().__init__(install, replies)
        self.refuse = refuse

    def __call__(self, method, url, data=None, headers=None, timeout=None):
        resp = super().__call__(method, url, data=data, headers=headers, timeout=timeout)
        body = json.loads(data) if data else {}
        if self.refuse and body.get("hook") == "occupancy":
            resp.status_code = 422
            resp.json.return_value = {"error": "refused", "message": self.refuse}
        return resp


@override_settings(HUB_PLUGINS=())
class OccupancyHubTests(TestCase):
    def setUp(self):
        reset_broker()
        cache.clear()
        self.addCleanup(reset_broker)
        self.frame = make_install("frame", manifest=occupancy_manifest())
        make_install("cams")
        remote.installs_changed()

    def test_spec_needs_both_hooks(self):
        spec = remote.spec_for("frame")
        self.assertEqual((spec.occupancy, spec.occupancy_status), ("remote:frame:occupancy",
                                                                    "remote:frame:occupancy_status"))
        self.assertEqual(spec.occupancy_label, "TV photos")
        half = occupancy_manifest("half", hooks=("occupancy",))
        spec = remote.spec_from_manifest(make_install("half", manifest=half), half)
        self.assertIsNone(spec.occupancy)
        self.assertEqual(spec.occupancy_label, "")
        unnamed = occupancy_manifest("tub", label="")  # the fixture's tile is titled "Cameras"
        self.assertEqual(remote.spec_from_manifest(make_install("tub", manifest=unnamed), unnamed).occupancy_label,
                         "Cameras")  # the app's name (#483), never its id
        unnamed = dict(occupancy_manifest("spa", label=""), tiles=[], name="")
        self.assertEqual(remote.spec_from_manifest(make_install("spa", manifest=unnamed), unnamed).occupancy_label,
                         "Spa")  # no name anywhere: a readable id, never the raw one

    def test_participants_are_only_occupancy_apps(self):
        self.assertEqual([s.id for s in occupancy.participants()], ["frame"])
        self.frame.enabled = False
        save_all(self.frame)
        self.assertEqual(occupancy.participants(), [])

    def test_request_sends_state_and_audits(self):
        app = OccupancyApp(self.frame)
        with mock.patch("broker.remote.requests.request", side_effect=app):
            out = occupancy.request("preparing", "r1", arrival="2026-11-25T16:00:00-07:00",
                                    apps=["frame", "cams"], source="mcp")
        self.assertEqual(out, [{"app": "frame", "label": "TV photos", "accepted": True, "error": ""},
                               {"app": "cams", "label": "", "accepted": False, "error": "not an occupancy app"}])
        body = next(b for _m, _p, b in app.calls if b and b.get("hook") == "occupancy")
        self.assertEqual(body, {"hook": "occupancy", "state": "preparing", "request_id": "r1",
                                "arrival": "2026-11-25T16:00:00-07:00"})
        entry = AuditEntry.objects.get(app_id="frame", op="occupancy.request")
        self.assertTrue(entry.allowed)
        self.assertIn("preparing r1 by mcp", entry.detail)

    def test_refused_and_unreachable_are_not_accepted(self):
        with mock.patch("broker.remote.requests.request", side_effect=OccupancyApp(self.frame, refuse="busy")):
            out = occupancy.request("away", "r2")
        self.assertEqual(out[0]["error"], "refused: busy")
        self.assertFalse(out[0]["accepted"])
        with mock.patch("broker.remote.requests.request", side_effect=remote.requests.ConnectionError):
            out = occupancy.request("away", "r3")
        self.assertEqual(out[0], {"app": "frame", "label": "TV photos", "accepted": False,
                                  "error": "app not responding"})
        self.assertFalse(AuditEntry.objects.filter(op="occupancy.request", detail__contains="r3").get().allowed)

    def test_bad_requests_never_reach_apps(self):
        app = OccupancyApp(self.frame)
        with mock.patch("broker.remote.requests.request", side_effect=app):
            for kwargs in ({"state": "gone", "request_id": "r"}, {"state": "away", "request_id": ""},
                           {"state": "away", "request_id": "x" * 65},
                           {"state": "preparing", "request_id": "r", "arrival": "2026-11-25T16:00:00"},
                           {"state": "preparing", "request_id": "r", "arrival": "tomorrow"}):
                with self.assertRaises(occupancy.BadRequest, msg=kwargs):
                    occupancy.request(**kwargs)
        self.assertFalse([b for _m, _p, b in app.calls if b and b.get("hook") == "occupancy"])

    def test_status_reports_unreachable_as_failed(self):
        with mock.patch("broker.remote.requests.request",
                        side_effect=OccupancyApp(self.frame, {"occupancy_status": STATUS})):
            self.assertEqual(occupancy.status(), [dict(STATUS, app="frame", label="TV photos", reachable=True)])
        with mock.patch("broker.remote.requests.request", return_value=mock.Mock(status_code=500)):
            row = occupancy.status()[0]
        self.assertEqual((row["phase"], row["reachable"], row["detail"]), ("failed", False, "app not responding"))

    def test_settings_page_is_staff_only(self):
        from django.contrib.auth.models import User
        from django.urls import reverse

        url = reverse("hub_settings_occupancy")
        guest = User.objects.create_user("guest", password="x")
        self.client.force_login(guest)
        self.assertNotEqual(self.client.get(url).status_code, 200)
        self.client.force_login(User.objects.create_user("admin", password="x", is_staff=True))
        app = OccupancyApp(self.frame, {"occupancy_status": STATUS})
        with mock.patch("broker.remote.requests.request", side_effect=app):
            occupancy.request("away", "r9")
            page = self.client.get(url)
            live = self.client.get(url + "?live=1").json()
        self.assertContains(page, "TV photos")
        self.assertContains(page, "away r9")
        self.assertEqual(live["participants"][0]["detail"], "clearing 2 TVs")


@override_settings(HUB_PLUGINS=())
class OccupancyToolTests(McpTestCase):
    def setUp(self):
        super().setUp()
        reset_broker()
        cache.clear()
        self.addCleanup(reset_broker)
        self.frame = make_install("frame", manifest=occupancy_manifest())
        remote.installs_changed()
        _client, self.token = tokens.mint("modes", tokens.PRESETS["occupancy"][1])

    def test_set_and_status(self):
        app = OccupancyApp(self.frame, {"occupancy_status": STATUS})
        with mock.patch("broker.remote.requests.request", side_effect=app):
            out, err = self.tool("occupancy_set", {"state": "away", "request_id": "r1"}, token=self.token)
            self.assertFalse(err, out)
            self.assertEqual(out["results"], [{"app": "frame", "label": "TV photos", "accepted": True,
                                               "error": ""}])
            out, err = self.tool("occupancy_status", {}, token=self.token)
        self.assertFalse(err, out)
        self.assertEqual(out["participants"][0]["phase"], "working")

    def test_bad_request_is_a_tool_error(self):
        with mock.patch("broker.remote.requests.request", side_effect=OccupancyApp(self.frame)):
            out, err = self.tool("occupancy_set", {"state": "preparing", "request_id": "r1",
                                                   "arrival": "tomorrow"}, token=self.token)
        self.assertTrue(err)

    def test_other_tokens_cannot_set(self):
        for token in (self.read_token, self.admin_token):
            body = self.call({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": "occupancy_set",
                                         "arguments": {"state": "away", "request_id": "r1"}}}, token=token).json()
            self.assertIn("error", body)
