"""M5 H2 copy (plan-delta-h2 §4b, §11, P1; group 12 and 13): the nouns, the carry line and note, the
Connectors "found" line, the paused copy, and the one place an app's display name comes from."""
import re
from pathlib import Path
from types import SimpleNamespace

from bdh_sdk import appliance_contracts as ac
from django.test import SimpleTestCase, TestCase

from appliances import registry
from appliances.control import nouns, results

from .test_m5_registry import EXT_ID, OpsMixin

ROOT = Path(__file__).resolve().parents[2]
NAMES = ["Kitchen feeder", "Hall feeder", "Porch feeder", "Garage feeder", "Den feeder"]


class JoinNamesTests(SimpleTestCase):
    def test_0_to_5_names(self):
        self.assertIsNone(nouns.join_names([]))
        self.assertEqual(nouns.join_names(NAMES[:1]), "Kitchen feeder")
        self.assertEqual(nouns.join_names(NAMES[:2]), "Kitchen feeder and Hall feeder")
        self.assertEqual(nouns.join_names(NAMES[:3]), "Kitchen feeder, Hall feeder and Porch feeder")
        self.assertEqual(nouns.join_names(NAMES[:4]), "Kitchen feeder, Hall feeder, Porch feeder and 1 more")
        self.assertEqual(nouns.join_names(NAMES[:5]), "Kitchen feeder, Hall feeder, Porch feeder and 2 more")

    def test_unnamed_ones_fold_into_and_n_more(self):
        self.assertEqual(nouns.join_names(["Kitchen feeder", "", "Hall feeder", None]),
                         "Kitchen feeder, Hall feeder and 2 more")
        self.assertEqual(nouns.join_names(["Kitchen feeder", "  "], total=4), "Kitchen feeder and 3 more")

    def test_all_unnamed_is_none(self):
        self.assertIsNone(nouns.join_names(["", None, " "]))
        self.assertIsNone(nouns.join_names([], total=3))


class PhraseTests(SimpleTestCase):
    def test_every_base_type_and_the_fallback(self):
        want = {
            "lights/1": ("lights", "lights", "lights"),
            "pet_feeder/1": ("a pet feeder", "2 pet feeders", "5 pet feeders"),
            "water_heater/1": ("a water heater", "2 water heaters", "5 water heaters"),
            "heat_pump/1": ("a heat pump", "2 heat pumps", "5 heat pumps"),
            "generator/1": ("a generator", "2 generators", "5 generators"),
            "laundry/1": ("a laundry machine", "2 laundry machines", "5 laundry machines"),
        }
        self.assertEqual(set(ac.BASE) - set(want), set(), "a new base type needs its noun phrase")
        for t, (one, two, five) in want.items():
            with self.subTest(t):
                self.assertEqual([nouns.phrase(t, n) for n in (1, 2, 5)], [one, two, five])
        for other in ("", "toaster/1", "nobody.thing/1"):
            with self.subTest(other):
                self.assertEqual([nouns.phrase(other, n) for n in (1, 3)], ["an appliance", "3 appliances"])

    def test_found_line_every_type_with_and_without_names(self):
        self.assertEqual(nouns.found_line("PetKit", "pet_feeder/1", ["Kitchen feeder"]),
                         "PetKit found a pet feeder: Kitchen feeder.")
        self.assertEqual(nouns.found_line("PetKit", "pet_feeder/1", [""]), "PetKit found a pet feeder.")
        self.assertEqual(nouns.found_line("PetKit", "pet_feeder/1", ["A", "B"]), "PetKit found 2 pet feeders: A and B.")
        self.assertEqual(nouns.found_line("Gemstone Lights", "lights/1", ["Roofline"]),
                         "Gemstone Lights found lights: Roofline.")
        self.assertEqual(nouns.found_line("Gemstone Lights", "lights/1", ["", ""]), "Gemstone Lights found lights.")
        self.assertEqual(nouns.found_line("EcoNet", "water_heater/1", ["Tank"]), "EcoNet found a water heater: Tank.")
        self.assertEqual(nouns.found_line("Arctic", "heat_pump/1", ["HP1", "HP2"]), "Arctic found 2 heat pumps: HP1 and HP2.")
        self.assertEqual(nouns.found_line("X", "toaster/1", ["T"]), "X found an appliance: T.")
        for t in list(ac.BASE) + ["toaster/1"]:
            for names in ([], ["A"], ["A", "B", "C", "D"]):
                with self.subTest(t=t, names=names):
                    line = nouns.found_line("App", t, names)
                    self.assertTrue(line.endswith("."), line)
                    self.assertNotIn("a lights", line)
                    self.assertNotIn("found a " + t, line)

    def test_negative_control_the_old_derivation_was_wrong_for_lights(self):
        """What the class fix replaced: "found a " + the type's last word ("found a lights")."""
        old = "PetKit found a " + "lights/1".split("/")[0].replace("_", " ")
        self.assertEqual(old, "PetKit found a lights")
        self.assertNotIn("a lights", nouns.found_line("PetKit", "lights/1", []))


