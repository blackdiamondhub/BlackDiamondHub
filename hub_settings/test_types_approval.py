"""Settings -> Apps -> <app> -> Manage: "Appliance types it adds", and ``app_install --approve`` (M5 H2).

Classes of bug:
- an install left HELD by its appliance types with no admin path that clears it. For every authority
  change admission can hold a build for, both admin paths (the Manage page's Approve changes and
  ``app_install --approve``) admit it; a guard keeps that list in step with the code producing the
  strings, another with admission's kinds of "no". What no approval clears is shown, with no Approve.
- an approval that isn't what the admin saw. Every approval binds to one snapshot (image digest,
  publisher, exact (contract, schema digest) pairs, the changes shown); a manifest or image replaced
  at any point before the write approves nothing, and admission after it admits only that image.
- ids, digests or hashes on screen. The card's rendered text never has one, for every case.
"""
import ast
import inspect
import io
import re
import textwrap
from html import unescape
from unittest import mock

from bdh_sdk import appliance_contracts as contracts
from bdh_sdk.appliance_contracts import NUM, ControlDef, Extension, SensorDef
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from appliances import approval, bindings, registry
from appliances.models import ContractApproval
from appliances.tests.base import supervisor_runs_admitted
from appliances.tests.test_m5_registry import DIGEST_A, DIGEST_B, DIGEST_C, EXT_ID, FEEDER, ext, feeder_manifest
from broker import catalog, services
from broker.models import AppInstall, AuditEntry
from broker.tests.base import make_install

FIELDS = {"petkit_x": {"type": "int", "min": 0, "max": 5}}


def ctl_light(**kw):
    d = {"type": "bool", "kind": "state", "label": "Light", "confirm": "screen", "alert_external": True,
         "rate": {"guest": "1/min", "cap": "2/min", "min_interval_s": 60}, "observe": None}
    d.update(kw)
    return ControlDef.from_dict(d)


def ctl(**kw):
    return ControlDef.from_dict({"observe": None, **kw})


