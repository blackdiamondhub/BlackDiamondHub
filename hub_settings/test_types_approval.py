"""Settings -> Apps -> <app> -> Manage: "Appliance types it adds", and ``app_install --approve`` (M5 H2).

Class of bug: an install left HELD by its appliance types with no admin path that clears it
(``registry.approve`` had no caller). So, for every authority change admission can hold a build for,
both admin paths (the Manage page's Approve and ``app_install --approve``) admit it; a guard keeps that
list in step with the code that produces the strings, and another with admission's kinds of "no". What
no approval can clear (a malformed or non-additive declaration) is shown as such, with no Approve.
"""
import ast
import inspect
import io
import re
import textwrap
from unittest import mock

from bdh_sdk import appliance_contracts as contracts
from bdh_sdk.appliance_contracts import NUM, ControlDef, Extension, SensorDef
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from appliances import bindings, registry
from appliances.models import ContractApproval
from appliances.tests.base import supervisor_runs_admitted
from appliances.tests.test_m5_registry import DIGEST_A, DIGEST_B, DIGEST_C, EXT_ID, FEEDER, ext, feeder_manifest
from broker import catalog, services
from broker.models import AppInstall, AuditEntry
from broker.tests.base import make_install

FIELDS = {"petkit_x": {"type": "int", "min": 0, "max": 5}}


def ctl_light(**kw):
    d = dict(type="bool", kind="state", label="Light", confirm="screen", alert_external=True,
             rate={"guest": "1/min", "cap": "2/min", "min_interval_s": 60})
    d.update(kw)
    return ControlDef.from_dict(d)


def old_controls():
    return {
        "petkit_light": ctl_light(),
        "petkit_level": ControlDef.from_dict(dict(type="int", kind="state", label="Level", min=0, max=10, step=1)),
        "petkit_mode": ControlDef.from_dict(dict(type="enum", kind="state", label="Mode", values=["a", "b"])),
        "petkit_plan": ControlDef.from_dict(dict(type="object", kind="action", label="Plan", fields=FIELDS)),
    }


def feeder_ext(minor=1, sensitivity="sensitive", cap="1/d", extends=FEEDER, **changed):
    controls = old_controls()
    controls.update(changed)
    return Extension(EXT_ID, "PetKit feeder", extends=extends, owner="petkit", minor=minor,
                     sensitivity=sensitivity, rate={"appliance_cap": cap} if cap else {},
                     sensors={"petkit_desiccant_days": SensorDef(NUM)}, controls=controls)


OLD = feeder_ext(minor=0)


def m(e):
    return feeder_manifest(extensions=[e] if e is not None else [], types=None if e is not None else [FEEDER])


def lights_ext():
    """The same id on another base type: never additive, so admitted only once that schema was approved
    somewhere (then its bound appliances have no contract of theirs: "no contract")."""
    return Extension(EXT_ID, "PetKit feeder", extends="lights/1", owner="petkit", minor=1)


# (name, the build B's manifest, an authority change it must be held for)
CASES = (
    ("new_control", lambda: m(feeder_ext(petkit_extra=ControlDef(type="bool", kind="action"))),
     "new control petkit_extra"),
    ("range_widened", lambda: m(feeder_ext(petkit_level=ControlDef.from_dict(
        dict(type="int", kind="state", min=0, max=20, step=1)))), "petkit_level: range widened"),
    ("range_narrowed", lambda: m(feeder_ext(petkit_level=ControlDef.from_dict(
        dict(type="int", kind="state", min=0, max=5, step=1)))), "petkit_level: range narrowed"),
    ("more_values", lambda: m(feeder_ext(petkit_mode=ControlDef.from_dict(
        dict(type="enum", kind="state", values=["a", "b", "c"])))), "petkit_mode: more values"),
    ("guests_allowed", lambda: m(feeder_ext(petkit_light=ctl_light(guest=True))), "petkit_light: guests allowed"),
    ("confirm_removed", lambda: m(feeder_ext(petkit_light=ctl_light(confirm=None))),
     "petkit_light: screen confirmation removed"),
    ("rate_loosened", lambda: m(feeder_ext(petkit_light=ctl_light(
        rate={"guest": "10/min", "cap": "2/min", "min_interval_s": 60}))), "petkit_light: rate guest loosened"),
    ("cooldown_shortened", lambda: m(feeder_ext(petkit_light=ctl_light(
        rate={"guest": "1/min", "cap": "2/min", "min_interval_s": 5}))), "petkit_light: cooldown shortened"),
    ("alert_removed", lambda: m(feeder_ext(petkit_light=ctl_light(alert_external=False))),
     "petkit_light: external-change alert removed"),
    ("fields_changed", lambda: m(feeder_ext(petkit_plan=ControlDef.from_dict(dict(
        type="object", kind="action", fields={**FIELDS, "petkit_y": {"type": "bool"}})))),
     "petkit_plan: fields changed"),
    ("sensitivity_lowered", lambda: m(feeder_ext(sensitivity="normal")), "sensitivity lowered"),
    ("cap_loosened", lambda: m(feeder_ext(cap="10/d")), "appliance cap loosened"),
    ("dropped", lambda: m(None), f"dropped: follows {FEEDER}"),
    ("no_contract", lambda: m(lights_ext()), "no contract"),
)