class ExtensionNounTests(OpsMixin, TestCase):
    def test_an_extension_takes_its_base_types_noun(self):
        self.assertEqual(nouns.base_of(EXT_ID), "pet_feeder/1")
        self.assertEqual(nouns.phrase(EXT_ID, 1), "a pet feeder")
        self.assertEqual(nouns.phrase("nobody.unknown/1", 1), "an appliance")
        self.assertIsNotNone(registry.stored(EXT_ID))


class CarryCopyTests(SimpleTestCase):
    """UX's approval-card line and approved note, at N = 1, 2, 3, 4, 5, 4 with one unnamed and all unnamed.
    (N = 0 shows neither: the view only renders them for a carry set; see CarryViewTests.)"""

    TAIL = " under the new rules. You can turn it off in Settings → Connectors."

    def test_card_line(self):
        cases = [
            (NAMES[:1], 1, "Kitchen feeder already has Allow control and keeps it"),
            (NAMES[:2], 2, "Kitchen feeder and Hall feeder already have Allow control and keep it"),
            (NAMES[:3], 3, "Kitchen feeder, Hall feeder and Porch feeder already have Allow control and keep it"),
            (NAMES[:4], 4, "Kitchen feeder, Hall feeder, Porch feeder and 1 more already have Allow control "
                           "and keep it"),
            (NAMES[:5], 5, "Kitchen feeder, Hall feeder, Porch feeder and 2 more already have Allow control "
                           "and keep it"),
            (["Kitchen feeder", "", "Hall feeder", "Porch feeder"], 4,
             "Kitchen feeder, Hall feeder, Porch feeder and 1 more already have Allow control and keep it"),
            (["", ""], 2, "2 pet feeders already have Allow control and keep it"),
            ([""], 1, "A pet feeder already has Allow control and keeps it"),
        ]
        for names, n, head in cases:
            with self.subTest(n=n, names=names):
                self.assertEqual(nouns.carry_line(names, n, "pet_feeder/1"), head + self.TAIL)

    def test_approved_note(self):
        self.assertEqual(nouns.carried_note(NAMES[:1], 1), "Kitchen feeder keeps Allow control.")
        self.assertEqual(nouns.carried_note(NAMES[:2], 2), "Kitchen feeder and Hall feeder keep Allow control.")
        self.assertEqual(nouns.carried_note(NAMES[:3], 3),
                         "Kitchen feeder, Hall feeder and Porch feeder keep Allow control.")
        self.assertEqual(nouns.carried_note(NAMES[:5], 5),
                         "Kitchen feeder, Hall feeder, Porch feeder and 2 more keep Allow control.")
        self.assertEqual(nouns.carried_note(["", ""], 2, "lights/1"), "Lights keep Allow control.")
        self.assertEqual(nouns.carried_note([""], 1, "lights/1"), "Lights keep Allow control.")
        self.assertEqual(nouns.carried_note([""], 1), "An appliance keeps Allow control.")

    def test_no_id_or_key_in_any_line(self):
        """Class test: the strings are built from names only."""
        import inspect

        src = inspect.getsource(nouns)
        for banned in (".key", ".pk", "local_id", "app_id", ".id"):
            self.assertNotIn(banned, src, f"nouns must only use names ({banned})")


class PausedCopyTests(SimpleTestCase):
    def test_guest_strings_never_name_the_hub_maintenance_or_rollback(self):
        for s in (results.PAUSED_GUEST, results.PAUSED_VOICE):
            for word in ("hub", "maintenance", "rollback", "roll back", "admin", "quiesce"):
                self.assertNotIn(word, s.lower(), s)
        self.assertEqual(results.PAUSED_GUEST, "Control is paused for now. Try again later.")
        self.assertEqual(results.PAUSED_ADMIN, "Control is paused for maintenance.")
        self.assertEqual(results.PAUSED_VOICE, "Appliance control is paused right now. Try again later.")

    def test_wire_reason_needs_reason_set_2(self):
        paused = SimpleNamespace(reason="writes_disabled", cause="paused")
        other = SimpleNamespace(reason="writes_disabled", cause="")
        self.assertEqual(results.wire_reason(paused, 2), "paused")
        self.assertEqual(results.wire_reason(paused, 1), "writes_disabled")
        self.assertEqual(results.wire_reason(paused), "writes_disabled")
        self.assertEqual(results.wire_reason(other, 2), "writes_disabled")
        self.assertIsNone(results.wire_reason(SimpleNamespace(reason="", cause=""), 2))

    def test_the_paused_template_names_no_command(self):
        html = (ROOT / "appliances/templates/appliances/_paused.html").read_text(encoding="utf-8")
        self.assertIn("Appliance control is paused", html)
        self.assertIn("Apps, voice and guests can't change appliances right now. Readings still update. "
                      "An admin turns it back on with the hub tools.", html)
        self.assertNotIn("quiesce", html.split("#}")[-1])
        self.assertNotIn("manage.py", html)