def old_controls():
    return {
        "petkit_light": ctl_light(),
        "petkit_level": ctl(type="int", kind="state", label="Level", min=0, max=10, step=1),
        "petkit_mode": ctl(type="enum", kind="state", label="Mode", values=["a", "b"]),
        "petkit_plan": ctl(type="object", kind="action", label="Plan", fields=FIELDS),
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


# (name, build B's manifest, the authority change it is held for, (title, plain line) the card shows)
CASES = (
    ("new_control", lambda: m(feeder_ext(petkit_extra=ctl(type="bool", kind="action", label="Extra"))),
     "new control petkit_extra", ("Extra", "New control · Admins only")),
    ("range_widened", lambda: m(feeder_ext(petkit_level=ctl(type="int", kind="state", label="Level", min=0, max=20,
                                                            step=1))),
     "petkit_level: range widened", ("Level", "Range 0–20 (was 0–10)")),
    ("range_narrowed", lambda: m(feeder_ext(petkit_level=ctl(type="int", kind="state", label="Level", min=0, max=5,
                                                             step=1))),
     "petkit_level: range narrowed", ("Level", "Range 0–5 (was 0–10)")),
    ("more_values", lambda: m(feeder_ext(petkit_mode=ctl(type="enum", kind="state", label="Mode",
                                                         values=["a", "b", "c"]))),
     "petkit_mode: more values", ("Mode", "Choices a, b, c (was a, b)")),
    ("guests_allowed", lambda: m(feeder_ext(petkit_light=ctl_light(guest=True))), "petkit_light: guests allowed",
     ("Light", "Guests can use it (was admins only)")),
    ("confirm_removed", lambda: m(feeder_ext(petkit_light=ctl_light(confirm=None))),
     "petkit_light: screen confirmation removed", ("Light", "No confirm step (was confirm first)")),
    ("rate_loosened", lambda: m(feeder_ext(petkit_light=ctl_light(
        rate={"guest": "10/min", "cap": "2/min", "min_interval_s": 60}))), "petkit_light: rate guest loosened",
     ("Light", "Guests: up to 10 a minute (was 1)")),
    ("cooldown_shortened", lambda: m(feeder_ext(petkit_light=ctl_light(
        rate={"guest": "1/min", "cap": "2/min", "min_interval_s": 5}))), "petkit_light: cooldown shortened",
     ("Light", "Can repeat after 5 s (was after 1 min)")),
    ("alert_removed", lambda: m(feeder_ext(petkit_light=ctl_light(alert_external=False))),
     "petkit_light: external-change alert removed", ("Light", "No alert when it's changed outside the hub (was an alert)")),
    ("fields_changed", lambda: m(feeder_ext(petkit_plan=ctl(
        type="object", kind="action", label="Plan", fields={**FIELDS, "petkit_y": {"type": "bool"}}))),
     "petkit_plan: fields changed", ("Plan", "Takes 2 settings (was 1)")),
    ("sensitivity_lowered", lambda: m(feeder_ext(sensitivity="normal")), "sensitivity lowered",
     ("Privacy", "Not marked private (was private)")),
    ("cap_loosened", lambda: m(feeder_ext(cap="10/d")), "appliance cap loosened",
     ("Limit per appliance", "Up to 10 a day (was 1)")),
    ("dropped", lambda: m(None), f"dropped: follows {FEEDER}",
     ("PetKit feeder", "Removed · its appliances go back to Pet feeder")),
    ("no_contract", lambda: m(lights_ext()), "no contract",
     ("PetKit feeder", "No limits on what it can do (was PetKit feeder rules)")),
)

INTRO = ("This build of PetKit changes how it can control appliances. Until you approve, PetKit keeps only "
         "what you approved before.")

# Never on screen: ids (the contract's, every control's), digests and hashes.
_IDS = [EXT_ID, "petkit.", "pet_feeder", "lights/1", "petkit_", "sha256", "@"]
_HEX = re.compile(r"[0-9a-f]{8,}")


def leaks(text):
    """What in ``text`` (the card as rendered, tags stripped) is an id, digest or hash."""
    return [i for i in _IDS if i in text] + _HEX.findall(text)


def card_html(html):
    got = re.search(r'<section class="hst-card[^"]*" id="types">(.*?)</section>', html, re.S)
    return got.group(1) if got else ""


def card_text(html):
    body = re.sub(r"<input[^>]*>", "", card_html(html))  # the form's hidden token isn't on screen
    return unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body)))


def jump_text(html):
    got = re.search(r'<a [^>]*id="ap-types-jump"[^>]*>(.*?)</a>', html, re.S)
    return re.sub(r"<[^>]+>", "", got.group(1)) if got else ""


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
            manifest_image=DIGEST_A, publisher="blackdiamondhub", admitted_image=DIGEST_A, version="0.3.0b1")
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

    def run_b(self, manifest, image=DIGEST_B):
        if manifest["extensions"] and manifest["extensions"][0]["contract"]["extends"] == "lights/1":
            d = registry.declared("petkit", manifest)[0]
            registry._approve_pair("petkit", DIGEST_C, d, None)  # that schema was approved for another build
        AppInstall.objects.filter(pk=self.install.pk).update(manifest_image=image, manifest=manifest)
        self.assertEqual(bindings.admit_running(self.row()), bindings.HELD)

    def row(self):
        return AppInstall.objects.get(pk=self.install.pk)

    def snap(self):
        return approval.snapshot(self.row())

    def page(self):
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("hub_settings_app_manage", args=["petkit"]))
        self.assertEqual(resp.status_code, 200)
        return resp

    def approve_post(self, seen=None):
        if seen is None:
            seen = self.page().context["types"]["token"]
        return self.client.post(reverse("hub_settings_app_approve_types", args=["petkit"]), {"seen": seen})

    def cli(self, installed=None):
        out = io.StringIO()
        with mock.patch.object(services, "install", side_effect=installed or (lambda *a, **k: self.row())), \
                mock.patch.object(AppInstall, "manifest_current", new_callable=mock.PropertyMock,
                                  return_value=True):
            call_command("app_install", "petkit", "--approve", stdout=out)
        return out.getvalue()

    def assert_no_leaks(self, html):
        self.assertEqual(leaks(card_text(html)), [], card_text(html))
        self.assertEqual(leaks(jump_text(html)), [])