class HoldFixture(TestCase):
    """A container connector admitted at build A (``OLD``) with a feeder bound to it; build B runs."""

    databases = {"default", "history"}

    def setUp(self):
        patcher = mock.patch("appliances.worker.nudge")
        patcher.start()
        self.addCleanup(patcher.stop)
        supervisor_runs_admitted(self, answer_mapping=False)
        m_a = m(OLD)
        registry.record("petkit", DIGEST_A, m_a)
        self.install = make_install(
            "petkit", manifest=m_a, runtime=AppInstall.CONTAINER, manifest_fetched_at=timezone.now(),
            manifest_image=DIGEST_A, publisher="blackdiamondhub", admitted_image=DIGEST_A)
        bindings.create_appliance("kitchen", self.install, FEEDER, "Kitchen", local_id="d1")
        entry = catalog.Admitted({"version": "0.3.0", "image": DIGEST_B})
        entry.publisher = "blackdiamondhub"
        patcher = mock.patch.object(catalog, "by_image", return_value=entry)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch("hub_settings.apps_views.ha_config.instances", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.admin = get_user_model().objects.create_user("stefan", is_staff=True)

    def run_b(self, manifest):
        if manifest["extensions"] and manifest["extensions"][0]["contract"]["extends"] == "lights/1":
            d = registry.declared("petkit", manifest)[0]
            registry._approve_pair("petkit", DIGEST_C, d, None)  # that schema was approved for another build
        AppInstall.objects.filter(pk=self.install.pk).update(manifest_image=DIGEST_B, manifest=manifest)
        self.assertEqual(bindings.admit_running(self.row()), bindings.HELD)

    def row(self):
        return AppInstall.objects.get(pk=self.install.pk)

    def page(self):
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("hub_settings_app_manage", args=["petkit"]))
        self.assertEqual(resp.status_code, 200)
        return resp

    def approve_post(self, seen=None):
        if seen is None:
            seen = self.page().context["types"]["token"]
        return self.client.post(reverse("hub_settings_app_approve_types", args=["petkit"]), {"seen": seen})

    def cli(self):
        out = io.StringIO()
        with mock.patch.object(services, "install", return_value=self.row()), \
                mock.patch.object(AppInstall, "manifest_current", new_callable=mock.PropertyMock,
                                  return_value=True):
            call_command("app_install", "petkit", "--approve", stdout=out)
        return out.getvalue()


class EveryHoldHasAnAdminPathTests(HoldFixture):
    """Generated below: for each case, held for that change, then admitted by the page / by the CLI."""

    def check_held_for(self, expect):
        hold = bindings.contract_hold(self.row())
        self.assertIsNotNone(hold)
        self.assertEqual(hold.refused, "")
        self.assertIn(expect, [ch for _, changes in hold.review for ch in changes])
        return hold

    def admitted(self):
        row = self.row()
        return row.admitted_image == DIGEST_B and bindings.contract_hold(row) is None


def _page_test(manifest, expect):
    def test(self):
        self.run_b(manifest())
        self.check_held_for(expect)
        page = self.page().content.decode()
        self.assertIn(expect, page)
        self.assertIn('id="ap-types-approve"', page)
        resp = self.approve_post()
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(self.admitted())
        audit = AuditEntry.objects.filter(op="apps.approve_types").get()
        self.assertIn(expect, audit.detail)
        self.assertIn("stefan", audit.detail)
    return test


