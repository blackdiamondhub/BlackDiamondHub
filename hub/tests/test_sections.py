"""Home screen sections: one set of rules (hub/sections.py) for every path that saves a layout.

The class of bug: the home screen editor and Settings → Home layout each had
their own idea of a valid section, so one could save what the other refused
(or what the home screen then drew wrongly). Every rule here is driven through
both paths, which must agree, and through what's stored.
"""
import json
import re

from django.contrib.auth.models import User
from django.core import signing
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils.html import escape

from hub import layout_store, sections
from hub.modes import layout_groups, tiles_for_mode
from hub.plugins import PluginSpec, Tile
from hub_settings import store as hub_store
from hub_settings.models import AppSetting
from hub_settings.views import SHOWN_SALT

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
        self.assertEqual(self.broken(cases["duplicate"]).message, "There’s already a section called “More”.")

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

    def test_past_the_limit_every_section_is_kept_empty_or_not(self):
        # An older layout that got its built-ins back keeps every section, empty
        # ones too; the limit only stops a save adding one.
        full = [{"key": f"g-{i}", "title": f"S{i}", "tiles": [{"id": f"x:{i}", "size": "m"}]} for i in range(12)]
        empty = [{"key": "g-e1", "title": "E1", "tiles": []}, {"key": "g-e2", "title": "E2", "tiles": []}]
        got = layout_groups({"groups": full[:6] + empty + full[6:]})
        self.assertEqual([g["key"] for g in got],
                         [g["key"] for g in full[:6] + empty + full[6:]] + ["mountain", "lodge", "more"])
        stored = [g["key"] for g in got]
        sections.check([{"key": g["key"], "title": g["title"]} for g in got], stored_keys=stored)
        with self.assertRaises(sections.SectionError) as cm:
            sections.check([{"key": g["key"], "title": g["title"]} for g in got] + [{"key": "g-new", "title": "New"}],
                           stored_keys=stored)
        self.assertEqual(cm.exception.code, "too_many")
        only_empty = layout_groups({"groups": [{"key": f"g-{i}", "title": f"S{i}", "tiles": []} for i in range(14)]})
        self.assertEqual(len(only_empty), 17)

    def test_unposted_tiles_go_back_to_their_stored_place_or_their_default_section(self):
        stored = [{"key": "more", "title": "More", "tiles": [{"id": "a", "size": "s"}, {"id": "b", "size": "l"}]},
                  {"key": "g-x", "title": "Mine", "tiles": [{"id": "c", "size": "s"}]}]
        saving = [{"key": "more", "title": "More", "tiles": [{"id": "b", "size": "m"}]}]
        got = sections.keep_unposted(saving, stored, keep={"a", "c"})
        # a keeps its index and size; c's section is gone, so it's left to its default section.
        self.assertEqual(got, [{"key": "more", "title": "More",
                                "tiles": [{"id": "a", "size": "s"}, {"id": "b", "size": "m"}]}])
        # Only what's in keep comes back, and never twice.
        self.assertEqual(sections.keep_unposted([{"key": "more", "title": "More", "tiles": []}], stored, set()),
                         [{"key": "more", "title": "More", "tiles": []}])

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
        # It makes a "New section" (the home screen's word), and its errors carry the icon, not a typed sign.
        self.assertIn("New section</button>", page)
        self.assertNotIn("Add section", page)
        self.assertNotIn("\\u26a0", page)
        self.assertNotIn("\u26a0", page)


MANY_NAMES = ("hub_settings_location", "hub_settings_home", "hub_settings_quick", "hub_settings_ha",
              "hub_settings_speech", "hub_settings_phone", "hub_settings_assistant", "hub_settings_prefs",
              "hub_settings_apps", "hub_settings_guests", "hub_settings_push", "hub_settings_occupancy")
MANY = PluginSpec(id="many", app="many", tiles=tuple(
    Tile(title=f"T{i}", url_name=name, icon="wifi/hub/icon.svg", section="more") for i, name in enumerate(MANY_NAMES)))