class EveryHoldHasAnAdminPathTests(HoldFixture):
    """Generated below: for each case, held for that change, shown in plain words, then admitted by the
    page / by the CLI."""

    def check_held_for(self, expect):
        snap = self.snap()
        self.assertTrue(snap.pending)
        self.assertEqual(snap.refused, "")
        self.assertIn(expect, [ch for _, changes in snap.review for ch in changes])
        return snap

    def admitted(self):
        row = self.row()
        return row.admitted_image == DIGEST_B and not approval.snapshot(row).held


def _page_test(manifest, expect, shown):
    def test(self):
        self.run_b(manifest())
        self.check_held_for(expect)
        html = self.page().content.decode()
        text = card_text(html)
        title, line = shown
        self.assertIn(f"{title} {line}", text)
        self.assertNotIn("Details can't be shown here.", text)  # never the unknown-change fallback
        self.assertIn(INTRO, text)
        self.assertIn('id="ap-types-approve"', html)
        self.assertIn("Approve changes", text)
        self.assertIn("v0.3.0b1", text)
        self.assert_no_leaks(html)
        resp = self.approve_post()
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(self.admitted())
        audit = AuditEntry.objects.filter(op="apps.approve_types").get()
        self.assertIn(expect, audit.detail)
        self.assertIn("stefan", audit.detail)
        after = self.page().content.decode()
        self.assertIn("Approved. PetKit can use its new controls.", after)
        self.assert_no_leaks(after)
    return test


def _cli_test(manifest, expect, shown):
    def test(self):
        self.run_b(manifest())
        self.check_held_for(expect)
        out = self.cli()
        self.assertIn(f"approved {EXT_ID}", out)
        self.assertIn(expect, out)
        self.assertIn("appliance types: admitted", out)
        self.assertTrue(self.admitted())
    return test


for _name, _manifest, _expect, _shown in CASES:
    setattr(EveryHoldHasAnAdminPathTests, f"test_{_name}_manage_page_admits",
            _page_test(_manifest, _expect, _shown))
    setattr(EveryHoldHasAnAdminPathTests, f"test_{_name}_app_install_approve_admits",
            _cli_test(_manifest, _expect, _shown))


class ApprovalNegativeTests(HoldFixture):
    def setUp(self):
        super().setUp()
        self.run_b(m(feeder_ext(petkit_light=ctl_light(guest=True))))
        self.approvals = ContractApproval.objects.count()

    def still_held(self):
        self.assertEqual(self.row().admitted_image, DIGEST_A)
        self.assertTrue(self.snap().pending)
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

    def test_a_post_without_the_csrf_token_is_refused_and_approves_nothing(self):
        seen = self.page().context["types"]["token"]
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.admin)
        resp = strict.post(reverse("hub_settings_app_approve_types", args=["petkit"]), {"seen": seen})
        self.assertEqual(resp.status_code, 403)
        self.still_held()

    def test_get_is_refused(self):
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("hub_settings_app_approve_types", args=["petkit"]))
        self.assertEqual(resp.status_code, 405)
        self.still_held()

    def test_another_build_since_the_page_loaded_isnt_approved(self):
        seen = self.page().context["types"]["token"]
        self.run_b(m(feeder_ext(petkit_light=ctl_light(guest=True), petkit_more=ctl(type="bool", kind="action",
                                                                                      label="More"))))
        self.approve_post(seen=seen)
        self.still_held()
        self.assertEqual(approval.approve(self.row(), self.admin, seen="")[1], approval.CHANGED)
        self.still_held()

    def test_negative_control_without_the_write_the_post_leaves_it_held(self):
        """The admitted assertions come from registry.approve_exact: with it a no-op, nothing admits."""
        with mock.patch.object(registry, "approve_exact"):
            self.approve_post()
        self.assertEqual(self.row().admitted_image, DIGEST_A)

    def test_negative_control_the_cli_without_approve_approves_nothing(self):
        with mock.patch.object(services, "install", return_value=self.row()):
            call_command("app_install", "petkit", stdout=io.StringIO())
        self.still_held()


