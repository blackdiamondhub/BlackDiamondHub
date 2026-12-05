"""Home screen sections: one set of rules (hub/sections.py) for every path that saves a layout.

The class of bug: the home screen editor and Settings → Home layout each had
their own idea of a valid section, so one could save what the other refused
(or what the home screen then drew wrongly). Every rule here is driven through
both paths, which must agree, and through what's stored.
"""
import json
import re

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils.html import escape

from hub import layout_store, sections
from hub.modes import layout_groups, tiles_for_mode
from hub_settings import store as hub_store
from hub_settings.models import AppSetting

from .test_home_edit import PLUGINS, URL, ids

SETTINGS = "/settings/home/"
BUILTIN = [("mountain", "Outside"), ("lodge", "Inside"), ("more", "More")]


def secs(*pairs):
    return [{"key": k, "title": t} for k, t in pairs]


class RulesTests(SimpleTestCase):
    """hub.sections.check on its own."""

    def broken(self, groups):
        with self.assertRaises(sections.SectionError) as cm:
            sections.check(groups)
        return cm.exception

    def test_a_valid_layout_comes_back_tidied(self):
        got = sections.check(secs(("g-a", "  Ski   gear "), *BUILTIN))
        self.assertEqual(got, ["Ski gear", "Outside", "Inside", "More"])

    def test_names_are_compared_tidied_and_ignoring_case(self):
        self.assertEqual(sections.same("  More\t "), sections.same("more"))
        self.assertEqual(sections.tidy(" a \n b "), "a b")
        self.assertEqual(sections.tidy(None), "")

    def test_every_rule(self):
        cases = {
            "blank": secs(("g-a", "   "), *BUILTIN),
            "duplicate": secs(*BUILTIN, ("g-a", "  mORe ")),
            "too_long": secs(("g-a", "x" * 41), *BUILTIN),
            "too_many": secs(*BUILTIN, *[(f"g-{i}", f"S{i}") for i in range(10)]),
            "builtin": secs(("mountain", "Outside"), ("more", "More")),
            "shape": secs(("Bad Key", "x"), *BUILTIN),
        }
        for code, groups in cases.items():
            with self.subTest(code):
                self.assertEqual(self.broken(groups).code, code)
        self.assertEqual(self.broken([]).code, "shape")
        self.assertEqual(self.broken(secs(*BUILTIN, ("more", "Again"))).code, "shape")
        self.assertEqual(self.broken(cases["duplicate"]).message, "There's already a section called “More”.")

    def test_the_limits_themselves_are_allowed(self):
        sections.check(secs(("g-a", "x" * 40), *BUILTIN))
        sections.check(secs(*BUILTIN, *[(f"g-{i}", f"S{i}") for i in range(9)]))
        # Whitespace doesn't count towards the 40.
        sections.check(secs(("g-a", "  " + "x" * 40 + "  "), *BUILTIN))


@override_settings(HUB_PLUGINS=PLUGINS)
class BothPathsTests(TestCase):
    """The home screen API and Settings → Home layout refuse and accept the same sections."""

    def setUp(self):
        hub_store.clear()
        self.addCleanup(hub_store.clear)
        self.admin = User.objects.create_user("admin", password="pw", is_staff=True)
        self.client.force_login(self.admin)

    def state(self):
        return self.client.get(URL).json()

    def groups(self, state):
        return [{"key": g["key"], "title": g["title"], "tiles": [dict(t) for t in g["tiles"]]}
                for g in state["layout"]["groups"]]

    def home(self, edit):
        state = self.state()
        groups = self.groups(state)
        edit(groups)
        return self.client.post(URL, json.dumps({"rev": state["rev"], "known": state["known"], "groups": groups}),
                                content_type="application/json")

    def settings(self, edit):
        state = self.state()
        groups = self.groups(state)
        edit(groups)
        return self.client.post(SETTINGS, {"rev": state["rev"], "layout": json.dumps({"groups": groups})})

    BAD = {
        "blank": lambda g: g[0].update(title=" \t "),
        "duplicate": lambda g: g.append({"key": "g-x", "title": "  " + g[-1]["title"].upper() + "  ", "tiles": []}),
        "too_long": lambda g: g.append({"key": "g-x", "title": "x" * 41, "tiles": []}),
        "too_many": lambda g: g.extend({"key": f"g-{i}", "title": f"S{i}", "tiles": []} for i in range(13 - len(g))),
        "builtin": lambda g: g.pop(0),
    }

    def test_both_paths_refuse_the_same_sections_with_the_same_message(self):
        for reason, edit in self.BAD.items():
            with self.subTest(reason):
                groups = self.groups(self.state())
                edit(groups)
                try:
                    sections.check(groups)
                except sections.SectionError as exc:
                    code, message = exc.code, exc.message
                self.assertEqual(code, reason)
                response = self.home(edit)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.json(), {"code": "sections", "reason": reason, "detail": message})
                response = self.settings(edit)
                self.assertEqual(response.status_code, 400)
                self.assertContains(response, escape(message), status_code=400)
                self.assertFalse(AppSetting.objects.exists())

    def test_both_paths_accept_the_limits(self):
        def edit(g):
            g[0]["title"] = "y" * 40
            g.extend({"key": f"g-{i}", "title": f"S{i}", "tiles": []} for i in range(12 - len(g)))
        for path in (self.home, self.settings):
            with self.subTest(path.__name__):
                hub_store.clear()
                response = path(edit)
                self.assertIn(response.status_code, (200, 302), response.content)
                stored = AppSetting.objects.get(app_id="hub", key="home_layout").value["groups"]
                self.assertEqual(len(stored), 12)
                self.assertEqual(stored[0]["title"], "y" * 40)

    def test_names_are_saved_tidied_on_both_paths(self):
        for path in (self.home, self.settings):
            with self.subTest(path.__name__):
                hub_store.clear()
                path(lambda g: g[0].update(title="  Ski \t gear "))
                self.assertEqual(AppSetting.objects.get(key="home_layout").value["groups"][0]["title"], "Ski gear")