class _Paths:
    """Save through the home screen API or Settings → Home layout, from what's stored now."""

    def setUp(self):
        hub_store.clear()
        self.addCleanup(hub_store.clear)
        self.client.force_login(User.objects.create_user("admin", password="pw", is_staff=True))

    def state(self):
        return self.client.get(URL).json()

    def stored(self):
        return AppSetting.objects.get(app_id="hub", key="home_layout").value

    def save(self, path, edit, undrawn=None, shown=None):
        """Save what each path shows now, after ``edit``.

        The home path posts the editor's model (an admin's tiles). The Settings
        path posts every tile its form draws, with the form's ``shown``, which
        ``shown`` (a set of ids) overrides.
        """
        if path == "home":
            state = self.state()
            groups = [{"key": g["key"], "title": g["title"], "tiles": [dict(t) for t in g["tiles"]]}
                      for g in state["layout"]["groups"]]
            edit(groups)
            body = {"rev": state["rev"], "known": state["known"], "groups": groups}
            if undrawn is not None:
                body["undrawn"] = undrawn
            return self.client.post(URL, json.dumps(body), content_type="application/json")
        page = self.client.get(SETTINGS).content.decode()
        value, rev = layout_store.read()
        groups = [{"key": key, "title": title, "tiles": [{"id": t["id"], "size": t["size"]} for t in tiles]}
                  for key, title, tiles in tiles_for_mode(None, include_empty=True, layout=value or {})]
        edit(groups)
        if shown is None:
            token = re.search(r'name="shown" value="([^"]*)"', page).group(1)
        else:
            token = signing.dumps(sorted(shown), salt=SHOWN_SALT, compress=True)
        return self.client.post(SETTINGS, {"rev": rev, "shown": token, "layout": json.dumps({"groups": groups})})

    def placed(self):
        """Every tile's section and size as the home screen draws the stored layout."""
        return {t["id"]: (key, t["size"]) for key, _title, items in
                tiles_for_mode(None, include_empty=True, layout=self.stored()) for t in items}


@override_settings(HUB_PLUGINS=(MANY,))
class OverTheLimitTests(_Paths, TestCase):
    """An older layout at the limit, whose built-ins come back, loses no section and still saves.

    The class of bug: restoring the built-ins pushed it past 12 and the upgrade
    dropped the last sections people made, tiles and all.
    """

    def legacy(self):
        mine = [{"key": f"g-{i}", "title": f"Mine {i}", "tiles": [{"id": f"many:{name}", "size": "s"}]}
                for i, name in enumerate(MANY_NAMES)]
        layout_store.write(layout_store.NONE, {"groups": mine})
        return mine

    def assert_all_there(self, mine):
        placed = self.placed()
        for group in mine:
            self.assertEqual(placed[group["tiles"][0]["id"]], (group["key"], "s"))

    def test_the_upgrade_keeps_every_populated_section(self):
        mine = self.legacy()
        got = layout_groups(self.stored())
        self.assertEqual([g["key"] for g in got], [g["key"] for g in mine] + ["mountain", "lodge", "more"])
        self.assertEqual(len(self.state()["layout"]["groups"]), 15)
        self.assert_all_there(mine)

    def test_a_later_save_keeps_them_on_both_paths_but_adds_none(self):
        for path in ("home", "settings"):
            with self.subTest(path):
                AppSetting.objects.all().delete()
                hub_store.clear()
                mine = self.legacy()
                response = self.save(path, lambda g: g[0].update(title="Renamed"))
                self.assertIn(response.status_code, (200, 302), response.content)
                self.assertEqual(len(self.stored()["groups"]), 15)
                self.assertEqual(self.stored()["groups"][0]["title"], "Renamed")
                self.assert_all_there(mine)
                # The limit still stops a new section...
                response = self.save(path, lambda g: g.append({"key": "g-new", "title": "One more", "tiles": []}))
                self.assertEqual(response.status_code, 400)
                if path == "home":
                    self.assertEqual(response.json()["reason"], "too_many")
                else:
                    self.assertContains(response, "There can be at most 12 sections.", status_code=400)
                self.assertNotIn("g-new", [g["key"] for g in self.stored()["groups"]])

                # ...but one can still go (its tile moved out first).
                def drop_first(g):
                    g[1]["tiles"] += g[0]["tiles"]
                    del g[0]
                response = self.save(path, drop_first)
                self.assertIn(response.status_code, (200, 302), response.content)
                self.assertEqual(len(self.stored()["groups"]), 14)

    def test_a_section_emptied_past_the_limit_survives_later_saves(self):
        """Moving the last tile out of a section in a 15-section layout doesn't lose the section.

        The class of bug: the empty section vanished from the drawn layout, and
        the next save deleted it, though the user never removed it.
        """
        for path in ("home", "settings"):
            with self.subTest(path):
                AppSetting.objects.all().delete()
                hub_store.clear()
                mine = self.legacy()
                keys = [g["key"] for g in mine] + ["mountain", "lodge", "more"]

                def empty_first(g):
                    g[1]["tiles"] += g[0]["tiles"]
                    g[0]["tiles"] = []
                response = self.save(path, empty_first)
                self.assertIn(response.status_code, (200, 302), response.content)
                self.assertEqual([g["key"] for g in self.state()["layout"]["groups"]], keys)
                # Reload and save again: the empty section is still drawn, so it's still posted.
                response = self.save(path, lambda g: g[2].update(title="Renamed"))
                self.assertIn(response.status_code, (200, 302), response.content)
                stored = self.stored()["groups"]
                self.assertEqual([g["key"] for g in stored], keys)
                self.assertEqual(stored[0]["tiles"], [])
                self.assertEqual(len(layout_groups(self.stored())), 15)
                # A 16th is still refused.
                response = self.save(path, lambda g: g.append({"key": "g-new", "title": "One more", "tiles": []}))
                self.assertEqual(response.status_code, 400)
                self.assertEqual([g["key"] for g in self.stored()["groups"]], keys)