class SnapshotBindingTests(HoldFixture):
    """An approval is exactly the snapshot the admin saw: image digest, publisher, the (contract, schema
    digest) pairs and the changes shown. Same-image replacements included (the reviewer's reproduction)."""

    def light(self, guest_rate):
        return m(feeder_ext(petkit_light=ctl_light(rate={"guest": guest_rate, "cap": "2/min",
                                                         "min_interval_s": 60})))

    def digest_of(self, manifest):
        return manifest["extensions"][0]["schema_digest"]

    def approved(self, manifest):
        return ContractApproval.objects.filter(image_digest=DIGEST_B.rpartition("@")[2],
                                               schema_digest=self.digest_of(manifest)).exists()

    def test_two_changes_with_the_same_words_but_other_schemas_have_other_tokens(self):
        five, fifty = self.light("5/min"), self.light("50/min")
        self.run_b(five)
        shown = self.page()
        seen, text_5 = shown.context["types"]["token"], card_text(shown.content.decode())
        review_5 = self.snap().review
        AppInstall.objects.filter(pk=self.install.pk).update(manifest=fifty)  # same image, replaced manifest
        self.assertEqual(self.snap().review, review_5)  # admission's words are identical...
        self.assertNotEqual(self.snap().token, seen)  # ...the snapshot isn't
        self.assertIn("Guests: up to 5 a minute (was 1)", text_5)
        self.assertIn("Guests: up to 50 a minute (was 1)", card_text(self.page().content.decode()))
        self.approve_post(seen=seen)
        self.assertFalse(self.approved(five))
        self.assertFalse(self.approved(fifty))
        self.assertEqual(self.row().admitted_image, DIGEST_A)

    def test_a_manifest_replaced_between_validation_and_the_locked_check_approves_nothing(self):
        five, fifty = self.light("5/min"), self.light("50/min")
        self.run_b(five)
        seen = self.page().context["types"]["token"]
        real = approval._locked_row

        def swap_then_lock(pk):  # mid-request: after the page and the request's first read, before the lock
            AppInstall.objects.filter(pk=pk).update(manifest=fifty)
            return real(pk)

        with mock.patch.object(approval, "_locked_row", side_effect=swap_then_lock):
            _, outcome = approval.approve(self.row(), self.admin, seen=seen)
        self.assertEqual(outcome, approval.CHANGED)
        self.assertFalse(self.approved(five))
        self.assertFalse(self.approved(fifty))
        self.assertEqual(self.row().admitted_image, DIGEST_A)

    def test_a_manifest_replaced_during_the_write_gets_only_the_shown_pairs_and_isnt_admitted(self):
        five, fifty = self.light("5/min"), self.light("50/min")
        self.run_b(five)
        seen = self.page().context["types"]["token"]
        real = registry.approve_exact

        def swap_then_write(app_id, image, writes, by):
            AppInstall.objects.filter(pk=self.install.pk).update(manifest=fifty)
            return real(app_id, image, writes, by)

        with mock.patch.object(registry, "approve_exact", side_effect=swap_then_write):
            _, outcome = approval.approve(self.row(), self.admin, seen=seen)
        # M5 H2 §2.3: approvals commit only with the admission they belong to. The replacement still
        # needs its own approval, and what the admin saw rolls back with the admission that didn't happen.
        self.assertFalse(self.approved(five))
        self.assertFalse(self.approved(fifty))  # never re-derived from the current manifest
        self.assertEqual(outcome, bindings.HELD)
        self.assertEqual(self.row().admitted_image, DIGEST_A)

    def test_negative_control_with_a_token_blind_to_the_schema_the_replacement_would_be_approved(self):
        """The refusals above come from the token covering the exact pairs: make it match whatever runs
        (as round 1's summary-text token did for identical words) and the replaced schema is approved."""
        five, fifty = self.light("5/min"), self.light("50/min")
        self.run_b(five)
        seen = self.page().context["types"]["token"]
        AppInstall.objects.filter(pk=self.install.pk).update(manifest=fifty)
        with mock.patch.object(approval.Snapshot, "token", new_callable=mock.PropertyMock, return_value=seen):
            approval.approve(self.row(), self.admin, seen=seen)
        self.assertTrue(self.approved(fifty))

    def test_an_image_swapped_before_admission_admits_nothing(self):
        five = self.light("5/min")
        self.run_b(five)
        seen = self.page().context["types"]["token"]
        real = registry.approve_exact

        def write_then_swap(app_id, image, writes, by):
            real(app_id, image, writes, by)
            AppInstall.objects.filter(pk=self.install.pk).update(manifest_image=DIGEST_C)

        with mock.patch.object(registry, "approve_exact", side_effect=write_then_swap):
            _, outcome = approval.approve(self.row(), self.admin, seen=seen)
        self.assertEqual(outcome, bindings.MISMATCH)
        self.assertEqual(self.row().admitted_image, DIGEST_A)

    def test_admit_running_admits_only_the_expected_image(self):
        self.run_b(self.light("5/min"))
        registry.approve_exact("petkit", DIGEST_B, self.snap().writes, None)
        self.assertEqual(bindings.admit_running(self.row(), expect_image=DIGEST_C), bindings.MISMATCH)
        self.assertEqual(self.row().admitted_image, DIGEST_A)
        self.assertEqual(bindings.admit_running(self.row(), expect_image=DIGEST_B), "admitted")
        self.assertEqual(self.row().admitted_image, DIGEST_B)

    def test_the_cli_approves_only_the_build_it_installed(self):
        """An update lands between app_install's install and its approval: nothing is approved."""
        five = self.light("5/min")
        self.run_b(five)

        def installed(*a, **k):
            result = self.row()  # what this install put in place: build B
            AppInstall.objects.filter(pk=self.install.pk).update(manifest_image=DIGEST_C)  # then an update
            return result

        before = ContractApproval.objects.count()
        with self.assertRaisesRegex(CommandError, "another build than the one installed"):
            self.cli(installed)
        self.assertEqual(ContractApproval.objects.count(), before)
        self.assertEqual(self.row().admitted_image, DIGEST_A)


