"""M3 PR2: the appliance permission rows (UX) and the Who column's app names.

The rows: ``appliances.read`` "See appliances", ``appliances.history`` "See appliance history",
``appliances.control`` "Control appliances" (off by default, with the Allow-control line), a connector's
own binding as one info row with no switch, types by the name the Connectors picker shows and never a
raw id; a type this hub doesn't know can't be turned on."""
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase

from appliances.control import ui
from appliances.control.common import ADMIN, GUEST, HUB, contract_of

from .apps_views import (APPLIANCE_ROWS, OWN_APPLIANCES, THIRD_PARTY, UNKNOWN_APPLIANCE, _perm_rows, _short,
                         _third_party, _toggled, _type_title, describe)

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
            "fa-sliders", "Control appliances", "Each appliance also needs Allow control in Settings → Connectors."))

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
                          "Changes need Allow control in Settings → Connectors.", True))

    def test_the_one_line_summary(self):
        self.assertEqual(_short(["appliances.report", "appliances.register"]), "Its own appliances")
        self.assertEqual(_short([READ]), "See appliances")  # titles only (UX): the details are on the sheet
        self.assertEqual(_short([CONTROL, READ, HISTORY]),
                         "See appliances · See appliance history · Control appliances")
        self.assertEqual(_short([ALL]), "See appliances")

    def test_rows_go_see_then_history_then_control_whatever_the_manifest_order(self):
        for order in ([CONTROL, HISTORY, READ], [HISTORY, CONTROL, READ], [READ, HISTORY, CONTROL]):
            with self.subTest(order):
                self.assertEqual([r["title"] for r in _perm_rows(order, {})],
                                 ["See appliances", "See appliance history", "Control appliances"])

    def test_other_permissions_keep_their_place(self):
        rows = _perm_rows(["alerts", CONTROL, "notify", READ], {})
        self.assertEqual([r["value"] for r in rows], ["alerts", READ, CONTROL, "notify"])

    def test_control_starts_off_and_reads_start_on(self):
        rows = {r["value"]: r for r in _perm_rows([READ, HISTORY, CONTROL], {})}
        self.assertEqual({p: r["on"] for p, r in rows.items()}, {READ: True, HISTORY: True, CONTROL: False})
        self.assertNotIn("off by default", " ".join(str(v) for r in rows.values() for v in r.values()))

    def test_appliance_grants_are_ticked_one_by_one(self):
        self.assertTrue(all(_toggled(p) for p in (READ, HISTORY, CONTROL, ALL)))
        self.assertFalse(_toggled("alerts"))
        self.assertFalse(_toggled("appliances.report"))


class OwnRowFormTests(TestCase):
    """r1 M8: the own-appliances row is one row, but Save submits both of its grants (report and
    register), so saving the form never drops one."""

    OWN = ["appliances.report", "appliances.register"]

    def setUp(self):
        from django.contrib.auth import get_user_model

        from broker.tests.base import make_install, manifest, reset_broker

        reset_broker()
        self.addCleanup(reset_broker)
        perms = [*self.OWN, READ]
        self.record = make_install("conn_x", manifest=manifest(id="conn_x", kind="connector", permissions=perms),
                                   requested=perms, grants=perms)
        self.client.force_login(get_user_model().objects.create_user("staff", is_staff=True))

    def posted(self, rows):
        """What the browser sends for ``rows`` as the switch partial renders them (hidden inputs and
        ticked checkboxes named ``perm``)."""
        import re

        from django.template.loader import render_to_string

        out = []
        for p in rows:
            html = render_to_string("hub_settings/_perm_switch.html", {"p": p})
            for tag in re.findall(r"<input[^>]*>", html):
                if 'name="perm"' in tag and ('type="hidden"' in tag or " checked" in tag):
                    out.append(re.search(r'value="([^"]*)"', tag).group(1))
        return out

    def test_saving_keeps_both_own_grants(self):
        from django.urls import reverse

        rows = _perm_rows(self.record.requested_permissions, {},
                          on=lambda p: p in (self.record.granted_permissions or ()))
        self.assertEqual(sum(1 for r in rows if r.get("info")), 1)  # one visual row
        sent = self.posted(rows)
        self.assertEqual(sorted(p for p in sent if p in self.OWN), sorted(self.OWN))
        self.client.post(reverse("hub_settings_app_permissions", args=["conn_x"]), {"perm": sent})
        self.record.refresh_from_db()
        self.assertEqual(sorted(self.record.granted_permissions), sorted([*self.OWN, READ]))

    def test_an_own_grant_that_is_off_stays_off(self):
        rows = _perm_rows(self.OWN, {}, on=lambda p: p == "appliances.report")
        self.assertEqual(self.posted(rows), ["appliances.report"])


