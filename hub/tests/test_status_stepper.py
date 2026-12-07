"""Row steppers ([- 35% +]) and tile button revisions on the hub (#542, speakers #22)."""
import json
import threading
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings

from hub import status
from hub.plugins import ADMIN, GUEST, ON, Action, PluginSpec, Status, StatusRow, Tile
from hub.status import clean_action, clean_remote_status, clean_stepper, _status_value

VECTORS = json.loads((Path(__file__).parent / "status_vectors.json").read_text())

STATE = {}


# The hub pins an SDK that may predate Action.disabled and StatusRow.stepper,
# so these stand in for the newer SDK's classes (the hub reads them duck-typed).
@dataclass(frozen=True)
class NewAction(Action):
    disabled: bool = False


@dataclass(frozen=True)
class NewRow(StatusRow):
    stepper: object = None


def step(text="35%", up_off=False, down_id="vol_down", up_id="vol_up"):
    return SimpleNamespace(down=NewAction(down_id, "fa-solid fa-minus", "Volume down"),
                           up=NewAction(up_id, "fa-solid fa-plus", "Volume up", disabled=up_off),
                           text=text, icon="fa-solid fa-volume-low")


PAUSE = Action("pause", "fa-solid fa-pause", "Pause", primary=True)
NEXT = Action("next", "fa-solid fa-forward-step", "Next")


def music_status(mode):
    STATE["status_calls"] = STATE.get("status_calls", 0) + 1
    if "remote" in STATE:  # a container app's already-converted payload, via the broker's fix-up
        from broker.remote import Converted, _fix_status
        return Converted(_fix_status("music", json.loads(json.dumps(STATE["remote"]))))
    if "during_status" in STATE:
        STATE["during_status"]()
    nxt = NewAction("next", "fa-solid fa-forward-step", "Next", disabled=True) if STATE.get("next_off") else NEXT
    rows = [NewRow(id="rincon_1_g2", title="Kitchen", detail="Song", actions=(PAUSE, nxt),
                   stepper=step(up_off=STATE.get("up_off", False)))]
    return Status("1 playing", ON, rows=rows, refresh=3)


def music_run(row_id, action_id, mode):
    STATE.setdefault("acted", []).append((row_id, action_id))
    if STATE.get("act_fails"):
        raise RuntimeError("speaker gone")
    return STATE.get("message", "Volume 40%")


def _tile():
    return Tile(title="Music", url_name="hub_settings_location", icon="wifi/hub/icon.svg", section="more")


PLUGINS = (PluginSpec(id="music", app="music", tiles=(_tile(),),
                      status="hub.tests.test_status_stepper.music_status",
                      run_action="hub.tests.test_status_stepper.music_run"),)


class VectorTests(SimpleTestCase):
    """The SDK's table of wire-rule vectors, against the hub's copy of the rules."""

    def test_actions(self):
        for v in VECTORS["action"]:
            with self.subTest(v["name"]):
                self.assertEqual(clean_action(v["in"]), v["out"])

    def test_steppers(self):
        for v in VECTORS["stepper"]:
            with self.subTest(v["name"]):
                self.assertEqual(clean_stepper(v["in"], v.get("row_actions", [])), v["out"])