@override_settings(HUB_PLUGINS=PLUGINS)
class UndrawnTilesTests(_Paths, TestCase):
    """A tile the page didn't draw (the lodge card with nothing to show) is never missing.

    The class of bug: removing a section whose only tile the page hadn't drawn
    was refused as ``missing_tile``, so the section could never go.
    """

    def mine(self, tiles):
        state = self.state()
        groups = [{"key": g["key"], "title": g["title"], "tiles": [t for t in g["tiles"]
                                                                   if t["id"] not in {x["id"] for x in tiles}]}
                  for g in state["layout"]["groups"]]
        groups.append({"key": "g-x", "title": "Mine", "tiles": tiles})
        layout_store.write(state["rev"], {"groups": groups})

    def drop_mine(self, groups):
        mine = [g for g in groups if g["key"] == "g-x"][0]
        groups.remove(mine)
        return mine["tiles"]

    def test_removing_a_section_holding_only_an_undrawn_tile(self):
        self.mine([{"id": "hub:lodge", "size": "l"}])
        # After a reload: the page didn't draw the lodge card, so it posts the section's removal without it.
        response = self.save("home", self.drop_mine, undrawn=["hub:lodge"])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn("g-x", [g["key"] for g in self.stored()["groups"]])
        self.assertEqual(self.placed()["hub:lodge"][0], "lodge")

    def test_any_undrawn_tile_goes_back_to_its_default_section(self):
        self.mine([{"id": "wifi:hub_settings_location", "size": "s"}, {"id": "hub:lodge", "size": "l"}])
        response = self.save("home", self.drop_mine, undrawn=["wifi:hub_settings_location", "hub:lodge"])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.placed()["wifi:hub_settings_location"][0], "more")
        self.assertEqual(self.placed()["hub:lodge"][0], "lodge")

    def test_an_undrawn_tile_whose_section_stays_keeps_its_place_and_size(self):
        self.mine([{"id": "hub:lodge", "size": "s"}, {"id": "wifi:hub_settings_location", "size": "m"}])

        def leave_out(groups):
            [g for g in groups if g["key"] == "g-x"][0]["tiles"] = [{"id": "wifi:hub_settings_location", "size": "m"}]
        response = self.save("home", leave_out, undrawn=["hub:lodge"])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([g for g in self.stored()["groups"] if g["key"] == "g-x"][0]["tiles"],
                         [{"id": "hub:lodge", "size": "s"}, {"id": "wifi:hub_settings_location", "size": "m"}])

    def test_a_drawn_tile_left_out_is_still_missing(self):
        self.mine([{"id": "wifi:hub_settings_location", "size": "s"}])
        for undrawn in (None, [], ["hub:lodge"], ["not:known"]):
            with self.subTest(undrawn=undrawn):
                response = self.save("home", self.drop_mine, undrawn=undrawn)
                self.assertEqual(response.json()["code"], "missing_tile")
        self.assertIn("g-x", [g["key"] for g in self.stored()["groups"]])

    def test_undrawn_must_be_a_list_of_ids(self):
        for bad in ("hub:lodge", [1], [""], {"hub:lodge": 1}):
            with self.subTest(bad=bad):
                self.assertEqual(self.save("home", lambda g: None, undrawn=bad).json()["code"], "bad_shape")


