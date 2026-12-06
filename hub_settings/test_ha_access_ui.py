"""The admin's Home Assistant screens (UX spec rev 2): the Manage card and its
Save, the Choose page, the install screen, the update review, the Apps list
sub-lines and Settings → Home Assistant's mode row. The words are the
spec's; every save goes through the services the broker enforces."""
import json
import re
from unittest import mock

from django.contrib.auth import get_user_model
from django.urls import reverse

from broker import ha_policy, services
from broker.models import AppInstall, HaDeclinedGrant, HaGateWaiver
from broker.tests.test_ha_access import KITCHEN, LEGACY, AccessBase, v

from . import ha_access
from .models import HAInstance

SWITCH_PICK = "ha.call:switch.turn_on@pick:switch.*"
SCENE = "ha.call:scene.turn_on@approve:scene"


def fake_names(rooms=12, per_room=30, no_room=60):
    """Names shaped like Sun Peaks (UX §0): hundreds of switches, many with no
    room, and the duplicate "Channel 1 Socket" names."""
    things = {}

    def add(eid, name, room="", device_class="", device_id=""):
        things[eid] = {"id": eid, "name": name, "room": room, "device_id": device_id,
                       "device_class": device_class, "domain": eid.split(".", 1)[0], "found": True}

    add("light.kitchen", "Kitchen", "Kitchen")
    add("light.hall", "Hall", "Hall")
    for r in range(rooms):
        room = f"Room {r + 1:02d}"
        for i in range(per_room):
            add(f"switch.room_{r + 1:02d}_socket_{i + 1}", f"{room} Socket {i + 1}", room)
    for i in range(no_room):
        add(f"switch.loose_{i + 1}", f"Loose Plug {i + 1}")
    add("switch.living_room_tv_socket_1", "Channel 1 Socket", "Living room")
    add("switch.office_tv_socket_1", "Channel 1 Socket", "Office")
    add("switch.patio_heater", "Patio Deck Heaters - Main Switch", "Deck")
    for s in ("movie", "dinner"):
        add(f"scene.{s}", s.title(), "Living room")
    return ha_access.Names(True, things, {"notify.mobile_app_stefan": "Stefan's iPhone"})


class HaScreens(AccessBase):
    def setUp(self):
        super().setUp()
        get_user_model().objects.create_user("stefan", password="pw", is_staff=True, is_superuser=True)
        self.client.login(username="stefan", password="pw")
        self.names = fake_names()
        ha_access.forget_names()
        for eid in self.names.things:
            if eid not in self.ha.states:
                self.ha.add(eid)
        p = mock.patch("hub_settings.ha_access._load_names", lambda inst: self.names)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(ha_access.forget_names)

    def manage(self):
        return self.client.get(reverse("hub_settings_app_manage", args=["hello"])).content.decode()

    def card(self):
        return ha_access.card(self.record())