class StepperValueTests(SimpleTestCase):
    def test_row_carries_its_stepper(self):
        value = _status_value(Status("x", rows=[NewRow(id="g1", title="Kitchen", actions=(PAUSE, NEXT),
                                                       stepper=step(up_off=True))]))
        row = value["rows"][0]
        self.assertEqual([a["id"] for a in row["actions"]], ["pause", "next"])
        self.assertEqual(row["stepper"], {
            "down": {"id": "vol_down", "icon": "fa-solid fa-minus", "label": "Volume down", "primary": False},
            "up": {"id": "vol_up", "icon": "fa-solid fa-plus", "label": "Volume up", "primary": False,
                   "disabled": True},
            "text": "35%", "icon": "fa-solid fa-volume-low"})

    def test_invalid_stepper_drops_only_itself(self):
        for bad in (step(text="far too long"), step(down_id="next"), step(down_id="same", up_id="same"),
                    step(up_id="bad id"), SimpleNamespace(down=None, up=None, text="1%")):
            with self.subTest(bad=bad), self.assertLogs("hub.status", "WARNING"):
                value = _status_value(Status("x", rows=[NewRow(id="g1", title="K", actions=(PAUSE, NEXT),
                                                               stepper=bad)]))
            self.assertEqual(len(value["rows"]), 1)
            self.assertNotIn("stepper", value["rows"][0])
            self.assertEqual([a["id"] for a in value["rows"][0]["actions"]], ["pause", "next"])

    def test_fresh_false_is_carried_and_true_is_not(self):
        @dataclass(frozen=True)
        class NewStatus(Status):
            fresh: bool = True

        self.assertIs(_status_value(NewStatus("x", fresh=False))["fresh"], False)
        self.assertNotIn("fresh", _status_value(NewStatus("x")))

    def test_old_sdk_rows_still_serialize(self):
        value = _status_value(Status("x", rows=[StatusRow(id="g1", title="K", actions=(PAUSE, NEXT))]))
        self.assertNotIn("stepper", value["rows"][0])


class RemoteStatusTests(SimpleTestCase):
    def row(self, **kw):
        return {"id": "rincon_1_g2", "title": "Kitchen", "actions": [
            {"id": "pause", "icon": "fa-solid fa-pause", "label": "Pause", "primary": True},
            {"id": "next", "icon": "fa-solid fa-forward-step", "label": "Next", "primary": False}], **kw}

    def test_good_stepper_kept(self):
        st = VECTORS["stepper"][0]["in"]
        value = clean_remote_status({"text": "x", "rows": [self.row(stepper=st)]})
        self.assertEqual(value["rows"][0]["stepper"], VECTORS["stepper"][0]["out"])

    def test_malformed_stepper_drops_only_itself(self):
        for bad in ("35%", None, {"down": {"id": "pause", "icon": ""}, "up": {"id": "vol_up", "icon": ""},
                                  "text": "35%"},
                    {"down": {"id": "vol_down", "icon": ""}, "up": {"id": "vol_up", "icon": ""}, "text": 35}):
            with self.subTest(bad=bad):
                value = clean_remote_status({"text": "x", "rows": [self.row(stepper=bad)]})
                self.assertEqual(len(value["rows"]), 1)
                self.assertNotIn("stepper", value["rows"][0])
                self.assertEqual(len(value["rows"][0]["actions"]), 2)

    def test_bad_rows_and_actions_are_left_out(self):
        value = clean_remote_status({"text": "x", "rows": [
            self.row(), {"id": "bad id", "title": "B"}, "junk",
            self.row(id="g3", actions=[{"id": "ok", "icon": ""}, {"id": "no good", "icon": ""}])],
            "actions": [{"id": "pause_all", "icon": ""}, {"id": 3}], "fresh": True})
        self.assertEqual([r["id"] for r in value["rows"]], ["rincon_1_g2", "g3"])
        self.assertEqual([a["id"] for a in value["rows"][1]["actions"]], ["ok"])
        self.assertEqual([a["id"] for a in value["actions"]], ["pause_all"])
        self.assertNotIn("fresh", value)

    def test_malformed_shapes_never_raise(self):
        """Any JSON an app sends: the hub keeps what it can draw, never raises."""
        cases = [{"rows": "junk"}, {"rows": 5}, {"rows": {"a": 1}}, {"actions": "pause"}, {"actions": 7},
                 {"rows": [self.row(actions="pause")]}, {"rows": [self.row(actions={"id": "x"})]},
                 {"rows": [self.row(actions=None)]}, {"rows": [self.row(title=7, detail=["x"], art=3)]},
                 {"rows": [{"id": "g1"}]}, {"rows": [self.row(actions=[{"id": "p", "icon": "", "primary": "yes"},
                                                                         {"id": "q", "icon": "", "disabled": 1}])]}]
        for case in cases:
            with self.subTest(case=case):
                value = clean_remote_status({"text": "x", **json.loads(json.dumps(case))})
                self.assertIsInstance(value.get("rows", []), list)
                self.assertIsInstance(value.get("actions", []), list)
                for row in value.get("rows", []):
                    self.assertIsInstance(row["title"], str)
                    self.assertIsInstance(row["actions"], list)
                    for key in ("detail", "art", "icon"):
                        self.assertIsInstance(row.get(key, ""), (str, type(None)))
                    self.assertEqual([a for a in row["actions"] if a["id"] in ("p", "q")], [])

    def test_in_process_actions_are_not_coerced(self):
        odd = Action("odd", "fa-solid fa-x", "Odd", primary="yes")
        self.assertEqual(status._actions_value([odd, NEXT])[0]["id"], "next")
    def test_through_the_broker(self):
        from broker import remote

        value = remote._fix_status("music", {"text": "x", "rows": [self.row(stepper="nope")]})
        self.assertEqual(len(value["rows"]), 1)
        self.assertNotIn("stepper", value["rows"][0])


