"""M3 PR2: the appliance permission rows (UX) and the Who column's app names.

The rows: ``appliances.read`` "See appliances", ``appliances.history`` "See appliance history",
``appliances.control`` "Control appliances" (off by default, with the Allow-control line), a connector's
own binding as one info row with no switch, types by the name the Connectors picker shows and never a
raw id; a type this hub doesn't know can't be turned on."""
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase

from appliances.control import ui
from appliances.control.common import ADMIN, GUEST, HUB, contract_of

from .apps_views import (APPLIANCE_ROWS, OWN_APPLIANCES, UNKNOWN_APPLIANCE, _perm_rows, _short, _toggled, _type_title,
                         describe)

READ = "appliances.read:water_heater/1"
HISTORY = "appliances.history:water_heater/1"
CONTROL = "appliances.control:water_heater/1"
ALL = "appliances.read:*"


class RowTests(TestCase):
    def setUp(self):
        self.heater = contract_of("water_heater/1")
        self.name = _type_title(self.heater)

    def assertNoRawIds(self, row):
        text = " ".join(str(row.get(k) or "") for k in ("title", "detail", "note"))
        for raw in ("water_heater", "/1", "owner", "appliances.", "*"):
            self.assertNotIn(raw, text, row)

    def test_the_three_grants(self):
        for perm, (icon, title, note) in ((READ, APPLIANCE_ROWS["read"]), (HISTORY, APPLIANCE_ROWS["history"]),
                                          (CONTROL, APPLIANCE_ROWS["control"])):
            with self.subTest(perm):
                row = describe(perm)
                self.assertEqual((row["icon"], row["title"], row["note"]), (icon, title, note))
                self.assertTrue(row["grantable"])
                self.assertNoRawIds(row)
        self.assertEqual(describe(READ)["detail"], self.name)
        self.assertEqual(describe(HISTORY)["detail"], self.name)
        self.assertEqual(APPLIANCE_ROWS["read"][:2], ("fa-plug", "See appliances"))
        self.assertEqual(APPLIANCE_ROWS["history"][:2], ("fa-chart-line", "See appliance history"))
        self.assertEqual(APPLIANCE_ROWS["control"], (
            "fa-sliders", "Control appliances", "Each appliance also needs Allow control in Settings → Connectors."))

    def test_control_lists_the_controls_by_label(self):
        labels = [(c.label or n.replace("_", " ")).lower() for n, c in self.heater.controls.items()]
        self.assertEqual(describe(CONTROL)["detail"], f"{self.name}: {', '.join(labels)}")
        self.assertTrue(describe(CONTROL)["detail"].startswith("Water heater: mode, "))

    def test_every_type(self):
        row = describe(ALL)
        self.assertTrue(row["detail"] == "All appliances" or row["detail"].startswith("All appliances except "),
                        row)
        self.assertNoRawIds(row)

    def test_a_type_this_hub_does_not_know_cannot_be_turned_on(self):
        for perm in ("appliances.read:pool_pump/9", "appliances.control:pool_pump/9"):
            with self.subTest(perm):
                row = describe(perm)
                self.assertEqual((row["detail"], row["grantable"]), (UNKNOWN_APPLIANCE, False))
                rows = _perm_rows([perm], {})
                self.assertFalse(rows[0]["on"])

    def test_own_binding_is_one_info_row(self):
        rows = _perm_rows(["appliances.report", "appliances.register"], {})
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["icon"], rows[0]["title"], rows[0]["detail"], rows[0]["info"]),
                         (OWN_APPLIANCES["icon"], "Its own appliances",
                          "Reads and changes the appliances it connects. "
                          "Changes need Allow control in Settings → Connectors.", True))

    def test_the_one_line_summary(self):
        self.assertEqual(_short(["appliances.report", "appliances.register"]), "Its own appliances")
        self.assertEqual(_short([READ]), f"See appliances ({self.name})")

    def test_control_starts_off_and_reads_start_on(self):
        rows = {r["value"]: r for r in _perm_rows([READ, HISTORY, CONTROL], {})}
        self.assertEqual({p: r["on"] for p, r in rows.items()}, {READ: True, HISTORY: True, CONTROL: False})
        self.assertNotIn("off by default", " ".join(str(v) for r in rows.values() for v in r.values()))

    def test_appliance_grants_are_ticked_one_by_one(self):
        self.assertTrue(all(_toggled(p) for p in (READ, HISTORY, CONTROL, ALL)))
        self.assertFalse(_toggled("alerts"))
        self.assertFalse(_toggled("appliances.report"))


class WhoTests(SimpleTestCase):
    def cmd(self, cls=ADMIN, label="Stefan", app_name="", install_id=None):
        return SimpleNamespace(principal_class=cls, label=label, app_name=app_name, install_id=install_id)

    def test_the_who_column(self):
        cases = [
            (self.cmd(), "Stefan"),
            (self.cmd(label=""), "Someone"),
            (self.cmd(GUEST, label="Guest name"), "Guest"),
            (self.cmd(HUB, label=""), "Schedule"),
            (self.cmd(app_name="Dashboard", install_id=7), "Stefan via Dashboard"),
            (self.cmd(GUEST, label="x", app_name="Dashboard", install_id=7), "Guest via Dashboard"),
            (self.cmd(label="", app_name="Dashboard", install_id=7), "Someone via Dashboard"),
        ]
        for cmd, want in cases:
            with self.subTest(want):
                self.assertEqual(ui._who(cmd), want)