class RefusedBuildTests(HoldFixture):
    """What no approval can clear (a new build is needed): shown in plain words, with no Approve and no
    Review link; both paths refuse."""

    REFUSALS = (
        ("non_additive", lambda: m(feeder_ext(petkit_level=ctl(type="bool", kind="state", label="Level"))),
         "not an additive change"),
        ("malformed", lambda: feeder_manifest(extensions=[ext(OLD, digest="0" * 64)]), "digest doesn't match"),
    )

    def test_each_refusal_is_shown_without_approve_and_neither_path_admits(self):
        for name, manifest, reason in self.REFUSALS:
            with self.subTest(name):
                AppInstall.objects.filter(pk=self.install.pk).update(manifest_image=DIGEST_B, manifest=manifest())
                snap = self.snap()
                self.assertIn(reason, snap.refused)  # logged, not shown
                self.assertFalse(snap.pending)
                html = self.page().content.decode()
                text = card_text(html)
                self.assertIn("This build can't be approved. It changes PetKit feeder in a way the hub can't "
                              "accept as an update. A new build of PetKit is needed. PetKit keeps working as "
                              "before.", text)
                self.assertNotIn(reason, text)
                self.assertNotIn('id="ap-types-approve"', html)
                self.assertNotIn('id="ap-types-jump"', html)
                self.assert_no_leaks(html)
                before = ContractApproval.objects.count()
                self.approve_post(seen=snap.token)
                with self.assertRaisesRegex(CommandError, "can't be approved"):
                    self.cli()
                self.assertEqual(ContractApproval.objects.count(), before)
                self.assertEqual(self.row().admitted_image, DIGEST_A)


