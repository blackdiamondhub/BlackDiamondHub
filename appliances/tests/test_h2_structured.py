"""M5 H2 review r2: a structured control value (PetKit's schedule edit sends a dict) through the S14 sheet.

``confirm.sheet`` once looked the value up as a dict key (``EQUIVALENTS.get((control, value))``): an
unhashable dict made ``/_bdh/confirm/prepare`` answer 500 before the sheet opened. These tests drive the
real PetKit contract's schedule edits (add, edit, remove) through prepare and redeem, and every shipped
control that needs the sheet, each with a valid value built from its own schema.
"""
import json
import pathlib

from bdh_sdk import appliance_contracts as contracts
from django.test import SimpleTestCase
from django.urls import reverse

from appliances.control import confirm, results
from appliances.models import Command

from .test_h2_s14 import S14Base
from .test_m5_registry import EXT_ID, FEEDER

REAL = json.loads((pathlib.Path(__file__).parent / "fixtures" / "settle_real_contracts.json").read_text())
PETKIT = contracts.Contract.from_dict(REAL["petkit"])
SCHEDULE = "petkit_schedule_edit"

#: PetKit's own three schedule changes (petkit/domain.py ``validate_change``), as its page sends them.
SCHEDULE_EDITS = {
    "add": {"change": {"operation": "add", "day": 2, "time": "07:30", "portions": 2, "name": "Breakfast"},
            "revision": "rev-1"},
    "edit": {"change": {"operation": "edit", "day": 2, "original_seconds": 27000, "time": "08:00", "portions": 1,
                        "name": "Breakfast"}, "revision": "rev-2"},
    "remove": {"change": {"operation": "remove", "day": 1, "original_seconds": 28800}, "revision": "rev-3"},
}


def shipped():
    """Every shipped contract: the hub's base types and the real M5 app extensions."""
    out = dict(contracts.BASE)
    for d in REAL.values():
        c = contracts.Contract.from_dict(d)
        out[c.id] = c
    return out


def screen_controls():
    """``[(contract id, control, ControlDef)]`` for every shipped control that needs the S14 sheet."""
    return sorted(((cid, name, ctl) for cid, c in shipped().items() for name, ctl in (c.controls or {}).items()
                   if getattr(ctl, "confirm", None) == "screen"), key=lambda t: (t[0], t[1]))


def valid(f):
    """A valid value for field/control schema ``f`` (a dict), every optional field included so a structured
    value is as deep as it can be."""
    t = f["type"]
    if t == "bool":
        return True
    if t in ("int", "num"):
        return f["min"]
    if t == "enum":
        values = f.get("values")
        if not isinstance(values, list):
            raise AssertionError(f"no static values to pick from: {f}")
        return values[0]
    if t == "str":
        return "x"
    if t == "list":
        return [valid(f["items"])]
    if t == "object":
        return {name: valid(sub) for name, sub in (f.get("fields") or {}).items()}
    raise AssertionError(f"unknown type {t!r}")


class ValueGeneratorTests(SimpleTestCase):
    def test_every_screen_control_gets_a_value_its_contract_accepts(self):
        rows = screen_controls()
        self.assertIn((FEEDER, "feed"), [(c, n) for c, n, _ in rows])
        self.assertIn((EXT_ID, SCHEDULE), [(c, n) for c, n, _ in rows])
        for cid, name, ctl in rows:
            with self.subTest(cid, control=name):
                contracts.check_command(shipped()[cid], name, valid(ctl.to_dict()))

    def test_the_sheet_words_never_key_by_a_structured_value(self):
        """The class: dicts and lists, nested or not, make words, never a lookup error."""
        appliance = type("A", (), {"name": "Kitchen feeder", "contract": EXT_ID})()
        ctl = PETKIT.controls[SCHEDULE]
        for value in [*(e for e in SCHEDULE_EDITS.values()), [1, 2], {"a": [{"b": 1}]}, [[1]]]:
            with self.subTest(value=value):
                self.assertEqual(confirm.equivalent(SCHEDULE, value), "")
                self.assertEqual(confirm.hold_words(appliance, ctl, SCHEDULE, value), "Change the feeding schedule")
                json.dumps(confirm.sheet(appliance, ctl, SCHEDULE, value, app_name="PetKit"))


class PetKitScheduleThroughTheSheetTests(S14Base):
    """The real PetKit extension on a container connector: prepare opens the sheet, redeem sends once."""

    extension = PETKIT
    databases = {"default", "history"}

    def through(self, control, value):
        self.seam.connector.evidence = control == "feed"  # only a feed makes a feed record
        resp = self.prepare(control=control, value=value)
        self.assertEqual(resp.status_code, 200, resp.content)
        prep = resp.json()
        self.assertEqual(prep["sheet"]["title"], "Kitchen feeder")
        self.assertEqual(prep["sheet"]["eyebrow"], "PetKit")
        self.assertEqual(prep["sheet"]["line"], "")
        done = self.redeem(prep)
        self.assertEqual(done.status_code, 200, done.content)
        self.send_all()
        self.assertEqual(self.vendor.writes[-1], value)
        return prep, Command.objects.get(command_id=done.json()["command_id"])

    def test_add_edit_and_remove_open_the_sheet_and_send_once(self):
        for op, value in SCHEDULE_EDITS.items():
            with self.subTest(op):
                before = len(self.vendor.writes)
                prep, cmd = self.through(SCHEDULE, value)
                self.assertEqual(prep["sheet"]["hold"], "Change the feeding schedule")
                self.assertEqual(len(self.vendor.writes), before + 1)
                self.assertEqual(cmd.value, value)
                # Its result reads as words on the card and to the app, never as a dict.
                d = results.to_dict(cmd, self.feeder)
                self.assertEqual(d["value_text"], "Change the feeding schedule")
        self.client.force_login(self.admin)
        page = self.client.get(reverse("appliances_controls", args=[self.feeder.key]))
        self.assertEqual(page.status_code, 200)
        self.assertEqual(self.client.get(reverse("appliances")).status_code, 200)

    def test_every_shipped_screen_control_through_prepare_and_redeem(self):
        """Each control the shipped contracts mark ``confirm: screen``, with a valid value from its own
        schema. A new one on a contract this rig can't stage fails here until it gets a rig."""
        staged = {FEEDER, EXT_ID}
        for cid, name, ctl in screen_controls():
            with self.subTest(cid, control=name):
                self.assertIn(cid, staged, f"no rig stages {cid}: add one so {name} is driven through prepare")
                self.through(name, valid(ctl.to_dict()))

    def test_negative_control_the_old_lookup_breaks_prepare(self):
        """The bug, put back (the sheet keys its line by the value): prepare raises before the sheet opens."""
        from unittest import mock

        old = lambda control, value: confirm.EQUIVALENTS.get((control, value), "")  # noqa: E731
        with mock.patch.object(confirm, "equivalent", old), self.assertRaises(TypeError):
            self.prepare(control=SCHEDULE, value=SCHEDULE_EDITS["remove"])