@override_settings(HUB_PLUGINS=PLUGINS)
class TileActionTests(TestCase):
    def setUp(self):
        cache.clear()
        STATE.clear()

    def post(self, action, row="rincon_1_g2"):
        return self.client.post("/hub/api/action/music/", {"row": row, "action": action})

    def test_stepper_buttons_run_from_the_tile(self):
        response = self.post("vol_up")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["message"], "Volume 40%")
        self.assertEqual(STATE["acted"], [("rincon_1_g2", "vol_up")])

    def test_partial_success_message_reaches_the_page(self):
        STATE["message"] = "Volume changed on 2 of 3 speakers"
        self.assertEqual(self.post("vol_down").json()["message"], "Volume changed on 2 of 3 speakers")

    def test_disabled_button_is_refused(self):
        STATE["up_off"] = True
        response = self.post("vol_up")
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("acted", STATE)

    def test_stepper_buttons_are_tile_only(self):
        """The assistant and MCP run buttons through run_action without
        homepage: steppers are never theirs to press."""
        for action in ("vol_up", "vol_down"):
            with self.assertRaises(status.ActionNotFound):
                status.run_action("music", "rincon_1_g2", action, GUEST)
        self.assertEqual(status.run_action("music", "rincon_1_g2", "next", GUEST), "Volume 40%")
        self.assertEqual(STATE["acted"], [("rincon_1_g2", "next")])

    def test_every_outcome_carries_a_later_revision(self):
        before = status.current_rev("music")
        ok = self.post("next")
        STATE["act_fails"] = True
        failed = self.post("next")
        missing = self.post("nope")
        self.assertEqual([r.status_code for r in (ok, failed, missing)], [200, 502, 404])
        revs = [r.json()["rev"] for r in (ok, failed, missing)]
        self.assertEqual({r["epoch"] for r in revs}, {status.EPOCH})
        self.assertEqual([r["n"] for r in revs], [before[1] + 2, before[1] + 4, before[1] + 6])
        self.assertEqual(failed.json()["error"], "That didn't work, please try again")

    def test_the_returned_revision_is_after_the_handler(self):
        seen = {}

        def run(row_id, action_id, mode):
            seen["during"] = status.current_rev("music")[1]
            return "ok"

        with patch("hub.tests.test_status_stepper.music_run", run):
            rev = self.post("next").json()["rev"]
        self.assertGreater(rev["n"], seen["during"])

    def test_malformed_remote_status_on_the_homepage(self):
        """A non-object status never breaks the homepage merge; a bad countdown
        is dropped without losing the row's controls."""
        good = {"text": "1 playing", "text_tpl": 5, "ends_at": "soon",
                "rows": [{"id": "rincon_1_g2", "title": "Kitchen", "detail": "1:00", "detail_tpl": 7,
                          "ends_at": 99.0, "actions": [{"id": "pause", "icon": "fa-solid fa-pause",
                                                        "label": "Pause", "primary": True}]}]}
        STATE["remote"] = good
        data = self.client.get("/hub/api/status/").json()["status"]["music"]
        self.assertNotIn("text_tpl", data)
        self.assertNotIn("ends_at", data)
        row = data["rows"][0]
        self.assertNotIn("detail_tpl", row)
        self.assertEqual(row["detail"], "1:00")
        self.assertEqual([a["id"] for a in row["actions"]], ["pause"])
        # An int too big for a float: the countdown goes, Pause stays.
        cache.clear()
        STATE["remote"] = {**good, "rows": [{**good["rows"][0], "detail_tpl": "{left}", "ends_at": 10 ** 309}]}
        row = self.client.get("/hub/api/status/").json()["status"]["music"]["rows"][0]
        self.assertNotIn("detail_tpl", row)
        self.assertNotIn("ends_at", row)
        self.assertEqual([a["id"] for a in row["actions"]], ["pause"])
        for bad in (["not", "an", "object"], "text", 7):
            with self.subTest(bad=bad):
                cache.clear()
                STATE["remote"] = bad
                with self.assertLogs("hub", level="WARNING"):
                    response = self.client.get("/hub/api/status/")
                self.assertEqual(response.status_code, 200)
                self.assertIsInstance(response.json()["status"].get("music", {}), dict)

    def test_status_carries_the_revision_it_was_read_under(self):
        data = self.client.get("/hub/api/status/").json()["status"]["music"]
        self.assertEqual(data["rev"], {"epoch": status.EPOCH, "n": status.current_rev("music")[1]})
        rev = self.post("next").json()["rev"]
        data = self.client.get("/hub/api/status/").json()["status"]["music"]
        self.assertEqual(data["rev"], rev)
        self.assertFalse(data["stale"])

    def test_a_status_read_across_a_press_is_stale_and_not_cached(self):
        """A status whose read overlapped a press may predate its effect."""
        STATE["during_status"] = lambda: status.bump("music")
        entry = status._run_hook("status", "music", PLUGINS[0].status, status._status_value,
                                 status.STATUS_TTL, mode=GUEST)
        self.assertTrue(entry["stale"])
        del STATE["during_status"]
        calls = STATE["status_calls"]
        data = self.client.get("/hub/api/status/").json()["status"]["music"]
        # Not served from cache as fresh: the hook ran again.
        self.assertGreater(STATE["status_calls"], calls)
        self.assertFalse(data["stale"])

    def test_concurrent_presses_get_distinct_revisions(self):
        revs, lock = [], threading.Lock()

        def press():
            r = status.run_tile_action("music", "rincon_1_g2", "next", GUEST)
            with lock:
                revs.append(r.rev)

        threads = [threading.Thread(target=press) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(set(revs)), 5)


