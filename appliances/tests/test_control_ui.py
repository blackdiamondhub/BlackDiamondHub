"""The Controls section, its views and the Changes list (plan §7, §8.1)."""
import json
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from appliances.control import policy, ui
from appliances.control.common import ACCEPTED, GUEST, HUB, OBSERVED, REFUSED
from appliances.models import Command, ControlApproval, ControlOverride, CurrentValue, Intent

from .test_control import CLIMATE, ControlBase, Info

LINK_OK = mock.patch.object(ui, "link", return_value=(ui.OK, CLIMATE))


class UIBase(ControlBase):
    databases = {"default", "history"}

    def setUp(self):
        super().setUp()
        now = timezone.now()
        for sensor, value in (("mode_setting", "eco"), ("setpoint", 50.0), ("vacation_on", False)):
            CurrentValue.objects.create(appliance=self.heater, sensor=sensor, value=value, observed_at=now,
                                        source="esphome")
        self.client.force_login(self.admin)
        p = mock.patch.object(ui, "stay_text", return_value="")
        p.start()
        self.addCleanup(p.stop)

    def section(self, **kw):
        return ui.section(self.heater, **kw)

    def ctl(self, sec, name):
        return next(c for c in sec["controls"] if c["name"] == name)

    def post(self, name, body, key="heater"):
        return self.client.post(reverse(name, args=[key]), data=json.dumps(body), content_type="application/json")


class SectionStateTests(UIBase):
    def test_ok_with_a_link_has_every_control_and_the_board_grid(self):
        with LINK_OK:
            sec = self.section()
        self.assertEqual((sec["state"], sec["enabled"], sec["note"], sec["clock"]), (ui.OK, True, None, False))
        self.assertEqual([c["name"] for c in sec["controls"]], ["mode", "setpoint", "vacation"])
        mode = self.ctl(sec, "mode")
        self.assertEqual([o["value"] for o in mode["options"]], ["eco", "heat_pump", "high_demand", "electric", "off"])
        self.assertEqual(mode["options"][0]["line"], "Heat pump first, elements when needed. The usual setting.")
        grid = self.ctl(sec, "setpoint")["grid"]
        self.assertAlmostEqual(grid["lo"], 43.33333, places=4)
        self.assertEqual((grid["hi"], grid["step"]), (60.0, 1.0))
        self.assertEqual(self.ctl(sec, "vacation")["reported_text"], "Off")
        self.assertEqual(sec["poll_ms"], ui.POLL_IDLE_MS)

    def test_each_state_wins_in_the_table_order(self):
        with override_settings(BDH_DEVICE_WRITE_HOSTS=""):
            sec = self.section()
        self.assertEqual((sec["state"], sec["note"]["text"]), (ui.GATE_CLOSED, "Control is off for this hub."))
        self.assertFalse(sec["enabled"])

        self.assertEqual(self.section(link_fn=lambda a, r: (ui.NO_LINK, None))["clock"], True)
        sec = self.section(link_fn=lambda a, r: (ui.NO_LINK, None))
        self.assertEqual(sec["note"]["text"],
                         "Can't change it right now: the hub has no direct link to the heater.")

        CurrentValue.objects.filter(appliance=self.heater).update(value=None)
        self.assertEqual(self.section()["state"], ui.NO_READING)

        type(self.install).objects.filter(pk=self.install.pk).update(enabled=False)
        self.assertEqual(self.section()["state"], ui.STOPPED)

        ControlApproval.objects.filter(pk=self.approval.pk).update(revoked_at=timezone.now())  # by nobody: renew
        sec = self.section()
        self.assertEqual(sec["state"], ui.RENEW)
        self.assertEqual(sec["note"]["link"], "allow it again in Settings → Connectors")

        ControlApproval.objects.filter(pk=self.approval.pk).update(revoked_by_id=self.admin.pk)
        sec = self.section()
        self.assertEqual(sec["state"], ui.NOT_ALLOWED)
        self.assertTrue(sec["note"]["url"].endswith("#appliance-heater"))

    def test_no_usable_grid_waits_for_the_board_settings(self):
        bad = Info(visual_min_temperature=float("nan"), visual_max_temperature=60.0,
                   visual_target_temperature_step=1.0)
        sec = self.section(link_fn=lambda a, r: (ui.OK, bad))
        self.assertEqual((sec["state"], sec["enabled"]), (ui.NOT_READY, False))
        self.assertEqual(sec["note"]["text"], "Waiting for the heater to report its settings.")

    def test_an_open_command_locks_its_control_and_polls_fast(self):
        cmd = self.submit("setpoint", 55.0)
        self.assertEqual(cmd.state, ACCEPTED)
        with LINK_OK:
            sec = self.section()
        sp = self.ctl(sec, "setpoint")
        self.assertTrue(sp["locked"])
        self.assertFalse(self.ctl(sec, "mode")["locked"])
        self.assertEqual(sp["command"]["words"], "Sending")
        self.assertEqual(sec["poll_ms"], ui.POLL_OPEN_MS)

    def test_a_result_settled_over_ten_minutes_ago_is_not_shown(self):
        cmd = self.submit("setpoint", 55.0)
        Command.objects.filter(pk=cmd.pk).update(state=OBSERVED, settled_at=timezone.now() - timedelta(minutes=11))
        with LINK_OK:
            self.assertIsNone(self.ctl(self.section(), "setpoint")["command"])
        Command.objects.filter(pk=cmd.pk).update(settled_at=timezone.now() - timedelta(minutes=9))
        with LINK_OK:
            self.assertEqual(self.ctl(self.section(), "setpoint")["command"]["state"], OBSERVED)

    def test_the_section_is_none_without_controls_or_while_removing(self):
        type(self.heater).objects.filter(pk=self.heater.pk).update(remove_requested_at=timezone.now())
        self.heater.refresh_from_db()
        self.assertIsNone(self.section())