class ThirdPartyMarkerTests(TestCase):
    """Stefan's ruling (replacing r1 H2): a third-party app with the grant may command, and its Control
    appliances row says it is third-party (UX: real text, the info icon, never the publisher's name).
    Never on the See, history or own rows; the switch and its default don't change."""

    OWN = ["appliances.report", "appliances.register"]

    def test_only_the_control_row_is_marked_and_only_for_a_third_party_app(self):
        perms = [READ, HISTORY, CONTROL, ALL, *self.OWN]
        plain = _perm_rows(perms, {})
        marked = _perm_rows(perms, {}, third_party=True)
        self.assertEqual({r["title"]: r.get("third_party") for r in marked}, {
            "See appliances": None, "See appliance history": None, "Control appliances": THIRD_PARTY,
            "Its own appliances": None})
        self.assertEqual(THIRD_PARTY, "Third-party app, not one of the hub's own.")
        self.assertFalse(any(r.get("third_party") for r in plain))
        self.assertEqual([(r["on"], r.get("grantable", True)) for r in plain],
                         [(r["on"], r.get("grantable", True)) for r in marked])  # information only

    def test_the_row_renders_the_marker_last_with_the_info_icon(self):
        from django.template.loader import render_to_string

        (row,) = _perm_rows([CONTROL], {}, third_party=True)
        html = render_to_string("hub_settings/_perm_read.html", {"p": row})
        self.assertRegex(html, r'Allow control in Settings → Connectors\.</small><small class="ap-3p">'
                               r'<i class="fa-solid fa-circle-info" aria-hidden="true"></i>'
                               r"<span>Third-party app, not one of the hub&#x27;s own\.</span></small>$")
        (first,) = _perm_rows([CONTROL], {})
        self.assertNotIn("ap-3p", render_to_string("hub_settings/_perm_read.html", {"p": first}))

    def test_the_manage_summary(self):
        self.assertEqual(_short([READ, CONTROL], third_party=True),
                         "See appliances · Control appliances · Third-party app")
        self.assertEqual(_short([READ, CONTROL]), "See appliances · Control appliances")
        self.assertEqual(_short([READ, HISTORY], third_party=True), "See appliances · See appliance history")
        self.assertEqual(_short(self.OWN, third_party=True), "Its own appliances")

    def test_who_counts_as_third_party(self):
        from django.conf import settings

        from appliances.tests.test_control import IMAGE
        from broker import catalog
        from broker.models import AppInstall
        from broker.tests.base import make_install, manifest, reset_broker

        reset_broker()
        self.addCleanup(reset_broker)
        mine = settings.FIRST_PARTY_PUBLISHERS[0]

        def entry(publisher):
            e = catalog.Admitted({"version": "1.0.0"})
            e.publisher = publisher
            return e

        self.assertFalse(_third_party(entry=entry(mine)))
        for other in ("acme", ""):
            self.assertTrue(_third_party(entry=entry(other)), other)
        self.assertTrue(_third_party(entry={"version": "1.0.0"}))  # no publisher known: not verified
        first = dict(runtime=AppInstall.CONTAINER, manifest_image=IMAGE, admitted_image=IMAGE, publisher=mine)
        self.assertFalse(_third_party(record=make_install("fp", manifest=manifest(id="fp"), **first)))
        for name, change in (("acme", dict(publisher="acme")), ("none", dict(publisher="")),
                             ("unverified", dict(manifest_image="ghcr.io/acme/x@sha256:" + "d" * 64)),
                             ("external", dict(runtime=AppInstall.EXTERNAL))):
            with self.subTest(name):
                self.assertTrue(_third_party(record=make_install(f"tp_{name}", manifest=manifest(id=f"tp_{name}"),
                                                                 **{**first, **change})))


class WhoTests(SimpleTestCase):
    def cmd(self, cls=ADMIN, label="Stefan", app_name="", install_id=None):
        return SimpleNamespace(principal_class=cls, label=label, app_name=app_name, install_id=install_id)

    def test_the_who_column(self):
        cases = [
            (self.cmd(), "Stefan"),
            (self.cmd(label=""), "Someone"),
            (self.cmd(GUEST, label="Guest name"), "Guest"),
            (self.cmd(HUB, label=""), "Schedule"),
            (self.cmd(app_name="Lodge Board", install_id=7), "Stefan via Lodge Board"),
            (self.cmd(GUEST, label="x", app_name="Lodge Board", install_id=7), "Guest via Lodge Board"),
            (self.cmd(label="", app_name="Lodge Board", install_id=7), "Someone via Lodge Board"),
        ]
        for cmd, want in cases:
            with self.subTest(want):
                self.assertEqual(ui._who(cmd), want)