@override_settings(HUB_PLUGINS=PLUGINS)
class SettingsKeepsUnpostedTilesTests(_Paths, TestCase):
    """Removing a section in Settings never resets a tile the form showed.

    The class of bug: a tile the form showed lost its section and size when
    its section was removed (it fell back to its default section). Now a tile
    the form showed goes where the form posted it, at the posted size (the
    form moves a removed section's tiles to the section above, or below for
    the first); one it showed but left out is refused, as the home screen
    refuses a drawn tile left out. Only a tile the form didn't show (installed
    since) keeps its stored place, or goes to its default section if that
    section is gone.
    """

    TILE = "wifi:hub_settings_location"

    def setUp(self):
        super().setUp()
        state = self.state()
        groups = [{"key": g["key"], "title": g["title"], "tiles": [t for t in g["tiles"] if t["id"] != self.TILE]}
                  for g in state["layout"]["groups"]]
        # Mine sits under "mountain", so the form's neighbour isn't the tile's default section ("more").
        groups.insert(1, {"key": "g-x", "title": "Mine", "tiles": [{"id": self.TILE, "size": "s"}]})
        layout_store.write(state["rev"], {"groups": groups})

    def without(self, groups, tile_id):
        for g in groups:
            g["tiles"] = [t for t in g["tiles"] if t["id"] != tile_id]

    def everything_but(self, tile_id):
        """The ids a form drawn before ``tile_id`` was installed would have shown."""
        return {t["id"] for _k, _t, tiles in tiles_for_mode(None, include_empty=True) for t in tiles} - {tile_id}

    def test_removing_a_section_keeps_the_posted_place_and_size_of_its_tiles(self):
        for size in ("s", "l"):
            with self.subTest(size=size):
                def remove(groups):
                    # As the form does: the removed section's tiles go to the section above.
                    mine = [g for g in groups if g["key"] == "g-x"][0]
                    above = groups[groups.index(mine) - 1]
                    above["tiles"] += [dict(t, size=size) for t in mine["tiles"]]
                    groups.remove(mine)
                before = self.stored()
                response = self.save("settings", remove)
                self.assertIn(response.status_code, (200, 302), response.content)
                self.assertNotIn("g-x", [g["key"] for g in self.stored()["groups"]])
                self.assertEqual(self.placed()[self.TILE], ("mountain", size))
                layout_store.write(layout_store.read()[1], before)

    def test_a_shown_tile_left_out_is_refused(self):
        def remove_and_leave_out(groups):
            self.without(groups, self.TILE)
            groups[:] = [g for g in groups if g["key"] != "g-x"]
        for edit in (lambda g: self.without(g, self.TILE), remove_and_leave_out):
            before = self.stored()
            response = self.save("settings", edit)
            self.assertContains(response, escape("That layout couldn't be saved. Try again."), status_code=400)
            self.assertEqual(self.stored(), before)
            self.assertEqual(self.placed()[self.TILE], ("g-x", "s"))

    def test_moving_a_tile_moves_it(self):
        def move(groups):
            self.without(groups, self.TILE)
            [g for g in groups if g["key"] == "more"][0]["tiles"].insert(0, {"id": self.TILE, "size": "l"})
        response = self.save("settings", move)
        self.assertIn(response.status_code, (200, 302), response.content)
        self.assertEqual(self.placed()[self.TILE], ("more", "l"))

    def test_a_tile_the_form_did_not_show_keeps_its_section_and_size(self):
        response = self.save("settings", lambda g: self.without(g, self.TILE), shown=self.everything_but(self.TILE))
        self.assertIn(response.status_code, (200, 302), response.content)
        self.assertEqual(self.placed()[self.TILE], ("g-x", "s"))

    def test_a_tile_the_form_did_not_show_whose_section_was_removed_goes_to_its_default(self):
        def drop(groups):
            self.without(groups, self.TILE)
            groups[:] = [g for g in groups if g["key"] != "g-x"]
        response = self.save("settings", drop, shown=self.everything_but(self.TILE))
        self.assertIn(response.status_code, (200, 302), response.content)
        self.assertEqual(self.placed()[self.TILE][0], "more")

    def test_a_forged_shown_is_refused(self):
        state = self.state()
        response = self.client.post(SETTINGS, {"rev": state["rev"], "shown": "nope",
                                               "layout": json.dumps(state["layout"])})
        self.assertEqual(response.status_code, 400)