class BudgetTests(UIBase):
    def test_the_admin_budget_shows_and_names_the_next_normal_change(self):
        for v in ("heat_pump", "high_demand", "electric", "eco", "heat_pump", "high_demand"):
            self.submit("mode", v)
        with LINK_OK:
            mode = self.ctl(self.section(), "mode")
        self.assertRegex(mode["budget"],
                         r"^You've changed the mode 6 times in the last hour\. The next normal change is at "
                         r"\d{1,2}:\d\d [AP]M\.$")
        self.assertEqual(mode["cap"], "")

    def test_vacation_says_on_or_off(self):
        for v in (True, False) * 3:
            self.submit("vacation", v)
        with LINK_OK:
            self.assertTrue(self.ctl(self.section(), "vacation")["budget"].startswith(
                "You've turned vacation on or off 6 times in the last hour."))

    def test_the_appliance_cap_disables_set(self):
        for i in range(20):
            self.send(self.submit("setpoint", 44.0 + (i % 10), force=True))
        with LINK_OK:
            sp = self.ctl(self.section(), "setpoint")
        self.assertRegex(sp["cap"], r"^Limit reached · try at \d{1,2}:\d\d [AP]M$")

    def test_the_force_text_names_the_cap(self):
        self.assertEqual(self.section()["force_text"],
                         "Frequent changes wear the heater's memory. The hub allows up to 20 an hour, even this way.")


class StayTextTests(SimpleTestCase):
    def test_until_today_tomorrow_weekday_or_date(self):
        from appliances.rules import _local_tz

        tz = _local_tz()
        now = timezone.localtime(timezone.now(), tz).replace(hour=12, minute=0, second=0, microsecond=0)
        cases = ((timedelta(hours=3), "today"), (timedelta(days=1), "tomorrow"),
                 (timedelta(days=3), f"{now + timedelta(days=3):%A}"),
                 (timedelta(days=10), f"{now + timedelta(days=10):%B} {(now + timedelta(days=10)).day}"))
        for delta, until in cases:
            with mock.patch("hub.status.current_stay", return_value={"checkout": now + delta}):
                self.assertEqual(ui.stay_text(now), f"Guests are staying until {until}. They'll have no hot water.")
        with mock.patch("hub.status.current_stay", return_value=None):
            self.assertEqual(ui.stay_text(now), "")
        with mock.patch("hub.status.current_stay", side_effect=RuntimeError("hook down")):
            self.assertEqual(ui.stay_text(now), "")