class UnitWordsTests(SimpleTestCase):
    """The class behind "Feed: 1 portions": a counted word unit after exactly one is singular, for every
    unit any base type's control has; symbol units never change."""

    def units(self):
        from bdh_sdk import appliances as ap

        return {(t, n, c.unit) for t in ac.BASE for n, c in ap.contract(t).controls.items() if c.unit}

    def test_every_base_unit(self):
        units = self.units()
        self.assertIn(("pet_feeder/1", "feed", "portions"), units)  # negative control: the set isn't empty
        for t, n, unit in units:
            with self.subTest(type=t, control=n):
                one, two = results.unit_words(unit, 1), results.unit_words(unit, 2)
                self.assertEqual(two, unit)
                if unit.isalpha():
                    self.assertEqual(one, unit[:-1] if unit.endswith("s") else unit)
                    self.assertFalse(one.endswith("s"), one)
                else:
                    self.assertEqual(one, unit)

    def test_the_sheet_line_reads_one_portion(self):
        from unittest import mock

        from bdh_sdk import appliances as ap

        with mock.patch.object(results, "contract_of", return_value=ap.contract("pet_feeder/1")):
            self.assertEqual(results.value_words(None, "feed", 1), "1 portion")
            self.assertEqual(results.value_words(None, "feed", 1.0), "1 portion")
            self.assertEqual(results.value_words(None, "feed", 3), "3 portions")
            self.assertEqual(results.value_words(None, "feed", 0), "0 portions")

    def test_bools_and_symbols_are_left_alone(self):
        self.assertEqual(results.unit_words("portions", True), "portions")
        self.assertEqual(results.unit_words("%", 1), "%")
        self.assertEqual(results.unit_words("°C", 1), "°C")
        self.assertEqual(results.unit_words("", 1), "")


class StaticTests(SimpleTestCase):
    """Group 13: no ad-hoc noun derivation, app names only through broker.names."""

    SCAN = ("appliances", "hub_settings", "broker")

    def files(self, suffixes=(".py", ".html")):
        for top in self.SCAN:
            for p in (ROOT / top).rglob("*"):
                if p.suffix in suffixes and "tests" not in p.parts and "migrations" not in p.parts:
                    yield p

    def test_no_found_a_type_derivation(self):
        bad = []
        pat = re.compile(r"found an? \{\{|found an? \"\s*\+|found an? '\s*\+|\.split\(\"/\"\)\[0\]\.replace\(\"_\"")
        for p in self.files():
            text = p.read_text(encoding="utf-8")
            for m in pat.finditer(text):
                bad.append(f"{p.relative_to(ROOT)}: {m.group(0)}")
        self.assertEqual(bad, [], "build noun phrases with appliances.control.nouns")

    def test_no_raw_app_id_shown_as_a_name(self):
        """``names.get(x.app_id) or x.app_id`` (the "PETKIT" bug) shows an id when the name map misses."""
        pat = re.compile(r"\.get\(\s*(\w+)\.app_id\s*\)\s+or\s+\1\.app_id(?!\w)|or\s+\w+\.app_id\.upper\(\)")
        bad = []
        for p in self.files((".py",)):
            text = p.read_text(encoding="utf-8")
            bad += [f"{p.relative_to(ROOT)}: {m.group(0)}" for m in pat.finditer(text)]
        self.assertEqual(bad, [], "resolve display names with broker.names")

    def test_negative_control_the_pattern_finds_the_old_code(self):
        pat = re.compile(r"\.get\(\s*(\w+)\.app_id\s*\)\s+or\s+\1\.app_id(?!\w)")
        self.assertTrue(pat.search('app = names.get(p.app_id) or p.app_id'))
        self.assertFalse(pat.search('app = names.get(p.app_id) or broker.names.name_for(p.app_id)'))

    def test_every_consumer_result_goes_through_wire_reason(self):
        """P1: no consumer op or push builds a result's reason itself."""
        for rel in ("appliances/control/consumer.py", "appliances/control/push.py"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            calls = re.findall(r"results\.wire\(([^()]*(?:\([^()]*\))?[^()]*)\)|\bwire\(([^()]*(?:\([^()]*\))?[^()]*)\)",
                               text)
            args = [a or b for a, b in calls]
            self.assertTrue(args, rel)
            for a in args:
                self.assertIn(",", a, f"{rel}: wire({a}) has no reason level")