class ManageCardTests(HaScreens):
    def test_an_unlimited_app_in_log_mode_says_it_can_control_anything(self):
        self.publish(v("1.0.0", LEGACY))
        services.install("hello")
        page = self.manage()
        self.assertIn("Can control anything in Home Assistant.", page)
        self.assertIn("A version that limits this isn't out yet.", page)

    def test_an_update_to_a_limited_version_waits_and_save_limits_it(self):
        self.publish(v("1.0.0", LEGACY))
        services.install("hello")
        self.publish(v("2.0.0", KITCHEN), v("1.0.0", LEGACY))
        services.update_to("hello")
        page = self.manage()
        self.assertIn("Waiting for you.", page)
        self.assertIn("Save and limit", page)
        self.assertIn("Kitchen", page)
        line = self.card()["desc"]["lines"][0]
        r = self.client.post(reverse("hub_settings_app_ha_access", args=["hello"]), {"line": [line["id"]]})
        self.assertEqual(r.status_code, 302)
        record = self.record()
        self.assertEqual((record.ha_held, self.access()), ([], [KITCHEN]))
        self.assertIn("can now control only what&#x27;s listed", self.manage())

    def test_unticking_a_fixed_line_records_a_decline(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        self.assertEqual(self.access(), [KITCHEN])
        self.client.post(reverse("hub_settings_app_ha_access", args=["hello"]), {})
        self.assertEqual(self.access(), [])
        self.assertTrue(HaDeclinedGrant.objects.filter(permission=KITCHEN).exists())
        # Shown off, not gone; ticking it again restores it.
        line = self.card()["desc"]["lines"][0]
        self.assertFalse(line["on"])
        self.client.post(reverse("hub_settings_app_ha_access", args=["hello"]), {"line": [line["id"]]})
        self.assertEqual(self.access(), [KITCHEN])

    def test_the_time_zone_note_shows_only_when_the_card_shows_a_time(self):
        from broker.models import HaTargetUse

        self.publish(v("1.0.0", LEGACY))
        services.install("hello")
        self.assertNotIn("Times are", self.manage())
        HaTargetUse.objects.create(app_id="hello", instance="ha", domain="switch", service="turn_on",
                                   target="switch.loose_1", policy_version=1, would_refuse=True,
                                   reason="legacy_grant")
        page = self.manage()
        self.assertIn("Last used", page)
        self.assertIn("Times are", page)

    def test_lines_use_home_assistant_names_not_ids(self):
        self.publish(v("1.0.0", "ha.call:switch.turn_on@switch.patio_heater"))
        services.install("hello")
        page = self.manage()
        self.assertIn("Patio Deck Heaters - Main Switch", page)
        self.assertNotIn("Patio heater<", page)

    def test_scoped_strings_never_show_as_raw_permissions(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        page = re.sub(r'<p class="ha-support">.*?</p>', "", self.manage(), flags=re.S)
        self.assertIn("Kitchen", page)
        self.assertNotIn("ha.call:", page)


class ChooseTests(HaScreens):
    def setUp(self):
        super().setUp()
        self.publish(v("1.0.0", SWITCH_PICK))
        services.install("hello")
        line = next(ln for ln in self.card()["desc"]["lines"] if ln["kind"] == "chosen")
        self.url = line["url"]

    def test_the_manage_line_offers_choose_when_nothing_is_chosen(self):
        page = self.manage()
        self.assertIn("Choose switches", page)
        self.assertIn(self.url, page)

    def get(self):
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200, (self.url, r.status_code, r.get("Location")))
        return r.content.decode()

    def test_the_page_groups_by_room_with_no_room_last(self):
        page = self.get()
        self.assertIn("Room 01", page, re.sub(r"<[^>]+>|\s+", " ", page)[-3000:])
        self.assertIn("Choose switches", page)
        self.assertLess(page.index("Room 01"), page.index("No room"))
        self.assertIn("Loose Plug 60", page)
        # Duplicate names get a second line that tells them apart.
        self.assertGreaterEqual(page.count("Channel 1 Socket"), 2)
        self.assertIn("Living room tv socket 1", page)

    def test_save_keeps_only_listed_things(self):
        r = self.client.post(self.url, {"pick": ["switch.patio_heater", "switch.loose_1", "switch.not_there",
                                                 "light.kitchen"]})
        self.assertEqual(r.status_code, 302)
        msgs = [str(m) for m in r.wsgi_request._messages]
        picks = ha_policy.picks(self.record())
        self.assertIn(("ha", "pick:switch.*"), picks, msgs)
        self.assertEqual(picks[("ha", "pick:switch.*")], {"switch.loose_1", "switch.patio_heater"})
        self.assertIn("can use 2 switches", self.get())

    def test_a_failed_save_says_what_it_still_has(self):
        with mock.patch("broker.services.save_ha_picks", side_effect=services.ServiceError("x")):
            self.client.post(self.url, {"pick": ["switch.loose_1"]})
        self.assertIn("Not saved. Hello still can&#x27;t use any switches.", self.get())
        self.client.post(self.url, {"pick": ["switch.loose_1", "switch.loose_2"]})
        with mock.patch("broker.services.save_ha_picks", side_effect=services.ServiceError("x")):
            self.client.post(self.url, {"pick": ["switch.loose_1"]})
        self.assertIn("Not saved. Hello still has the 2 switches it had.", self.get())

    def test_no_message_ever_counts_a_bare_number(self):
        # "still has the 0 it had": a count always comes with its noun.
        for exc in (services.ServiceError("x"), services.AccessChangePending("x")):
            with mock.patch("broker.services.save_ha_picks", side_effect=exc):
                self.client.post(self.url, {"pick": ["switch.loose_1"]})
            text = re.sub(r"<[^>]+>", " ", self.get())
            self.assertIsNone(re.search(r"\b(the|has|use) \d+ (it|it had)\b", text), exc)

    def test_the_time_zone_note_shows_only_when_a_time_does(self):
        self.assertNotIn("Times are", self.get())
        from broker.models import HaTargetUse
        HaTargetUse.objects.create(app_id="hello", instance="ha", domain="switch", service="turn_on",
                                   target="switch.loose_1", policy_version=1)
        ha_access.forget_names()
        page = self.get()
        self.assertIn("Last used", page)
        self.assertIn("Times are", page)

    def test_an_unknown_kind_is_404(self):
        r = self.client.get(reverse("hub_settings_app_choose", args=["hello", "nope"]))
        self.assertEqual(r.status_code, 404)


class InstallAndReviewTests(HaScreens):
    def store(self):
        return self.client.get(reverse("hub_settings_store_app", args=["hello"])).content.decode()

    def test_the_install_screen_lists_what_it_can_control(self):
        self.publish(v("1.0.0", KITCHEN, SWITCH_PICK))
        page = re.sub(r'value="[^"]*"', "", self.store())
        self.assertIn("What it can control in Home Assistant", page)
        self.assertIn("Kitchen", page)
        self.assertIn("You choose them after installing.", page)
        self.assertNotIn("ha.call:", page)

    def test_an_unticked_line_is_not_granted_at_install(self):
        self.publish(v("1.0.0", KITCHEN))
        perms = services.requested(self.served["apps"]["hello"]["versions"][0])["permissions"]
        self.client.post(reverse("hub_settings_store_app", args=["hello"]),
                         {"perm": [p for p in perms if not p.startswith("ha.call:")]})
        record = AppInstall.objects.filter(app_id="hello").first()
        if record is not None:  # installed without the line
            self.assertNotIn(KITCHEN, record.granted_permissions)

    def test_an_unlimited_version_is_refused_in_words_without_a_button(self):
        ha_policy.set_legacy_accept(False)
        self.publish(v("1.0.0", LEGACY))
        page = self.store()
        self.assertIn("can control anything in Home Assistant, which this hub no longer allows", page)
        self.assertNotIn("fa-download", page)

    def test_the_update_review_tags_new_things(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        self.publish(v("2.0.0", KITCHEN, "ha.call:light.turn_on@light.hall"), v("1.0.0", KITCHEN))
        page = self.manage()
        self.assertIn('id="review"', page)
        self.assertIn("Hall", page)
        self.assertIn("NEW", page)

    def test_a_scene_line_with_nothing_chosen_says_you_choose_them(self):
        # The review showed a bare "Can run the scene" with nothing under it.
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        self.publish(v("2.0.0", KITCHEN, SCENE), v("1.0.0", KITCHEN))
        page = self.manage()
        self.assertIn("Can run the scenes you choose", page)
        self.assertIn("You choose them after updating.", page)
        self.assertNotRegex(page, r"Can run the scene(\s*·[^<]*)?</b>")

    def test_the_scene_heading_agrees_with_the_number_of_scenes(self):
        one = "ha.call:scene.turn_on@scene.movie"
        self.publish(v("1.0.0", one))
        services.install("hello")
        page = self.manage()
        self.assertRegex(page, r"Can run the scene(\s*·[^<]*)?</b>")
        self.assertNotIn("Can run these scenes", page)

    def test_two_scenes_read_as_these_scenes(self):
        self.publish(v("1.0.0", "ha.call:scene.turn_on@scene.movie", "ha.call:scene.turn_on@scene.dinner"))
        services.install("hello")
        page = self.manage()
        self.assertIn("Can run these scenes", page)
        self.assertNotRegex(page, r"Can run the scene(\s*·[^<]*)?</b>")


class TemplateClassTests(HaScreens):
    def test_no_template_uses_a_bootstrap_utility_class_by_accident(self):
        # .mark is Bootstrap's yellow highlight; the mode row's "Not ready" and the
        # Choose deep-link row both picked it up. Any bare Bootstrap utility name
        # in these templates must be prefixed instead.
        import pathlib

        utility = {"mark", "small", "lead", "active", "show", "fade", "disabled", "badge", "alert",
                   "row", "col", "card", "table", "btn", "nav", "border", "shadow", "rounded"}
        root = pathlib.Path(__file__).parent / "templates" / "hub_settings"
        bad = []
        for f in sorted(root.glob("*ha*.html")):
            text = f.read_text(encoding="utf-8")
            for m in re.finditer(r'class="([^"]*)"', text):
                plain = re.sub(r"\{%.*?%\}|\{\{.*?\}\}", " ", m.group(1))
                bad += [f"{f.name}: {c}" for c in plain.split() if c in utility]
        self.assertEqual(bad, [])

    def test_a_padded_block_class_on_an_inline_tag_is_made_a_block(self):
        # The Apps page's "Limits ... are off" note is an <a class="hst-note">: inline,
        # so its padding overlapped the next card and its margin did nothing. Any
        # shared class with vertical padding and no display rule, used on <a> or
        # <span>, needs an "a.<class>"/"span.<class>" rule that sets display.
        import pathlib

        root = pathlib.Path(__file__).parent / "templates" / "hub_settings"
        css = "\n".join(f.read_text(encoding="utf-8") for f in root.glob("*.html"))
        padded = set()
        for m in re.finditer(r"(?m)^\s*\.([a-z][\w-]*)\s*\{([^}]*)\}", css):
            if "padding" in m.group(2) and "display" not in m.group(2):
                padded.add(m.group(1))
        self.assertIn("hst-note", padded)
        bad = []
        for f in sorted(root.glob("*.html")):
            for m in re.finditer(r'<(a|span)\b([^>]*)>', f.read_text(encoding="utf-8")):
                tag, attrs = m.group(1), m.group(2)
                cls = re.search(r'\bclass="([^"]*)"', attrs)
                if not cls or re.search(r'style="[^"]*display', attrs):
                    continue
                plain = re.sub(r"\{%.*?%\}|\{\{.*?\}\}", " ", cls.group(1)).split()
                for c in plain:
                    if c in padded and not re.search(rf"{tag}\.{re.escape(c)}(?![\w-])[^{{]*\{{[^}}]*display", css):
                        bad.append(f"{f.name}: <{tag} class={c}>")
        self.assertEqual(sorted(set(bad)), [])

class AppsListTests(HaScreens):
    def apps(self):
        return self.client.get(reverse("hub_settings_apps")).content.decode()

    def test_an_unlimited_app_says_so(self):
        self.publish(v("1.0.0", LEGACY))
        services.install("hello")
        self.assertIn("⚠ Asks for unlimited access", self.apps())

    def test_a_waiting_app_says_so(self):
        self.publish(v("1.0.0", LEGACY))
        services.install("hello")
        self.publish(v("2.0.0", KITCHEN), v("1.0.0", LEGACY))
        services.update_to("hello")
        self.assertIn("Waiting for you", self.apps())

    def test_limits_off_shows_on_the_apps_page(self):
        self.assertNotIn("are off.", self.apps())
        ha_policy._store_mode("off")
        self.assertIn("Limits on what apps control in Home Assistant are off.", self.apps())


class ModeTests(HaScreens):
    def setUp(self):
        super().setUp()
        HAInstance.objects.create(id="ha", name="Home", url="http://ha.test:8123")
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")

    def page(self):
        return self.client.get(reverse("hub_settings_ha")).content.decode()

    def post(self, **data):
        return self.client.post(reverse("hub_settings_ha_mode"), data)

    def test_the_row_and_its_evidence_show(self):
        page = self.page()
        self.assertIn("Apps that aren't limited yet", page)
        self.assertIn("Allow, and record what they do", page)
        self.assertIn("Ready to block?", page)
        self.assertIn("Not yet:", page)
        self.assertIn("Turn off all limits (only to undo a problem)", page)
        self.assertIn("Before rolling the hub back to an older version", page)

    def test_the_gate_answer_never_repeats_its_label(self):
        real = ha_policy.gate

        def ready(day=None):
            return {**real(day), "ok": True, "problems": []}
        with mock.patch("broker.ha_policy.gate", ready):
            page = self.page()
        self.assertEqual(page.count("Ready to block"), 1, re.findall(r"Ready to block[^<]*", page))
        self.assertIn("Yes: every app has been used", page)

    def test_block_is_refused_until_the_gate_opens(self):
        self.assertIn('value="enforce" disabled', self.page())
        self.post(action="mode", mode="enforce")
        self.assertEqual(ha_policy.mode(), "log")
        self.assertIn("isn&#x27;t ready to block yet. Nothing changed.", self.page())

    def test_block_anyway_and_undo(self):
        self.assertIn("Block anyway", self.page())
        self.post(action="waive", app="hello")
        self.assertTrue(HaGateWaiver.objects.filter(app_id="hello").exists())
        page = self.page()
        self.assertIn("Counted as ready by stefan", page)
        self.assertIn(">Undo<", page)
        self.post(action="unwaive", app="hello")
        self.assertFalse(HaGateWaiver.objects.filter(app_id="hello").exists())

    def test_off_and_back(self):
        r = self.client.post(reverse("hub_settings_ha_mode"), {"action": "mode", "mode": "off"},
                             HTTP_ACCEPT="application/json")
        self.assertEqual(json.loads(r.content), {"ok": True})
        self.assertEqual(ha_policy.mode(), "off")
        self.assertIn("Choose Allow or Block and save to turn them back on.", self.page())
        self.post(action="mode", mode="log")
        self.assertEqual(ha_policy.mode(), "log")

    def test_a_bad_mode_is_refused(self):
        self.post(action="mode", mode="everything")
        self.assertEqual(ha_policy.mode(), "log")

    def test_guests_cannot_post(self):
        self.client.logout()
        r = self.post(action="mode", mode="off")
        self.assertNotEqual(ha_policy.mode(), "off")
        self.assertIn(r.status_code, (302, 403))


class DescribeTests(HaScreens):
    def test_legacy_and_scoped_titles(self):
        from .apps_views import describe

        self.assertEqual(describe(LEGACY)["title"], "Control anything in Home Assistant")
        self.assertEqual(describe(KITCHEN)["title"], "Control Home Assistant")

    def test_phrase_and_nouns(self):
        self.assertEqual(ha_access.phrase("switch", {"turn_on", "turn_off"}), "Can turn on and off")
        self.assertEqual(ha_access.noun("switch"), "switches")

    def test_the_permissions_summary_never_says_zero_things(self):
        from .apps_views import _short

        self.assertEqual(_short([KITCHEN], ha_count=0), "Controls nothing in Home Assistant yet")
        self.assertEqual(_short([KITCHEN], ha_count=1), "Controls 1 thing in Home Assistant")
        self.assertEqual(_short([KITCHEN], ha_count=3), "Controls 3 things in Home Assistant")
        self.assertEqual(_short([KITCHEN]), "Controls things in Home Assistant")