class LongListTests(HoldFixture):
    """Gemstone 0.3.0b1's hold names 8 new controls; every one is listed by title, guests first, counted."""

    NAMES = ("play", "undo", "keep_on", "preview", "tonight", "autopilot", "timer_edit", "dark_tonight", "scene")
    GUEST = ("play", "keep_on")

    def test_nine_new_controls_are_all_listed_and_one_approve_admits(self):
        extra = {f"petkit_{n}": ctl(type="bool", kind="action", label=n.replace("_", " ").capitalize(),
                                    guest=n in self.GUEST) for n in self.NAMES}
        self.run_b(m(feeder_ext(**extra)))
        html = self.page().content.decode()
        text = card_text(html)
        self.assertIn("9 new controls · 2 guests can use", text)
        self.assertEqual(html.count('class="hst-row ap-perm ap-change"'), len(self.NAMES))
        self.assertIn("Play New control · Guests can use it", text)
        self.assertIn("Undo New control · Admins only", text)
        self.assertEqual(html.count("fa-circle-plus ap-g"), 2)
        self.assertEqual(html.count("fa-circle-plus ap-a"), 7)
        self.assertNotIn("fa-triangle-exclamation", card_html(html))
        rows = [r.title for i in self.snap().items for r in i.rows]
        self.assertEqual(rows[:2], ["Play", "Keep on"])  # guest-usable first
        self.assertEqual(jump_text(html).strip(), "Review changes")
        self.assert_no_leaks(html)
        r = self.approve_post()
        self.assertEqual(r["Location"], reverse("hub_settings_app_manage", args=["petkit"]))
        self.assertEqual(self.row().admitted_image, DIGEST_B)
        after = self.page().content.decode()
        self.assertIn("Approved. PetKit can use its new controls.", after)
        self.assertNotIn('id="ap-types-approve"', after)
        self.assertIn("Appliance types it adds", after)

    def test_a_control_with_no_title_is_unnamed_never_its_id(self):
        self.run_b(m(feeder_ext(petkit_secret=ctl(type="bool", kind="action"))))
        with self.assertLogs("appliances.approval", "WARNING") as logs:
            html = self.page().content.decode()
        self.assertIn("Unnamed control New control · Admins only", card_text(html))
        self.assertTrue(any("petkit_secret" in line for line in logs.output))
        self.assert_no_leaks(html)


class NothingHeldTests(HoldFixture):
    def test_an_admitted_build_lists_its_types_with_no_approve(self):
        html = self.page().content.decode()
        text = card_text(html)
        self.assertIn("PetKit feeder Adds to Pet feeder", text)
        self.assertNotIn('id="ap-types-approve"', html)
        self.assertNotIn('id="ap-types-jump"', html)
        self.assert_no_leaks(html)

    def test_an_app_that_adds_none_has_no_card(self):
        AppInstall.objects.filter(pk=self.install.pk).update(manifest=m(None))
        with mock.patch.object(registry, "bound_changes", return_value=[]):
            self.assertNotIn("Appliance types it adds", self.page().content.decode())


class NoIdsOnScreenTests(SimpleTestCase):
    def test_negative_control_the_leak_check_sees_ids_and_hashes(self):
        self.assertTrue(leaks("new control petkit_light"))
        self.assertTrue(leaks("Build …bbbbbbbbbbbb"))
        self.assertTrue(leaks("petkit.feeder/1 · adds to Pet feeder"))
        self.assertEqual(leaks("Light Guests: up to 10 a minute (was 1) v0.3.0b1"), [])