def _cli_test(manifest, expect):
    def test(self):
        self.run_b(manifest())
        self.check_held_for(expect)
        out = self.cli()
        self.assertIn(f"approved {EXT_ID}", out)
        self.assertIn(expect, out)
        self.assertIn("appliance types: admitted", out)
        self.assertTrue(self.admitted())
    return test


for _name, _manifest, _expect in CASES:
    setattr(EveryHoldHasAnAdminPathTests, f"test_{_name}_manage_page_admits", _page_test(_manifest, _expect))
    setattr(EveryHoldHasAnAdminPathTests, f"test_{_name}_app_install_approve_admits", _cli_test(_manifest, _expect))


class ApprovalNegativeTests(HoldFixture):
    def setUp(self):
        super().setUp()
        self.run_b(m(feeder_ext(petkit_light=ctl_light(guest=True))))
        self.approvals = ContractApproval.objects.count()

    def still_held(self):
        self.assertEqual(self.row().admitted_image, DIGEST_A)
        self.assertIsNotNone(bindings.contract_hold(self.row()))
        self.assertEqual(ContractApproval.objects.count(), self.approvals)
        self.assertFalse(AuditEntry.objects.filter(op="apps.approve_types").exists())

    def test_a_signed_in_non_admin_gets_403_and_approves_nothing(self):
        seen = self.page().context["types"]["token"]
        guest = get_user_model().objects.create_user("guest")
        self.client.force_login(guest)
        resp = self.client.post(reverse("hub_settings_app_approve_types", args=["petkit"]), {"seen": seen})
        self.assertEqual(resp.status_code, 403)
        self.still_held()

    def test_a_signed_out_post_goes_to_sign_in_and_approves_nothing(self):
        seen = self.page().context["types"]["token"]
        self.client.logout()
        resp = self.client.post(reverse("hub_settings_app_approve_types", args=["petkit"]), {"seen": seen})
        self.assertEqual(resp.status_code, 302)
        self.still_held()

    def test_get_is_refused(self):
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("hub_settings_app_approve_types", args=["petkit"]))
        self.assertEqual(resp.status_code, 405)
        self.still_held()

    def test_what_changed_since_the_page_loaded_isnt_approved(self):
        seen = self.page().context["types"]["token"]
        self.run_b(m(feeder_ext(petkit_light=ctl_light(guest=True), petkit_more=ControlDef(type="bool", kind="action"))))
        resp = self.approve_post(seen=seen)
        self.assertEqual(resp.status_code, 302)
        self.still_held()
        self.assertEqual(bindings.approve_held(self.row(), self.admin, seen="")[1], bindings.CHANGED)
        self.still_held()

    def test_negative_control_without_the_approval_the_post_leaves_it_held(self):
        """The admitted assertions above come from registry.approve: with it a no-op, nothing admits."""
        with mock.patch.object(registry, "approve", return_value=[]):
            self.approve_post()
        self.assertEqual(self.row().admitted_image, DIGEST_A)

    def test_negative_control_the_cli_without_approve_approves_nothing(self):
        with mock.patch.object(services, "install", return_value=self.row()):
            call_command("app_install", "petkit", stdout=io.StringIO())
        self.still_held()


class RefusedBuildTests(HoldFixture):
    """What no approval can clear (a new build is needed): shown, with no Approve; both paths refuse."""

    REFUSALS = (
        ("non_additive", lambda: m(feeder_ext(petkit_level=ControlDef(type="bool", kind="state"))),
         "not an additive change"),
        ("malformed", lambda: feeder_manifest(extensions=[ext(OLD, digest="0" * 64)]), "digest doesn't match"),
    )

    def test_each_refusal_is_shown_without_approve_and_neither_path_admits(self):
        for name, manifest, reason in self.REFUSALS:
            with self.subTest(name):
                AppInstall.objects.filter(pk=self.install.pk).update(manifest_image=DIGEST_B, manifest=manifest())
                hold = bindings.contract_hold(self.row())
                self.assertIn(reason, hold.refused)
                self.assertEqual(hold.review, [])
                page = self.page().content.decode()
                self.assertIn('id="ap-types-refused"', page)
                self.assertNotIn('id="ap-types-approve"', page)
                before = ContractApproval.objects.count()
                self.approve_post(seen=bindings.hold_token(hold))
                with self.assertRaisesRegex(CommandError, "can't be approved"):
                    self.cli()
                self.assertEqual(ContractApproval.objects.count(), before)
                self.assertEqual(self.row().admitted_image, DIGEST_A)