class GridTests(UIBase):
    def ctl_def(self):
        from appliances.control.common import contract_of

        return contract_of(self.heater).controls["setpoint"]

    def test_the_grid_clamps_to_the_contract_range(self):
        wide = Info(visual_min_temperature=30.0, visual_max_temperature=80.0, visual_target_temperature_step=0.5)
        self.assertEqual(ui.grid_for(self.ctl_def(), wide), {"lo": 40.0, "hi": 70.0, "step": 0.5})

    def test_invalid_metadata_gives_no_grid(self):
        for bad in (Info(visual_min_temperature=50.0, visual_max_temperature=45.0, visual_target_temperature_step=1.0),
                    Info(visual_min_temperature=43.0, visual_max_temperature=60.0, visual_target_temperature_step=0.0),
                    Info(visual_min_temperature=43.0, visual_max_temperature=float("inf"),
                         visual_target_temperature_step=1.0)):
            self.assertIsNone(ui.grid_for(self.ctl_def(), bad), vars(bad))
        self.assertIsNone(ui.grid_for(self.ctl_def(), None))


class SendViewTests(UIBase):
    def test_set_accepts_one_command_and_returns_the_section(self):
        with LINK_OK:
            r = self.post("appliances_controls_send", {"control": "setpoint", "value": 55.0, "request_id": "r-1"})
        self.assertEqual(r.status_code, 200)
        j = r.json()
        self.assertEqual((j["command"]["state"], j["command"]["words"]), (ACCEPTED, "Sending"))
        self.assertTrue(self.ctl(j["controls"], "setpoint")["locked"])
        cmd = Command.objects.get()
        self.assertEqual((cmd.via, cmd.label, cmd.forced), ("screen", "Stefan", False))

    def test_the_same_request_id_never_makes_a_second_command(self):
        for _ in range(2):
            self.assertEqual(self.post("appliances_controls_send",
                                       {"control": "mode", "value": "electric", "request_id": "same"}).status_code, 200)
        self.assertEqual(Command.objects.count(), 1)
        r = self.post("appliances_controls_send", {"control": "mode", "value": "off", "request_id": "same"})
        self.assertEqual(r.json()["command"]["reason"], "request_id_reused")
        self.assertEqual(Command.objects.filter(state=ACCEPTED).count(), 1)

    def test_a_replay_through_the_view_is_marked(self):
        body = {"control": "mode", "value": "electric", "request_id": "rv"}
        first, again = (self.post("appliances_controls_send", body).json()["command"] for _ in range(2))
        self.assertEqual((first["request_id"], first["replayed"]), ("rv", False))
        self.assertEqual((again["request_id"], again["replayed"], again["command_id"]),
                         ("rv", True, first["command_id"]))

    def test_bad_bodies_are_400_and_accept_nothing(self):
        url = reverse("appliances_controls_send", args=["heater"])
        for body in ("not json", json.dumps([1]), json.dumps({"value": 1}),
                     json.dumps({"control": "mode", "value": "eco", "request_id": "x" * 65}),
                     json.dumps({"control": "mode", "value": "eco", "request_id": "a\nb"}),
                     json.dumps({"control": "mode", "value": "eco", "request_id": 7})):
            self.assertEqual(self.client.post(url, data=body, content_type="application/json").status_code, 400, body)
        self.assertFalse(Command.objects.exists())

    def test_force_needs_true_not_truthy(self):
        self.post("appliances_controls_send", {"control": "mode", "value": "electric", "force": "yes"})
        self.assertFalse(Command.objects.get().forced)
        self.post("appliances_controls_send", {"control": "mode", "value": "eco", "force": True})
        self.assertTrue(Command.objects.order_by("-issued_at").first().forced)

    def test_a_value_off_the_contract_is_refused_not_sent(self):
        r = self.post("appliances_controls_send", {"control": "mode", "value": "turbo"})
        self.assertEqual(r.json()["command"]["state"], REFUSED)

    def test_non_staff_cannot_send_or_read(self):
        guest = get_user_model().objects.create_user("guest")
        self.client.force_login(guest)
        self.assertEqual(self.post("appliances_controls_send", {"control": "mode", "value": "off"}).status_code, 302)
        self.assertEqual(self.client.get(reverse("appliances_controls", args=["heater"])).status_code, 302)
        self.assertEqual(self.client.get(reverse("appliances_changes", args=["heater"])).status_code, 302)
        self.assertFalse(Command.objects.exists())

    def test_get_is_not_allowed_and_an_unknown_key_is_404(self):
        self.assertEqual(self.client.get(reverse("appliances_controls_send", args=["heater"])).status_code, 405)
        self.assertEqual(self.post("appliances_controls_send", {"control": "mode", "value": "off"}, key="nope")
                         .status_code, 404)

    def test_controls_json_is_the_section(self):
        with LINK_OK:
            j = self.client.get(reverse("appliances_controls", args=["heater"])).json()
        self.assertEqual(j["controls"]["state"], ui.OK)


