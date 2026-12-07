"""The remote settings decoder (broker.remote._settings) and bdh-sdk 0.65.0b3's ``text`` rows.

blackdiamondhub/bdh-app-voice#41, design v2 item 1: a ``text`` row with missing or
malformed bounds is dropped (logged), never shown as an unbounded field; old rows
decode exactly as before.
"""
from bdh_sdk.plugins import INT, MULTI, STR, TEXT, PluginSpec, Setting
from bdh_sdk.runtime.endpoints import describe
from django.test import SimpleTestCase

from broker import remote

GOOD = {"key": "about", "label": "About this place", "type": "text", "default": "", "help": "Help.",
        "minimum": None, "maximum": None, "unit": "", "choices": None, "dynamic_choices": False,
        "max_length": 300, "placeholder": "e.g. A cabin.", "site_facts_note": True}


def decode(*rows):
    return remote._settings("demo", {"settings": list(rows)})


class TextDecoderTests(SimpleTestCase):
    def test_sdk_manifest_round_trips(self):
        spec = PluginSpec(id="demo", app="demo", settings=(
            Setting("about", "About this place", TEXT, default="", max_length=300,
                    placeholder="e.g. A ski-in, ski-out home.", site_facts_note=True, help="Help."),
            Setting("greeting", "Greeting", STR, default="Hi", site_facts_note=True),
            Setting("idle", "Idle", INT, default=5, minimum=1, maximum=9, unit="min"),
            Setting("rooms", "Rooms", MULTI, choices=(("a", "A"),)),
        ))
        decoded = remote._settings("demo", describe(spec))
        self.assertEqual([s.key for s in decoded], ["about", "greeting", "idle", "rooms"])
        about, greeting, idle, _rooms = decoded
        self.assertEqual((about.type, about.max_length, about.placeholder, about.site_facts_note),
                         (TEXT, 300, "e.g. A ski-in, ski-out home.", True))
        self.assertEqual(about.parse("  a\r\nb "), "a b")
        self.assertTrue(greeting.site_facts_note)
        self.assertEqual((idle.max_length, idle.placeholder, idle.site_facts_note), (None, "", False))
        for theirs, ours in zip(spec.settings, decoded):
            for f in ("key", "label", "type", "default", "help", "max_length", "placeholder", "site_facts_note"):
                self.assertEqual(getattr(ours, f), getattr(theirs, f), (theirs.key, f))

    def test_parse_refuses_over_the_limit(self):
        (about,) = decode(GOOD)
        self.assertEqual(about.parse("x" * 300), "x" * 300)
        with self.assertRaisesMessage(ValueError, "Too long: 301 characters, 300 at most."):
            about.parse("x" * 301)

    def test_text_rows_with_bad_bounds_are_dropped_and_logged(self):
        bad = {
            "no max_length": {k: v for k, v in GOOD.items() if k != "max_length"},
            "max_length null": {**GOOD, "max_length": None},
            "max_length 0": {**GOOD, "max_length": 0},
            "max_length 2001": {**GOOD, "max_length": 2001},
            "max_length string": {**GOOD, "max_length": "300"},
            "max_length bool": {**GOOD, "max_length": True},
            "max_length float": {**GOOD, "max_length": 300.0},
            "placeholder null": {**GOOD, "placeholder": None},
            "placeholder two lines": {**GOOD, "placeholder": "a\nb"},
            "placeholder too long": {**GOOD, "placeholder": "p" * 121},
            "default too long": {**GOOD, "default": "d" * 301},
            "default not clean": {**GOOD, "default": " padded "},
            "site_facts_note string": {**GOOD, "site_facts_note": "yes"},
            "site_facts_note 1": {**GOOD, "site_facts_note": 1},
        }
        for why, row in bad.items():
            with self.subTest(why), self.assertLogs("broker.remote", "WARNING") as logs:
                self.assertEqual(decode(row), ())
            self.assertIn("skipping bad setting", logs.output[0])

    def test_bounds_on_other_types_drop_the_row(self):
        # Never an unbounded str that an old reading of the row would allow.
        for extra in ({"max_length": 300}, {"placeholder": "e.g. x"}):
            row = {**GOOD, "type": "str", "site_facts_note": False, **extra}
            with self.subTest(extra), self.assertLogs("broker.remote", "WARNING"):
                self.assertEqual(decode(row), ())

    def test_old_rows_decode_as_before(self):
        old = {"key": "title", "label": "Title", "type": "str", "default": "Hi", "help": "",
               "minimum": None, "maximum": None, "unit": "", "choices": None, "dynamic_choices": False}
        (title,) = decode(old)
        self.assertEqual((title.type, title.default, title.max_length, title.placeholder, title.site_facts_note),
                         (STR, "Hi", None, "", False))
        (untyped,) = decode({**old, "type": None})
        self.assertEqual(untyped.type, STR)

    def test_one_bad_row_does_not_hide_the_others(self):
        old = {"key": "title", "label": "Title", "type": "str", "default": "Hi"}
        with self.assertLogs("broker.remote", "WARNING"):
            decoded = decode({**GOOD, "max_length": 0}, old, GOOD)
        self.assertEqual([s.key for s in decoded], ["title", "about"])