class ToolsExclusionTests(TestCase):
    """The assistant's button tools list a row's actions only, never its stepper."""

    @override_settings(HUB_PLUGINS=PLUGINS)
    def test_disabled_actions_are_not_tools(self):
        from hub import tools
        from hub_settings import store as hub_store
        from hub_settings.models import AppSetting

        cache.clear()
        STATE.clear()
        STATE["next_off"] = True
        AppSetting.objects.update_or_create(app_id="hub", key="assistant_apps", defaults={"value": ["music"]})
        hub_store.clear()
        tools.forget()
        self.addCleanup(tools.forget)
        self.addCleanup(hub_store.clear)
        acts = {n.rsplit("__", 1)[-1] for n in tools.catalog(ADMIN) if n.startswith("music__action__")}
        self.assertEqual(acts, {"pause"})
    @override_settings(HUB_PLUGINS=PLUGINS)
    def test_tools_never_list_stepper_buttons(self):
        from hub import tools
        from hub_settings import store as hub_store
        from hub_settings.models import AppSetting

        cache.clear()
        STATE.clear()
        AppSetting.objects.update_or_create(app_id="hub", key="assistant_apps", defaults={"value": ["music"]})
        hub_store.clear()
        tools.forget()
        self.addCleanup(tools.forget)
        self.addCleanup(hub_store.clear)
        names = set(tools.catalog(ADMIN))
        acts = {n for n in names if n.startswith("music__action__")}
        self.assertEqual({n.rsplit("__", 1)[-1] for n in acts}, {"pause", "next"})
        self.assertFalse([n for n in names if "vol_" in n])