@override_settings(HUB_PLUGINS=PLUGINS)
class HomeEditSectionsTests(TestCase):
    """What the home screen editor may now do with sections."""

    def setUp(self):
        hub_store.clear()
        self.addCleanup(hub_store.clear)
        self.admin = User.objects.create_user("admin", password="pw", is_staff=True)
        self.client.force_login(self.admin)

    def state(self):
        return self.client.get(URL).json()

    def post(self, state, groups):
        return self.client.post(URL, json.dumps({"rev": state["rev"], "known": state["known"], "groups": groups}),
                                content_type="application/json")

    def stored(self):
        return AppSetting.objects.get(app_id="hub", key="home_layout").value

    def test_rename_add_and_move_into_a_new_section(self):
        state = self.state()
        groups = [{"key": g["key"], "title": g["title"], "tiles": list(g["tiles"])} for g in state["layout"]["groups"]]
        groups[0]["title"] = "On the mountain"
        moved = groups[-1]["tiles"].pop(0)
        groups.append({"key": "g-ski", "title": "Ski gear", "tiles": [moved]})
        response = self.post(state, groups)
        self.assertEqual(response.status_code, 200, response.content)
        d = response.json()
        self.assertEqual([g["key"] for g in d["layout"]["groups"]], ["mountain", "lodge", "more", "g-ski"])
        self.assertEqual(d["layout"]["groups"][0]["title"], "On the mountain")
        self.assertEqual(ids(d["layout"])[-1], [moved["id"]])
        self.assertEqual(self.stored()["groups"][-1], {"key": "g-ski", "title": "Ski gear", "tiles": [moved]})

    def test_an_empty_section_is_kept_and_shown_only_while_editing(self):
        state = self.state()
        groups = [{"key": g["key"], "title": g["title"], "tiles": list(g["tiles"])} for g in state["layout"]["groups"]]
        groups.append({"key": "g-empty", "title": "Ski gear", "tiles": []})
        self.assertEqual(self.post(state, groups).status_code, 200)
        self.assertIn("g-empty", [g["key"] for g in self.state()["layout"]["groups"]])
        page = self.client.get("/").content.decode()
        self.assertNotIn('id="hub-pane-g-empty"', page)
        # The editor's data still has it, so edit mode can show it.
        data = json.loads(re.search(r'id="hub-edit-data"[^>]*>(.*?)</script>', page, re.S).group(1))
        self.assertIn("g-empty", [g["key"] for g in data["layout"]["groups"]])

    def test_removing_a_section_never_loses_a_tile(self):
        state = self.state()
        groups = [{"key": g["key"], "title": g["title"], "tiles": list(g["tiles"])} for g in state["layout"]["groups"]]
        moved = groups[-1]["tiles"].pop(0)
        groups.append({"key": "g-x", "title": "Mine", "tiles": [moved]})
        # A tile only some modes see sits in the section too.
        groups[-1]["tiles"].append({"id": "guesty:hub_settings_ha", "size": "l"})
        layout_store.write(state["rev"], {"groups": groups})
        state = self.state()
        mine = [{"key": g["key"], "title": g["title"], "tiles": list(g["tiles"])} for g in state["layout"]["groups"]]
        # Dropping the section and the tile the page showed in it is refused...
        dropped = [g for g in mine if g["key"] != "g-x"]
        self.assertEqual(self.post(state, dropped).json()["code"], "missing_tile")
        self.assertIn("g-x", [g["key"] for g in self.stored()["groups"]])
        # ...the page moves it out first, and the tile it couldn't see goes back to its own section.
        dropped[-1]["tiles"].append(moved)
        response = self.post(state, dropped)
        self.assertEqual(response.status_code, 200, response.content)
        layout = response.json()["layout"]
        self.assertNotIn("g-x", [g["key"] for g in layout["groups"]])
        self.assertIn(moved["id"], ids(layout)[-1])
        placed = {t["id"]: key for key, _title, items in
                  tiles_for_mode(None, include_empty=True, layout=self.stored()) for t in items}
        self.assertIn(placed["guesty:hub_settings_ha"], sections.BUILTIN)

    def test_tiles_the_editor_cannot_see_stay_in_their_section_by_key(self):
        # A guest-only tile in a section of its own keeps it when sections are reordered.
        state = self.state()
        groups = [{"key": g["key"], "title": g["title"], "tiles": list(g["tiles"])} for g in state["layout"]["groups"]]
        groups.append({"key": "g-guest", "title": "Guests", "tiles": [{"id": "guesty:hub_settings_ha", "size": "l"}]})
        layout_store.write(state["rev"], {"groups": groups})
        state = self.state()
        mine = [{"key": g["key"], "title": g["title"], "tiles": list(g["tiles"])} for g in state["layout"]["groups"]]
        mine.reverse()
        self.assertEqual(self.post(state, mine).status_code, 200)
        guest = [g for g in self.stored()["groups"] if g["key"] == "g-guest"][0]
        self.assertEqual(guest["tiles"], [{"id": "guesty:hub_settings_ha", "size": "l"}])
        self.assertEqual(self.stored()["groups"][0]["key"], "g-guest")

    def test_an_older_page_posting_no_names_keeps_the_stored_ones(self):
        state = self.state()
        groups = [{"key": g["key"], "tiles": list(g["tiles"])} for g in state["layout"]["groups"]]
        self.assertEqual(self.post(state, groups).status_code, 200)
        self.assertEqual([g["title"] for g in self.stored()["groups"]],
                         [g["title"] for g in state["layout"]["groups"]])

    def test_a_name_that_is_not_text_is_bad_shape(self):
        state = self.state()
        groups = [{"key": g["key"], "title": g["title"], "tiles": list(g["tiles"])} for g in state["layout"]["groups"]]
        groups[0]["title"] = ["x"]
        self.assertEqual(self.post(state, groups).json()["code"], "bad_shape")