class OneRowPerControlTests(HoldFixture):
    """Every change to one control is one row: a line each, the most widening first; amber when any line
    widens guest access. The count line counts rows."""

    def test_a_control_with_several_changes_is_one_row_most_widening_first(self):
        self.run_b(m(feeder_ext(petkit_light=ctl_light(
            guest=True, confirm=None, rate={"guest": "3/min", "cap": "2/min", "min_interval_s": 60}))))
        html = self.page().content.decode()
        self.assertEqual(html.count('class="hst-row ap-perm ap-change"'), 1)
        self.assertIn("Light Guests can use it (was admins only) Guests: up to 3 a minute (was 1) "
                      "No confirm step (was confirm first)", card_text(html))
        self.assertIn("fa-circle-arrow-up ap-g", card_html(html))
        self.assertIn("1 changed control · 1 guest can use", card_text(html))
        self.assert_no_leaks(html)

    def test_an_admin_only_control_change_is_muted(self):
        self.run_b(m(feeder_ext(petkit_level=ctl(type="int", kind="state", label="Level", min=0, max=20, step=1))))
        html = card_html(self.page().content.decode())
        self.assertIn("fa-circle-arrow-up ap-a", html)
        self.assertNotIn("ap-g", html)

    def test_no_contract_is_amber(self):
        self.run_b(m(lights_ext()))
        self.assertIn("fa-circle-arrow-up ap-g", card_html(self.page().content.decode()))

    def test_a_dropped_type_is_amber(self):
        self.run_b(m(None))
        self.assertIn("fa-circle-arrow-up ap-g", card_html(self.page().content.decode()))


def _row(kind, guest=False, title="X"):
    return approval.Row(title, ["line"], guest, kind, guest, ["t"], (kind, title))


class WordingTests(SimpleTestCase):
    def count(self, *rows):
        return approval.Snapshot("petkit", DIGEST_B, "", "", [approval.Item("c", "T", "B", False, rows=list(rows))],
                                 [], []).summary

    def test_the_count_line_counts_rows_and_leaves_out_zero_parts(self):
        N, C, O = approval.NEW, approval.CHANGED_CONTROL, approval.OTHER
        self.assertEqual(self.count(_row(N)), "1 new control")
        self.assertEqual(self.count(_row(C, title="a"), _row(C, title="b")), "2 changed controls")
        self.assertEqual(self.count(_row(N, True), _row(C, title="a"), _row(C, title="b")),
                         "1 new control · 2 changed controls · 1 guest can use")
        self.assertEqual(self.count(*[_row(N, i < 3, str(i)) for i in range(8)]), "8 new controls · 3 guests can use")
        self.assertEqual(self.count(_row(N), _row(O)), "1 new control · 1 other change")
        self.assertEqual(self.count(_row(O, title="a"), _row(O, title="b")), "2 other changes")

    def test_the_new_strings(self):
        ctxs = [(None, None)]
        cases = {
            "sensitivity lowered": ("Privacy", "Not marked private (was private)", False),
            "no contract": ("PetKit feeder", "No limits on what it can do (was PetKit feeder rules)", True),
            "dropped: follows pet_feeder/1": ("PetKit feeder", "Removed · its appliances go back to Pet feeder",
                                              True),
        }
        for text, (title, line, amber) in cases.items():
            with self.subTest(text):
                r = approval.describe("petkit", text, ctxs, "PetKit feeder")
                self.assertEqual((r.title, r.lines, r.amber), (title, [line], amber))

    def test_an_unknown_change_says_so_and_never_shows_its_text(self):
        for text in ("telepathy granted", "petkit_light: telepathy granted"):
            with self.subTest(text), self.assertLogs("appliances.approval", "WARNING"):
                r = approval.describe("petkit", text, [(OLD, feeder_ext())], "PetKit feeder")
                self.assertEqual((r.title, r.lines), ("Other change", ["Details can't be shown here."]))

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
        """...and so a plain-words line the page tests check (never the "Changed" fallback)."""
        expects = [e for _, _, e, _ in CASES]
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