class LongListTests(HoldFixture):
    """Gemstone 0.3.0b1's hold names 8 new controls; every one is listed, with what it is."""

    NAMES = ("play", "undo", "keep_on", "preview", "tonight", "autopilot", "timer_edit", "dark_tonight", "scene")

    def test_nine_new_controls_are_all_listed_and_one_approve_admits(self):
        extra = {f"petkit_{n}": ControlDef(type="bool", kind="action", label=n.replace("_", " ").title(),
                                           guest=n in ("play", "keep_on")) for n in self.NAMES}
        self.run_b(m(feeder_ext(**extra)))
        page = self.page().content.decode()
        for n in self.NAMES:
            self.assertIn(f"new control petkit_{n}", page)
        self.assertEqual(page.count('class="hst-row ap-perm ap-change"'), len(self.NAMES))
        self.assertIn("Play · guests can use it", page)
        self.assertIn("Undo · not for guests", page)
        r = self.approve_post()
        # Lands at the top of Manage (no #types jump), where the message renders above the card.
        self.assertEqual(r["Location"], reverse("hub_settings_app_manage", args=["petkit"]))
        self.assertEqual(self.row().admitted_image, DIGEST_B)
        after = self.page().content.decode()
        self.assertIn("Approved.", after)
        self.assertNotIn('id="ap-types-approve"', after)
        self.assertIn("Appliance types it adds", after)


class NothingHeldTests(HoldFixture):
    def test_an_admitted_build_lists_its_types_with_no_approve(self):
        page = self.page().content.decode()
        self.assertIn("Appliance types it adds", page)
        self.assertIn(EXT_ID, page)
        self.assertNotIn('id="ap-types-approve"', page)
        self.assertNotIn('id="ap-types-jump"', page)

    def test_an_app_that_adds_none_has_no_card(self):
        AppInstall.objects.filter(pk=self.install.pk).update(manifest=m(None))
        AppInstall.objects.filter(pk=self.install.pk).update(admitted_image=DIGEST_A)
        with mock.patch.object(registry, "bound_changes", return_value=[]):
            self.assertNotIn("Appliance types it adds", self.page().content.decode())


# -- guards: the cases above stay in step with the code ------------------------------------------------

def _change_templates(fn):
    """Each authority-change string ``fn`` can produce, as a regex (f-string holes match anything)."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    found = []

    def as_regex(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return re.escape(node.value)
        if isinstance(node, ast.JoinedStr):
            return "".join(re.escape(v.value) if isinstance(v, ast.Constant) else ".+" for v in node.values)
        return None

    for node in ast.walk(tree):
        cands = []
        if isinstance(node, ast.Call) and node.args and (
                (isinstance(node.func, ast.Attribute) and node.func.attr == "append")
                or (isinstance(node.func, ast.Name) and node.func.id == "add")):
            cands = [node.args[0]]
        elif isinstance(node, ast.List):
            cands = node.elts
        elif isinstance(node, ast.ListComp):
            cands = [node.elt]
        for c in cands:
            r = as_regex(c)
            if r is not None:
                found.append(r)
    return found


class GuardTests(SimpleTestCase):
    SOURCES = (contracts.authority_changes, registry.authority_changes, registry.effective_changes,
               registry.bound_changes)

    def test_every_change_string_the_code_can_produce_has_a_case(self):
        expects = [e for _, _, e in CASES]
        templates = [t for fn in self.SOURCES for t in _change_templates(fn)]
        self.assertGreaterEqual(len(templates), 14)
        missing = [t for t in templates if not any(re.fullmatch(t, e) for e in expects)]
        self.assertEqual(missing, [], "a hold reason with no admin-path case")

    def test_negative_control_the_scan_sees_a_new_string(self):
        def fake(old, new):
            out = []
            out.append(f"{new}: telepathy allowed")
            return out
        found = _change_templates(fake)
        self.assertEqual(len(found), 1)
        self.assertTrue(re.fullmatch(found[0], "x: telepathy allowed"))

    def test_admission_says_no_in_exactly_the_known_ways(self):
        """Three: a declaration that doesn't check out and a non-additive one (refused: a new build), and
        "needs approval" (cleared by an admin). A fourth would need its own admin path or refusal case."""
        tree = ast.parse(textwrap.dedent(inspect.getsource(registry.admission)))
        nos = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "Verdict"
               and n.args and isinstance(n.args[0], ast.Constant) and n.args[0].value is False]
        self.assertEqual(len(nos), 3)