class OverrideViewTests(UIBase):
    def override(self):
        cmd = self.submit("mode", "high_demand")
        Command.objects.filter(pk=cmd.pk).update(state=OBSERVED, settled_at=timezone.now())
        Intent.objects.filter(command=cmd).update(start=timezone.now() - timedelta(seconds=60))
        return ControlOverride.objects.create(appliance_id=self.heater.pk, control="mode", value_reported="eco",
                                              value_intended="high_demand",
                                              since=timezone.now() - timedelta(seconds=30))

    def keep(self, o, reported="eco"):
        return self.post("appliances_controls_keep", {"control": "mode", "override": o.pk, "reported": reported})

    def live_intents(self):
        return list(Intent.objects.filter(appliance_id=self.heater.pk, control="mode", ended_at__isnull=True)
                    .values_list("command_id", "value"))

    def test_the_banner_names_both_values(self):
        made = self.override()
        with LINK_OK:
            (o,) = self.section()["overrides"]
        self.assertRegex(o["text"], r"^Changed at the heater to Eco at \d{1,2}:\d\d [AP]M\. "
                                    r"It was set to High demand from the hub\.$")
        self.assertEqual((o["set_back"], o["keep"], o["value"]),
                         ("Set back to High demand", "Keep Eco", "high_demand"))
        self.assertEqual((o["id"], o["reported"]), (made.pk, "eco"))

    def test_set_back_clears_the_override_as_set_back(self):
        o = self.override()
        self.post("appliances_controls_send", {"control": "mode", "value": "high_demand", "set_back": True,
                                               "request_id": "sb"})
        o.refresh_from_db()
        self.assertEqual(o.cleared_how, ControlOverride.SET_BACK)

    def test_keep_clears_the_override_and_ends_the_intent(self):
        o = self.override()
        r = self.keep(o)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["kept"])
        o.refresh_from_db()
        self.assertEqual((o.cleared_how, o.cleared_by_id), (ControlOverride.KEEP, self.admin.pk))
        self.assertEqual(self.live_intents(), [])
        self.assertEqual(r.json()["controls"]["overrides"], [])

    def test_a_stale_keep_from_another_screen_leaves_the_newer_command_alone(self):
        """Screen A sends a new mode (that clears the override); screen B still shows the old banner and
        presses Keep. Nothing changes: the new command's intent stays live and the override stays as A
        left it. B's page refreshes to the current state."""
        o = self.override()
        a = self.post("appliances_controls_send", {"control": "mode", "value": "electric", "request_id": "a1"})
        newer = Command.objects.get(pk=a.json()["command"]["command_id"])
        self.assertEqual(self.live_intents(), [(newer.pk, "electric")])
        r = self.keep(o)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["kept"])
        self.assertEqual(r.json()["controls"]["overrides"], [])
        self.assertEqual(self.live_intents(), [(newer.pk, "electric")])
        o.refresh_from_db()
        self.assertEqual(o.cleared_how, ControlOverride.ADMIN_COMMAND)

    def test_keep_never_ends_an_intent_newer_than_the_override(self):
        """A guest's newer command replaces the intent but doesn't clear the override (only an admin's
        does). Keep on that banner clears the override and leaves the guest's intent."""
        o = self.override()
        now = timezone.now()
        Intent.objects.filter(appliance_id=self.heater.pk, ended_at__isnull=True).update(
            ended_at=now, ended_how="replaced")
        guest = Intent.objects.create(appliance_id=self.heater.pk, control="mode", value="electric", source=GUEST,
                                      start=now, until=now + timedelta(hours=24))
        self.assertTrue(self.keep(o).json()["kept"])
        self.assertEqual(self.live_intents(), [(None, "electric")])
        guest.refresh_from_db()
        self.assertIsNone(guest.ended_at)

    def test_keep_changes_nothing_when_the_reported_value_moved_on(self):
        o = self.override()
        ControlOverride.objects.filter(pk=o.pk).update(value_reported="electric")  # the panel changed again
        self.assertFalse(self.keep(o, reported="eco").json()["kept"])
        o.refresh_from_db()
        self.assertIsNone(o.cleared_at)
        self.assertEqual(len(self.live_intents()), 1)

    def test_keep_needs_the_override_it_showed(self):
        self.override()
        r = self.post("appliances_controls_keep", {"control": "mode"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(len(self.live_intents()), 1)

    def test_keep_is_harmless_without_an_override(self):
        self.assertFalse(policy.keep(self.heater.pk, "mode", 999_999, "eco", self.admin))


class ChangesTests(UIBase):
    def test_commands_and_device_changes_in_one_list_newest_first(self):
        old = self.submit("mode", "electric", label="Stefan")
        Command.objects.filter(pk=old.pk).update(issued_at=timezone.now() - timedelta(minutes=30))
        guest = self.submit("setpoint", 52.0)
        Command.objects.filter(pk=guest.pk).update(principal_class=GUEST, label="Alice Example",
                                                   issued_at=timezone.now() - timedelta(minutes=20))
        hub = self.submit("vacation", True)
        Command.objects.filter(pk=hub.pk).update(principal_class=HUB, issued_at=timezone.now() - timedelta(minutes=10))
        ext = (timezone.now() - timedelta(minutes=5),
               {"changes": [{"control": "mode", "from": "electric", "to": "eco"}]})
        with mock.patch.object(ui, "_external", return_value=[ext]):
            rows, more = ui.changes(self.heater)
        self.assertFalse(more)
        self.assertEqual([(r["what"], r["who"]) for r in rows], [
            ("Mode → Eco", "At the heater"), ("Vacation → On", "Schedule"),
            ("Temperature → 52°C", "Guest"), ("Mode → Electric", "Stefan")])
        self.assertNotIn("Alice", json.dumps(rows))
        self.assertEqual(rows[0]["words"], "Changed at the heater")

    def test_pages_of_twenty_with_more(self):
        for i in range(25):
            c = self.submit("setpoint", 44.0 + (i % 10), force=True)
            Command.objects.filter(pk=c.pk).update(issued_at=timezone.now() - timedelta(minutes=i))
        with mock.patch.object(ui, "_external", return_value=[]):
            rows, more = ui.changes(self.heater)
            self.assertEqual((len(rows), more), (20, True))
            j = self.client.get(reverse("appliances_changes", args=["heater"]) + "?offset=20").json()
        self.assertEqual((len(j["rows"]), j["more"]), (5, False))
        self.assertTrue(all(r["forced"] for r in j["rows"]))
        self.assertEqual(self.client.get(reverse("appliances_changes", args=["heater"]) + "?offset=x").status_code, 200)

    def test_history_down_falls_back_to_recent_events(self):
        at = timezone.now().timestamp()
        type(self.heater).objects.filter(pk=self.heater.pk).update(recent_events=[
            {"kind": "external_change", "at": at, "data": {"changes": [{"control": "vacation", "to": True}]}}])
        self.heater.refresh_from_db()
        with mock.patch("appliance_history.store.latest_events", side_effect=RuntimeError("down")):
            rows, _ = ui.changes(self.heater)
        self.assertEqual(rows[0]["what"], "Vacation → On")


class ConnectorsControlTests(UIBase):
    def page(self):
        return self.client.get(reverse("appliances_connectors")).content.decode()

    def test_on_shows_turn_off_and_off_revokes(self):
        html = self.page()
        self.assertIn("Control is on", html)
        self.assertIn("Turn off control", html)
        r = self.client.post(reverse("appliances_control_off", args=["heater"]), {"pk": self.heater.pk})
        self.assertEqual(r.status_code, 302)
        self.assertIsNone(policy.live_approval(self.heater.pk))
        self.assertIn("Allow control of Water heater", self.page())

    def test_allow_approves_and_a_stale_pk_does_nothing(self):
        policy.revoke(self.heater.pk, self.admin)
        self.client.post(reverse("appliances_control_allow", args=["heater"]), {"pk": self.heater.pk + 999})
        self.assertIsNone(policy.live_approval(self.heater.pk))
        self.client.post(reverse("appliances_control_allow", args=["heater"]), {"pk": self.heater.pk})
        self.assertIsNotNone(policy.live_approval(self.heater.pk))

    @override_settings(BDH_DEVICE_WRITE_HOSTS="")
    def test_the_gate_closed_row_offers_nothing_and_allow_refuses(self):
        policy.revoke(self.heater.pk, self.admin)
        html = self.page()
        self.assertNotIn("Allow control of", html)
        self.client.post(reverse("appliances_control_allow", args=["heater"]), {"pk": self.heater.pk})
        self.assertIsNone(policy.live_approval(self.heater.pk))
        self.assertIn("control is off for this hub", self.page())

    def test_the_hold_reads_json_and_a_form_post_is_redirected(self):
        # The hold posts by fetch (Accept: application/json) and reads {ok, next} with hubReply; a
        # plain form post still gets the redirect. Both leave the outcome for the page it names.
        url = reverse("appliances_control_allow", args=["heater"])
        back = reverse("appliances_connectors") + "#appliance-heater"
        as_hold = {"HTTP_ACCEPT": "application/json"}
        policy.revoke(self.heater.pk, self.admin)
        r = self.client.post(url, {"pk": self.heater.pk}, **as_hold)
        self.assertEqual(r.json(), {"ok": True, "next": back})
        self.assertIsNotNone(policy.live_approval(self.heater.pk))
        self.assertIn("Control of Water heater is on.", self.page())
        policy.revoke(self.heater.pk, self.admin)
        with mock.patch("appliances.control.policy.approve", side_effect=policy.NotApprovable("the mapping changed")):
            r = self.client.post(url, {"pk": self.heater.pk}, **as_hold)
        self.assertEqual(r.json(), {"ok": False, "next": back})
        self.assertIn("the mapping changed", self.page())
        r = self.client.post(url, {"pk": self.heater.pk + 999}, **as_hold)  # a stale row: nothing to allow
        self.assertEqual(r.json(), {"ok": False, "next": reverse("appliances_connectors")})
        r = self.client.post(url, {"pk": self.heater.pk})
        self.assertRedirects(r, back, fetch_redirect_response=False)

    def test_a_changed_mapping_asks_to_allow_again(self):
        ControlApproval.objects.filter(pk=self.approval.pk).update(mapping_version=0)
        self.assertIn("Allow control of Water heater", self.page())


class CardTests(UIBase):
    def test_the_card_embeds_the_section_and_the_page_loads_its_assets(self):
        with LINK_OK:
            html = self.client.get(reverse("appliances")).content.decode()
        self.assertIn("data-apc", html)
        self.assertIn("appliances/controls.js", html)
        self.assertIn("appliances/controls.css", html)
        self.assertIn('id="apc-csrf"', html)


class ResultWordsTests(UIBase):
    """The UX review's result words: every line names the device, a "Not changed" result says what the
    control is at now, and the limit, approval and lost-link lines read as UX set them."""

    def cmd(self, state, reason=None, control="mode", observed=None, principal_class="admin"):
        from types import SimpleNamespace

        return SimpleNamespace(state=state, reason=reason, control=control, value="high_demand",
                               value_observed=observed,
                               observed_at=timezone.now(), send_by=timezone.now() + timedelta(seconds=9), pk=None,
                               command_id=None, principal_class=principal_class, label="Stefan", via="screen",
                               issued_at=timezone.now(), settled_at=None)

    def words(self, *a, **kw):
        from appliances.control import results

        with mock.patch("bdh_sdk.units.system", return_value="metric"):
            got = results.to_dict(self.cmd(*a, **kw), self.heater, device=ui.device(self.heater))
        return got["words"], got["detail"]

    def test_no_result_line_says_the_device(self):
        from bdh_sdk import appliances as ap

        from appliances.control import results

        shown = 0
        for appliance in (self.heater, None):
            for control in ("mode", "setpoint", "vacation"):
                for state in sorted(ap.STATES):
                    for reason in [None] + sorted(ap.REASONS):
                        try:
                            got = results.to_dict(self.cmd(state, reason, control), appliance, device="water heater")
                        except ValueError:  # not a pair any command can hold
                            continue
                        shown += 1
                        text = f"{got['words']} / {got['detail']}"
                        with self.subTest(state=state, reason=reason, control=control, appliance=bool(appliance)):
                            self.assertNotIn("the device", text.lower())
        self.assertGreater(shown, 150, "every refusal reason was rendered")

    def test_every_sdk_reason_has_hub_words(self):
        """The SDK's reason words are generic; a reason the hub hasn't worded must not reach a screen."""
        from bdh_sdk import appliances as ap

        from appliances.control import results

        self.assertEqual(sorted(set(ap.REASONS) - set(results.REASON_WORDS)), [],
                         "SDK reasons with no hub words: add them to results.REASON_WORDS")
        self.assertEqual(sorted(set(results.REASON_WORDS) - set(ap.REASONS)), [],
                         "hub words for reasons the SDK no longer has")

    def test_a_paused_refusal_is_not_sent_with_the_guest_line(self):
        """P1 / §11 UX: the wire reason ``paused`` (reason set 2) renders red "Not sent" + the guest-safe line,
        with or without the appliance, for an admin as for a guest; never the hub, maintenance or rollback."""
        from appliances.control import results

        self.assertEqual(results.REASON_WORDS["paused"], results.PAUSED_GUEST)
        self.assertEqual(results.reason_line("paused", "water heater"), results.PAUSED_GUEST)
        for appliance in (self.heater, None):
            for guest in (False, True):
                with self.subTest(appliance=bool(appliance), guest=guest):
                    got = results.to_dict(self.cmd("refused", "paused"), appliance, device="water heater",
                                          guest=guest)
                    self.assertEqual((got["icon"], got["words"], got["tone"], got["detail"]),
                                     ("x", "Not sent", "bad", results.PAUSED_GUEST))

    def test_every_reason_line_shown_is_the_hubs(self):
        """No rendered detail is the SDK's generic line for its reason (where the hub's differs)."""
        from bdh_sdk import appliances as ap

        from appliances.control import results

        shown = 0
        for appliance in (self.heater, None):
            for state in sorted(ap.STATES):
                for reason in sorted(ap.REASONS):
                    try:
                        got = results.to_dict(self.cmd(state, reason), appliance, device="water heater")
                    except ValueError:
                        continue
                    hub = results.reason_line(reason, "water heater")
                    if got["detail"] != ap.REASON_WORDS[reason] or hub == ap.REASON_WORDS[reason]:
                        continue
                    shown += 1
                    with self.subTest(state=state, reason=reason, appliance=bool(appliance)):
                        self.fail(f"generic SDK words shown: {got['detail']!r}")
        self.assertEqual(shown, 0)

    def test_offline_names_the_water_heater(self):
        self.assertEqual(self.words(REFUSED, "offline")[1], "The water heater is offline.")

    def test_a_limit_says_which_limit_and_what_it_is_now(self):
        self.assertEqual(self.words(REFUSED, "rate_limited"),
                         ("Not changed: the hourly limit was reached", "The water heater is on Eco"))
        self.assertEqual(self.words(REFUSED, "cap_reached", control="setpoint"),
                         ("Not changed: the hourly limit was reached", "The water heater is set to 50°C"))

    def test_not_approved_and_every_not_changed_says_the_current_state(self):
        self.assertEqual(self.words(REFUSED, "control_not_approved", control="vacation"),
                         ("Not changed: an admin hasn't allowed this control yet", "Vacation is Off"))
        for reason in ("local_override", "connector_changed", "authority_changed"):
            words, detail = self.words(REFUSED, reason)
            if words.startswith("Not changed"):
                self.assertEqual(detail, "The water heater is on Eco", reason)

    def test_a_lost_link_names_the_water_heater(self):
        self.assertEqual(self.words(REFUSED, "source_unavailable"),
                         ("Not sent", "The hub lost its link to the water heater. Try again in a minute."))

    def test_not_set_says_what_it_still_is(self):
        self.assertEqual(self.words("failed", "not_applied", control="vacation"), ("Not set", "Vacation is still Off"))
        self.assertEqual(self.words("failed", "not_applied", observed="eco"),
                         ("Not set", "The water heater is on Eco"))
        CurrentValue.objects.filter(appliance=self.heater).update(value=None)  # nothing to say: the generic line
        self.assertEqual(self.words("failed", "not_applied", control="vacation"),
                         ("Not set", "The water heater shows another value."))


class BudgetNoteTests(UIBase):
    def test_only_the_control_that_used_its_budget_carries_the_note(self):
        for v in ("heat_pump", "high_demand", "electric", "eco", "heat_pump", "high_demand"):
            self.submit("mode", v)
        with LINK_OK:
            sec = self.section()
        self.assertTrue(self.ctl(sec, "mode")["budget"])
        self.assertEqual([self.ctl(sec, n)["budget"] for n in ("setpoint", "vacation")], ["", ""])


class CardClockTests(UIBase):
    def test_the_card_shows_no_24_hour_time(self):
        import re

        from appliances.models import Appliance, Incident
        from appliances.rules import _local_tz

        at = timezone.localtime(timezone.now(), _local_tz()).replace(hour=13, minute=42, second=0, microsecond=0)
        Appliance.objects.filter(pk=self.heater.pk).update(
            verdict="good", headline="Hot water ready", verdict_at=at,
            recent_events=[{"kind": "external_change", "at": at.timestamp(), "data": {"mode": "eco"}}])
        Incident.objects.create(appliance=self.heater, family="offline", severity="warning", headline="Offline",
                                opened_at=at)
        with LINK_OK, mock.patch("appliances.outbox.site_tz", return_value=_local_tz()):
            html = self.client.get(reverse("appliances")).content.decode()
        card = html[html.index('id="appliance-heater"'):]
        card = card[:card.index("</section>")]
        self.assertIn("checked 1:42 PM", card)
        self.assertEqual(re.findall(r"\b(?:1[3-9]|2[0-3]|0\d):\d\d\b", card), [], "a 24-hour time on the card")
        self.assertIn("<summary>Changes and readings</summary>", card)