class StoredLayoutTests(SimpleTestCase):
    """Whatever is stored (older data, a hand edit), the home screen keeps the rules."""

    def test_missing_built_ins_come_back_at_the_end(self):
        got = layout_groups({"groups": [{"key": "g-a", "title": "Mine", "tiles": []},
                                         {"key": "more", "title": "More", "tiles": []}]})
        self.assertEqual([g["key"] for g in got], ["g-a", "more", "mountain", "lodge"])

    def test_duplicate_and_blank_names_are_made_unique(self):
        got = layout_groups({"groups": [{"key": "more", "title": "More", "tiles": []},
                                        {"key": "g-a", "title": " more ", "tiles": []},
                                        {"key": "g-b", "title": "  ", "tiles": []}]})
        titles = [g["title"] for g in got]
        self.assertEqual(titles[:2], ["More", "more 2"])
        self.assertTrue(titles[2])
        self.assertEqual(len({sections.same(t) for t in titles}), len(titles))
        sections.check([{"key": g["key"], "title": g["title"]} for g in got])

    def test_too_many_drops_sections_people_made_never_a_built_in(self):
        mine = [{"key": f"g-{i}", "title": f"S{i}", "tiles": []} for i in range(14)]
        got = layout_groups({"groups": mine})
        self.assertEqual(len(got), sections.MAX_SECTIONS)
        self.assertTrue({"mountain", "lodge", "more"} <= {g["key"] for g in got})
        sections.check([{"key": g["key"], "title": g["title"]} for g in got])

    def test_long_names_are_cut_to_the_limit(self):
        got = layout_groups({"groups": [{"key": "more", "title": "x" * 60, "tiles": []}]})
        self.assertEqual(len(got[0]["title"]), sections.MAX_NAME)


@override_settings(HUB_PLUGINS=PLUGINS)
class SettingsPageTests(TestCase):
    def setUp(self):
        hub_store.clear()
        self.addCleanup(hub_store.clear)
        self.client.force_login(User.objects.create_user("admin", password="pw", is_staff=True))

    def test_built_in_sections_have_no_remove_button(self):
        layout = {"groups": [*[{"key": k, "title": t, "tiles": []} for k, t in BUILTIN],
                             {"key": "g-x", "title": "Mine", "tiles": []}]}
        layout_store.write(layout_store.NONE, layout)
        page = self.client.get(SETTINGS).content.decode()
        cards = dict(re.findall(r'<section class="hst-card hl-group" data-key="([^"]+)">(.*?)</section>', page, re.S))
        self.assertEqual(set(cards), {"mountain", "lodge", "more", "g-x"})
        for key in ("mountain", "lodge", "more"):
            self.assertNotIn("hl-gbtn del", cards[key], key)
        self.assertIn("hl-gbtn del", cards["g-x"])
        # The page says "section", never the old word, in anything it shows.
        shown = re.sub(r"<[^>]+>", " ", re.sub(r"<script.*?</script>|<style.*?</style>", "", page, flags=re.S))
        self.assertNotRegex(shown, r"(?i)\bgroups?\b")
