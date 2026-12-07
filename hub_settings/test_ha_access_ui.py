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
        # The Choose page's uncached "does it answer now?" check.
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

    def test_no_template_has_a_comment_django_would_print(self):
        # {# ... #} is single-line only: a wrapped one renders as text (it showed on
        # the install screen, the update review and a refused install). Use
        # {% comment %} for anything longer than a line, in every template.
        import pathlib

        repo = pathlib.Path(__file__).resolve().parent.parent
        bad = []
        for f in sorted(repo.rglob("templates/**/*.html")):
            if any(p in f.parts for p in ("node_modules", ".venv", "site-packages")):
                continue
            for i, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if "{#" in line and "#}" not in line.split("{#", 1)[1]:
                    bad.append(f"{f.relative_to(repo)}:{i}")
        self.assertEqual(bad, [])

    def test_no_ha_screen_prints_template_comment_text(self):
        # A refused install, the install screen, and the update review on Manage.
        def store():
            r = self.client.get(reverse("hub_settings_store_app", args=["hello"]))
            self.assertEqual(r.status_code, 200)
            return r.content.decode()

        ha_policy.set_legacy_accept(False)
        self.publish(v("1.0.0", LEGACY))
        pages = [store()]
        self.assertIn('id="ap-refusal"', pages[-1])
        ha_policy.set_legacy_accept(True)
        self.publish(v("1.0.0", KITCHEN, SCENE))
        pages.append(store())
        services.install("hello")
        self.publish(v("2.0.0", KITCHEN, SCENE, SWITCH_PICK), v("1.0.0", KITCHEN, SCENE))
        pages.append(self.manage())
        self.assertIn('id="review"', pages[-1])
        for page in pages:
            self.assertNotIn("{#", page)
            self.assertNotIn("#}", page)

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
        self.assertIn("Asks for unlimited access", self.apps())

    def test_a_waiting_app_says_so(self):
        self.publish(v("1.0.0", LEGACY))
        services.install("hello")
        self.publish(v("2.0.0", KITCHEN), v("1.0.0", LEGACY))
        services.update_to("hello")
        self.assertIn("Waiting for you", self.apps())

    def test_flags_have_their_own_lines(self):
        """The whole class (UX): on every Apps list row, flags never share the
        details line, the most serious comes first, every warning flag has the
        one icon and no text sign, and no part of a row's text leaves a dot to
        end a line (each dot is glued to the part after it)."""
        import html
        import itertools

        from . import apps_views

        self.publish(v("1.0.0", LEGACY))
        services.install("hello")
        flags = [None, ("Asks for unlimited access", True), ("Can't control Home Assistant", True),
                 ("A scene needs a check", True), ("Waiting for you", False)]
        real = apps_views._row
        seen = 0
        for beta, lan, failed, flag, check in itertools.product((0, 1), (0, 1), (0, 1), flags, (0, 1)):
            def row(*a, **kw):
                r = real(*a, **kw)
                r.update(beta=bool(beta), lan=bool(lan), update_failed=bool(failed), update="", approval=False,
                         lifecycle="starts when opened", ha_flag=flag)
                return r

            marks = ({"hello"} if check else set(), False)
            with mock.patch.object(apps_views, "_row", row), \
                    mock.patch.object(apps_views, "_connection_marks", lambda: marks):
                page = self.apps()
            items = re.findall(r'<div class="hst-row hst-link ap-item">(.*?)<span class="ap-st"', page, re.S)
            self.assertTrue(items)
            for item in items:
                seen += 1
                case = (beta, lan, failed, flag, check)
                self.assertNotIn("\u26a0", html.unescape(item), case)
                lines = re.findall(r"<small( class=\"[^\"]*\")?>(.*?)</small>", item, re.S)
                details = lines[0][1]
                for marker in ("ap-check", "ap-haflag", "fa-triangle-exclamation"):
                    self.assertNotIn(marker, details, case)
                text = html.unescape(re.sub(r"<[^>]+>", "", item))
                for m in re.finditer("\u00b7", text):
                    self.assertEqual(text[m.end():m.end() + 1], "\u00a0", (case, text))
                # Severity order (UX): amber warnings first (Home Assistant's, then the check), muted notes last.
                shown = [f for f in ((flag if flag and flag[1] else None), ("Check what it talks to", True) if check else None,
                                     (flag if flag and not flag[1] else None)) if f]
                if not shown:
                    self.assertEqual(len(lines), 1, case)
                    continue
                self.assertEqual(lines[1][0], ' class="ap-flags"', case)
                # Each flag: <span class="..."> [icon] <span class="ap-ft">text</span></span>
                spans = re.findall(r'<span class="(ap-haflag(?: warn)?|ap-check)">(.*?)</span></span>', lines[1][1], re.S)
                self.assertEqual(len(spans), len(re.findall(r'<span class="ap-ft">', lines[1][1])), case)
                self.assertEqual([html.unescape(re.sub(r"<[^>]+>", "", s)).strip() for _, s in spans],
                                 [t for t, _ in shown], case)
                warns = [cls == "ap-check" or cls.endswith(" warn") for cls, _ in spans]
                self.assertEqual(warns, sorted(warns, reverse=True), ("a note before a warning", case))
                for (cls, body), (_, warn) in zip(spans, shown):
                    icons = re.findall(r"<i\b[^>]*>", body)
                    # The icon sits outside the text block, so a wrapped line starts under the text.
                    self.assertRegex(body, r'^(<i\b[^>]*></i>)?<span class="ap-ft">[^<]*$', case)
                    if warn:
                        self.assertIn("warn" if "ap-haflag" in cls else "ap-check", cls, case)
                        self.assertEqual(icons, ['<i class="fa-solid fa-triangle-exclamation" aria-hidden="true">'], case)
                    else:
                        self.assertNotIn("warn", cls, case)
                        self.assertEqual(icons, [], case)
        self.assertEqual(seen, 80)
        # The approval row's "Asks for:" line joins its parts the same way.
        asks = apps_views._asks({"companions": ["go2rtc", "aec"]})
        self.assertEqual(asks, "Helper service: go2rtc \u00b7\u00a0Helper service: aec")

    def test_flag_styles_line_up(self):
        """Flags are lines in a column, each a row of icon and text block (a hanging indent); both
        warnings share one colour and weight; a muted note keeps the details line's grey and weight."""
        page = self.apps()
        self.assertIn(".ap-item .ap-go small.ap-flags { display: flex; flex-direction: column; align-items: flex-start; gap: 3px; }", page)
        self.assertIn(".ap-item .ap-flags > span { display: flex; align-items: baseline; gap: 4px; color: var(--mut); }", page)
        self.assertIn(".ap-item .ap-flags > .ap-check, .ap-item .ap-flags > .ap-haflag.warn { color: #ffc94d; font-weight: 600; }", page)
        self.assertIn(".ap-item .ap-flags .fa-triangle-exclamation { flex: 0 0 auto;", page)
        self.assertIn(".ap-item .ap-flags .ap-ft { display: block; min-width: 0; }", page)
        marker = ".ap-item .ap-flags > .ap-check .ap-ft { white-space: nowrap; }"
        self.assertIn(marker, page)
        # Only the short fixed marker stays on one line; Home Assistant flags (data, any length) wrap.
        self.assertNotRegex(page.replace(marker, ""), r"\.ap-(check|haflag|ft)[^{]*\{[^}]*white-space: nowrap")
        self.assertNotRegex(page, r"\.ap-haflag(?!\.warn)[^{]*\{[^}]*(font-weight|color)")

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
        self.post(op="mode", mode="enforce")
        self.assertEqual(ha_policy.mode(), "log")
        self.assertIn("isn&#x27;t ready to block yet. Nothing changed.", self.page())

    def test_block_anyway_and_undo(self):
        self.assertIn("Block anyway", self.page())
        self.post(op="waive", app="hello")
        self.assertTrue(HaGateWaiver.objects.filter(app_id="hello").exists())
        page = self.page()
        self.assertIn("Counted as ready by stefan", page)
        self.assertIn(">Undo<", page)
        self.post(op="unwaive", app="hello")
        self.assertFalse(HaGateWaiver.objects.filter(app_id="hello").exists())

    def test_off_and_back(self):
        r = self.client.post(reverse("hub_settings_ha_mode"), {"op": "mode", "mode": "off"},
                             HTTP_ACCEPT="application/json")
        self.assertEqual(json.loads(r.content), {"ok": True})
        self.assertEqual(ha_policy.mode(), "off")
        self.assertIn("Choose Allow or Block and save to turn them back on.", self.page())
        self.post(op="mode", mode="log")
        self.assertEqual(ha_policy.mode(), "log")

    def test_a_bad_mode_is_refused(self):
        self.post(op="mode", mode="everything")
        self.assertEqual(ha_policy.mode(), "log")

    def test_off_leaves_the_banner_as_the_only_note(self):
        page = self.client.post(reverse("hub_settings_ha_mode"), {"op": "mode", "mode": "off"}, follow=True)
        page = page.content.decode()
        self.assertEqual(ha_policy.mode(), "off")
        self.assertIn("Limits on what apps control in Home Assistant are off.", page)
        self.assertNotIn("Saved.", page)
        self.assertNotIn('hst-note ok', page.split('id="ha-mode"')[1].split("</section>")[0])
        # Allow and Block saves still say so.
        page = self.client.post(reverse("hub_settings_ha_mode"), {"op": "mode", "mode": "log"}, follow=True)
        self.assertIn("Saved.", page.content.decode())

    def assert_block_says_why(self, page, why):
        block = re.search(r'<input type="radio" name="mode" value="enforce"[^>]*>', page).group(0)
        self.assertIn(" disabled", block)
        ids = re.search(r'aria-describedby="([^"]+)"', block).group(1).split()
        self.assertEqual(ids[0], "hm-block-why")
        for i in ids:  # each line it points at is on the page, and not hidden
            self.assertRegex(page, rf'<[^>]+ id="{i}"(?![^>]*\bhidden\b)[^>]*>')
        self.assertRegex(page, rf'<p class="hm-sub" id="hm-block-why">{re.escape(why)}</p>')

    def test_a_greyed_out_block_always_says_why(self):
        self.assert_block_says_why(self.page(), "Block can be chosen once the hub is ready (below).")
        ha_policy._store_mode("off")
        page = self.page()
        self.assert_block_says_why(page, "Block can be chosen after Allow has recorded what apps do.")
        self.assertNotIn('id="hm-gate"', page)  # Off has no gate panel: the reason line alone
        self.assertIn('aria-describedby="hm-block-why"', page)

    def test_a_block_that_can_be_chosen_has_no_reason_line(self):
        real = ha_policy.gate

        def ready(day=None):
            return {**real(day), "ok": True, "problems": []}
        for mode in ("log", "off"):
            with self.subTest(mode=mode), mock.patch("broker.ha_policy.gate", ready):
                ha_policy._store_mode(mode)
                page = self.page()
                block = re.search(r'<input type="radio" name="mode" value="enforce"[^>]*>', page).group(0)
                self.assertNotIn("disabled", block)
                self.assertNotIn("hm-block-why", page)

    def test_json_says_ok_only_when_something_was_saved(self):
        def js(**data):
            r = self.client.post(reverse("hub_settings_ha_mode"), data, HTTP_ACCEPT="application/json")
            return r.status_code, json.loads(r.content)
        self.assertEqual(js(op="mode", mode="enforce"), (409, {"ok": False}))  # the gate is closed
        self.assertEqual(js(op="mode", mode="everything"), (400, {"ok": False, "error": "mode"}))
        self.assertEqual(js(op="waive", app="nope"), (409, {"ok": False}))
        self.assertEqual(js(op="nope"), (409, {"ok": False}))
        # The old field name is not read any more: nothing is saved.
        self.assertEqual(js(action="mode", mode="off"), (409, {"ok": False}))
        self.assertEqual(ha_policy.mode(), "log")

    def test_a_signed_out_hold_gets_no_json(self):
        # What the Off hold's fetch sees once the session has expired: the sign-in page.
        self.client.logout()
        r = self.client.post(reverse("hub_settings_ha_mode"), {"op": "mode", "mode": "off"},
                             HTTP_ACCEPT="application/json", follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("application/json", r.get("Content-Type", ""))
        self.assertEqual(ha_policy.mode(), "log")

    def test_guests_cannot_post(self):
        self.client.logout()
        r = self.post(op="mode", mode="off")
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


class UxReturnTests(HaScreens):
    """Class rules from UX's review of the screenshots: nothing asks for a save
    the admin didn't start, refusals offer nothing to tick, warnings are amber,
    and every time says which zone it is in."""

    def save_bar_markers(self, page):
        forms = re.findall(r"<form\b[^>]*>", page)
        return ([f for f in forms if re.search(r"\sdata-dirty\b", f)],
                [f for f in forms if re.search(r"\sdata-save-ready\b", f)])

    def assert_ready_not_dirty(self, page, what):
        dirty, ready = self.save_bar_markers(page)
        self.assertEqual(dirty, [], f"{what}: a form is dirty on load, so the save bar shows")
        self.assertEqual(len(ready), 1, f"{what}: the card's Save must be enabled without the bar")

    def seed(self, ids):
        from broker.models import HaPickState

        HaPickState.objects.update_or_create(install=self.record(), instance=ha_policy.default_instance(),
                                             cap="pick:switch.*", defaults={"proposed": ids})

    # Item 1: no save bar on load, in every state that needs a Save.
    def test_waiting_seeded_and_changed_states_never_load_dirty(self):
        self.publish(v("1.0.0", LEGACY))
        services.install("hello")
        self.publish(v("2.0.0", KITCHEN), v("1.0.0", LEGACY))
        services.update_to("hello")
        self.assert_ready_not_dirty(self.manage(), "waiting")

    def test_a_seeded_list_never_loads_dirty_on_the_card_or_choose(self):
        self.publish(v("1.0.0", SWITCH_PICK))
        services.install("hello")
        self.seed(["switch.loose_1"])
        self.assertTrue(self.card()["needs_save"])
        self.assert_ready_not_dirty(self.manage(), "seeded card")
        line = next(ln for ln in self.card()["desc"]["lines"] if ln["kind"] == "chosen")
        self.assert_ready_not_dirty(self.client.get(line["url"]).content.decode(), "seeded Choose")

    def test_no_template_marks_a_form_dirty_in_markup(self):
        # Only the page script may add data-dirty, after a real change; markup
        # may add it only for a failed save ({% if has_errors %} / {% if error %}).
        import pathlib

        root = pathlib.Path(__file__).parent / "templates" / "hub_settings"
        bad = []
        for f in root.glob("*.html"):
            for form in re.findall(r"<form\b[^>]*>", f.read_text(encoding="utf-8")):
                plain = re.sub(r"\{%\s*if\s+(has_errors|form\.errors|errors?)\b.*?%\}.*?\{%\s*endif\s*%\}", "", form)
                if re.search(r"\sdata-dirty\b", plain):
                    bad.append(f"{f.name}: {form[:90]}")
        self.assertEqual(bad, [])

    # Item 5: after Save, the status replaces the waiting note and the bar.
    def test_after_save_only_the_status_shows(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        self.publish(v("2.0.0", "ha.call:light.turn_on@light.hall"), v("1.0.0", KITCHEN))
        services.update_to("hello", approve=True)
        page = self.manage()
        self.assertIn("Saved. Hello starts using this list when it restarts, usually within a few seconds.", page)
        self.assertNotIn("Waiting for you", page)
        self.assertEqual(self.save_bar_markers(page), ([], []))

    # Item 3: no "Choose which ..." note.
    def test_nothing_chosen_has_no_extra_note(self):
        self.publish(v("1.0.0", SWITCH_PICK))
        services.install("hello")
        page = self.manage()
        self.assertIn("Choose switches", page)
        self.assertNotIn("Choose which", page)

    # Items 4 and 9: refusals and unknown scenes offer nothing to tick.
    def store(self):
        return self.client.get(reverse("hub_settings_store_app", args=["hello"])).content.decode()

    def assert_refused_at_the_top(self, page, warn):
        self.assertNotIn('type="checkbox"', page)
        self.assertNotIn("fa-download", page)
        note = re.search(r'<div class="hst-note (warn|info)"[^>]*id="ap-refusal"', page)
        self.assertIsNotNone(note)
        # Amber for "can't, ever"; the neutral slate note (UX) for "not yet".
        self.assertEqual(note.group(1), "warn" if warn else "info")
        self.assertLess(page.index('id="ap-refusal"'), page.index("<h3>Permissions</h3>"))

    def test_an_unlimited_refusal_is_a_warning_at_the_top_with_no_toggles(self):
        ha_policy.set_legacy_accept(False)
        self.publish(v("1.0.0", LEGACY))
        page = self.store()
        self.assert_refused_at_the_top(page, warn=True)
        self.assertIn("This version of Hello can control anything in Home Assistant, which this hub no "
                      "longer allows, so it can&#x27;t be installed.", page)
        self.assertNotIn("Not installed:", page)

    def test_a_newer_hub_refusal_is_neutral_at_the_top_with_no_toggles(self):
        from broker.tests.test_supervisor import version

        self.publish(version("1.0.0", min_hub=99, permissions=["alerts", KITCHEN]))
        page = self.store()
        self.assert_refused_at_the_top(page, warn=False)
        self.assertIn("needs a newer hub", page)

    def test_a_scene_that_cant_be_allowed_has_no_toggle(self):
        self.publish(v("1.0.0", SCENE))
        services.install("hello")
        line_rows = []
        for block in self.card()["desc"]["scenes"]:
            line_rows += [r for r in block["rows"] if r["unknown"]]
        page = self.manage()
        for r in line_rows:
            self.assertNotRegex(page, rf'name="scene" value="{re.escape(r["key"])}"')

    # Item 6: an empty scene list is words, not an empty box.
    def test_an_empty_scene_list_has_no_box(self):
        self.names = ha_access.Names(True, {k: t for k, t in self.names.things.items()
                                            if not k.startswith("scene.")}, self.names.phones)
        self.publish(v("1.0.0", SCENE))
        services.install("hello")
        page = self.manage()
        self.assertIn("No scenes in Home Assistant yet.", page)

    def test_scenes_in_home_assistant_but_none_allowed_say_so(self):
        self.publish(v("1.0.0", SCENE))
        services.install("hello")
        page = self.manage()
        self.assertNotIn("No scenes in Home Assistant yet.", page)

    # Item 13, S1 and #14: the words.
    def test_words(self):
        from django.utils import timezone

        now = timezone.now()
        self.assertEqual(ha_access.last_used(now, now), "just now")
        self.assertRegex(ha_access.stamp(now, now), r"^Today, \d{1,2}:\d\d [AP]M$")
        self.assertEqual(ha_access.heading("Can set the temperature of"), "Can set the temperature:")
        self.assertEqual(ha_access.heading("Can turn on and off"), "Can turn on and off")

    def test_an_outdoor_heater_is_named_outdoor_heating_not_heating(self):
        self.publish(v("1.0.0", SWITCH_PICK))
        services.install("hello")
        line = next(ln for ln in self.card()["desc"]["lines"] if ln["kind"] == "chosen")
        page = self.client.get(line["url"]).content.decode()
        row = re.search(r'<label class="hc-row[^"]*"[^>]*data-name="Patio Deck Heaters - Main Switch"[^>]*>', page)
        self.assertIsNotNone(row)
        self.assertIn('data-outheat="1"', row.group(0))
        loose = re.search(r'<label class="hc-row[^"]*"[^>]*data-name="Loose Plug 1"[^>]*>', page)
        self.assertIn('data-outheat=""', loose.group(0))
        # The script checks outdoor heating before plain heating.
        self.assertLess(page.index("(outdoor heating)"), page.index("' (heating)'"))

    # #12: the time-zone note follows the hub's configured zone.
    def test_the_time_zone_note_follows_the_configured_zone(self):
        from broker.models import HaTargetUse
        from .models import AppSetting

        self.publish(v("1.0.0", SWITCH_PICK))
        services.install("hello")
        HaTargetUse.objects.create(app_id="hello", instance="ha", domain="switch", service="turn_on",
                                   target="switch.loose_1", policy_version=1)
        line = next(ln for ln in self.card()["desc"]["lines"] if ln["kind"] == "chosen")
        for zone, want in (("America/Phoenix", "Times are MST (UTC-7)."),
                           ("Asia/Kolkata", "Times are IST (UTC+5:30)."),
                           ("America/Sao_Paulo", "Times are UTC-3.")):
            AppSetting.objects.update_or_create(app_id="hub", key="location", defaults={"value": {
                "latitude": 50.88, "longitude": -119.9, "timezone": zone, "tz_auto": False}})
            ha_access.forget_names()
            self.assertIn(want, self.manage(), zone)
            self.assertIn(want, self.client.get(line["url"]).content.decode(), zone)
        HAInstance.objects.create(id="ha", name="Home", url="http://ha.test:8123")
        page = self.client.get(reverse("hub_settings_ha")).content.decode()
        self.assertIn("Recording since", page)
        self.assertIn("Times are UTC-3.", page)

    # #12: the Block anyway answer for an app with no calls (shot 81).
    def test_block_anyway_for_an_app_with_no_calls(self):
        HAInstance.objects.create(id="ha", name="Home", url="http://ha.test:8123")
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        url = reverse("hub_settings_ha")
        self.assertIn("Block anyway", self.client.get(url).content.decode())
        self.client.post(reverse("hub_settings_ha_mode"), {"op": "waive", "app": "hello"})
        page = self.client.get(url).content.decode()
        self.assertRegex(page, r"No calls in the last 7 days\. Counted as ready by stefan, Today, \d{1,2}:\d\d [AP]M\.")
        self.assertIn(">Undo<", page)

    def test_an_unlimited_app_is_never_offered_block_anyway(self):
        # The gate stays shut while any app is unlimited, so "Counted as ready" next
        # to "Not ready" would be a contradiction: an unlimited app gets no waiver.
        HAInstance.objects.create(id="ha", name="Home", url="http://ha.test:8123")
        self.publish(v("1.0.0", LEGACY))
        services.install("hello")
        page = self.client.get(reverse("hub_settings_ha")).content.decode()
        self.assertIn("Not ready", page)
        self.assertNotIn('value="waive"', page)
        self.assertNotIn(">Block anyway<", page)
        self.assertNotIn("Counted as ready", page)

    # Items 10 and 11: folded rows and mode rows share the 56 px row.
    def test_folds_and_mode_rows_use_the_shared_row(self):
        HAInstance.objects.create(id="ha", name="Home", url="http://ha.test:8123")
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        page = self.client.get(reverse("hub_settings_ha")).content.decode()
        for fold in ("hm-off", "hm-rollback"):
            self.assertRegex(page, rf'<details id="{fold}" class="ha-fold">\s*<summary>.*?ha-chev', fold)
        link = re.search(r'<a class="hm-link" href="([^"]+)">(.*?)</a>', page, re.S)
        self.assertIsNotNone(link)
        self.assertTrue(link.group(1).endswith("#ha"), link.group(1))
        body = link.group(2)
        self.assertIn("hm-chev", body)
        if "hm-mark" in body:
            self.assertLess(body.index("hm-mark"), body.index("hm-chev"))
        self.assertNotIn("<form", body)
