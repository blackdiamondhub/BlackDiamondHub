"""M5 H1 review round 1 (reviewer 4 HIGH + 5 MED, UX 2/3/4): one test class per class of bug, each with a
negative control showing the check is what refuses.

- HIGH 1 rates: any rolling-window limit that may let more through over some window waits for an admin;
  both appliance caps (base and extension) are enforced.
- HIGH 2 live lookup: an appliance's contract comes from its connector's admitted, approved image, never
  from the mutable registry row; a held image keeps the admitted build's schema; a rollback gives the old
  build's schema; no approved build gives the base.
- HIGH 3 Connect authorises the proposal and build the admin saw (the stamp), rechecked under the locks.
- HIGH 4 descriptors: accept, the lock-time recheck, the final checks and preflight all apply them;
  describe is fenced.
- MED 5 the per-install cap and Connect are atomic (PostgreSQL, real threads).
- MED 6 a connector-found appliance never changes connector by hand and never moves its local id.
- MED 7 a row an older hub inserted (approved_at NULL): readings show, no implicit grant, no incidents.
- MED 8 a narrowed numeric range is admitted only after an admin approves it.
- MED 9 preflight: only the build an attempt was claimed for takes its permit.
"""
import inspect
import re
import threading
import uuid
from unittest import mock

from bdh_sdk import appliance_contracts as contracts
from bdh_sdk import appliances as ap
from bdh_sdk.appliance_contracts import NUM, ControlDef, Extension, SensorDef
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from appliances import bindings, connector_ops, registry, rules
from appliances.control import access, common, pipeline, rate
from appliances.models import Appliance, ApplianceContract, ApplianceProposal, Command, CurrentValue, Incident
from broker import leases
from broker.models import AppInstall
from broker.tests.base import make_install

from .base import connector_install, supervisor_runs_admitted
from .test_m5_registry import (DIGEST_A, DIGEST_B, EXT_ID, FEEDER, SENSORS_ONLY, WITH_CONTROL, OpsBase, OpsMixin,
                               feeder_manifest)
from .test_m5_rollback_schema import OLD_INSERT


def feeder_ext(minor=1, rate_=None, controls=None, sensors=None):
    return Extension(EXT_ID, "PetKit feeder", extends=FEEDER, owner="petkit", minor=minor, rate=rate_ or {},
                     sensors=sensors if sensors is not None else {"petkit_desiccant_days": SensorDef(NUM)},
                     controls=controls or {})


def volume(lo, hi, **kw):
    return {"petkit_volume": ControlDef(type="int", kind="state", label="Volume", min=lo, max=hi, **kw, observe=None)}


# -- HIGH 1: rolling-window rates ------------------------------------------------------------------------

class LooserRateTests(SimpleTestCase):
    LOOSER = [("1/min", "60/h"), ("6/h", "7/h"), ("10/h", "1/min"), ("1/d", "1/h"), ("1/min", None),
              ("2/min", "3/min"), ("1/h", "2/h")]
    NOT_LOOSER = [("60/h", "1/min"), ("1/min", "1/min"), (None, "1/min"), (None, None), ("60/min", "1/s"),
                  ("60/h", "59/h"), ("24/d", "1/h")]

    def test_every_window_is_compared(self):
        for old, new in self.LOOSER:
            with self.subTest(old=old, new=new):
                self.assertTrue(registry.looser_rate(old, new))
        for old, new in self.NOT_LOOSER:
            with self.subTest(old=old, new=new):
                self.assertFalse(registry.looser_rate(old, new))

    def test_unparseable_counts_as_looser(self):
        self.assertTrue(registry.looser_rate("1/min", "lots"))

    def test_brute_force_agrees_with_a_simulation(self):
        """The formula against the definition: the most a limit lets through in a span equal to the
        other's window, sending as early as each window allows."""
        windows = {"s": 1, "min": 60, "h": 3600}

        def most(n, w, span):
            return n * -(-span // w)

        for n_old in (1, 2, 6, 60):
            for u_old, w_old in windows.items():
                for n_new in (1, 2, 6, 60):
                    for u_new, w_new in windows.items():
                        old, new = f"{n_old}/{u_old}", f"{n_new}/{u_new}"
                        # In the old window's span the new limit lets most() through; over a longer
                        # span (new window longer) it lets n_new through where old allowed n_old.
                        want = most(n_new, w_new, w_old) > n_old or (w_new > w_old and n_new > n_old)
                        with self.subTest(old=old, new=new):
                            self.assertEqual(registry.looser_rate(old, new), want)

    def test_each_rate_kind_is_checked(self):
        base_ctl = {"petkit_volume": ControlDef(type="int", kind="state", label="Volume", min=0, max=10,
                                                rate={"admin": "1/min", "guest": "1/min", "hub": "1/min",
                                                      "cap": "1/min"}, observe=None)}
        old = feeder_ext(controls=base_ctl, rate_={"appliance_cap": "1/min"})
        for where in ("admin", "guest", "hub", "cap"):
            change = f"rate {where}"
            with self.subTest(where):
                ctl = dict(base_ctl["petkit_volume"].rate, **{where: "60/h"})
                new = feeder_ext(minor=2, rate_={"appliance_cap": "1/min"},
                                 controls={"petkit_volume": ControlDef(type="int", kind="state", label="Volume",
                                                                       min=0, max=10, rate=ctl, observe=None)})
                self.assertIn(f"petkit_volume: {change} loosened", registry.authority_changes(old, new))
        new = feeder_ext(minor=2, rate_={"appliance_cap": "60/h"}, controls=base_ctl)
        self.assertIn("appliance cap loosened", registry.authority_changes(old, new))

    def test_negative_control_a_tighter_or_equal_rebuild_needs_nobody(self):
        ctl = volume(0, 10, rate={"admin": "1/min"})
        old = feeder_ext(controls=ctl, rate_={"appliance_cap": "60/h"})
        tighter = feeder_ext(minor=2, controls=volume(0, 10, rate={"admin": "1/h"}), rate_={"appliance_cap": "1/min"})
        self.assertEqual(registry.authority_changes(old, tighter), [])
        self.assertEqual(registry.authority_changes(old, feeder_ext(minor=2, controls=ctl,
                                                                    rate_={"appliance_cap": "60/h"})), [])

    def test_negative_control_the_sdk_list_alone_misses_the_window(self):
        """Why the hub has its own rule: the SDK compares per-second rates, and 60/h equals 1/min there."""
        old = feeder_ext(rate_={"appliance_cap": "1/min"})
        new = feeder_ext(minor=2, rate_={"appliance_cap": "60/h"})
        self.assertNotIn("appliance cap loosened", contracts.authority_changes(old, new))
        self.assertIn("appliance cap loosened", registry.authority_changes(old, new))


class LooserRateAdmissionTests(TestCase):
    def test_a_rebuild_from_1_per_min_to_60_per_h_waits_for_an_admin(self):
        m1 = feeder_manifest(extensions=[feeder_ext(rate_={"appliance_cap": "1/min"})])
        registry.approve("petkit", DIGEST_A, m1, None)
        registry.record("petkit", DIGEST_A, m1)
        m2 = feeder_manifest(extensions=[feeder_ext(minor=2, rate_={"appliance_cap": "60/h"})])
        v = registry.admission("petkit", DIGEST_B, m2)
        self.assertFalse(v.ok)
        self.assertEqual(v.review, [(EXT_ID, ["appliance cap loosened"])])
        registry.approve("petkit", DIGEST_B, m2, None)
        self.assertTrue(registry.admission("petkit", DIGEST_B, m2).ok)

    def test_negative_control_the_same_cap_is_automatic(self):
        m1 = feeder_manifest(extensions=[feeder_ext(rate_={"appliance_cap": "1/min"})])
        registry.approve("petkit", DIGEST_A, m1, None)
        registry.record("petkit", DIGEST_A, m1)
        m2 = feeder_manifest(extensions=[feeder_ext(minor=2, rate_={"appliance_cap": "1/min"},
                                                    sensors={"petkit_desiccant_days": SensorDef(NUM),
                                                             "petkit_bowl_g": SensorDef(NUM)})])
        self.assertTrue(registry.admission("petkit", DIGEST_B, m2).ok)


class BothAppliancesCapsTests(SimpleTestCase):
    """The SDK's merge keeps one appliance cap (the lower per-second rate); each window limits something
    the other doesn't, so the hub keeps and enforces both."""

    HEATER_EXT = Extension("rheemx.water_heater/1", "Heater", extends="water_heater/1", owner="rheemx",
                           rate={"appliance_cap": "1/min"})

    def test_the_merge_keeps_both(self):
        self.assertEqual(contracts.BASE["water_heater/1"].rate.get("appliance_cap"), "20/h")
        merged = registry._effective(self.HEATER_EXT)
        self.assertEqual(merged.rate["appliance_caps"], ["20/h", "1/min"])

    def test_rate_caps_checks_each(self):
        merged = registry._effective(self.HEATER_EXT)
        seen = []

        def cap(qs, limit, now, exclude):
            seen.append(limit)
            return limit != "1/min", now

        with mock.patch.object(rate, "_cap", side_effect=cap):
            ok, _until = rate.caps(1, "mode", None, merged, timezone.now())
        self.assertEqual(seen, ["20/h", "1/min"])
        self.assertFalse(ok)

    def test_negative_control_the_sdk_merge_alone_keeps_one(self):
        merged = contracts.effective(self.HEATER_EXT)
        self.assertNotIn("appliance_caps", merged.rate or {})
        seen = []
        with mock.patch.object(rate, "_cap", side_effect=lambda qs, limit, now, exclude: (seen.append(limit), (True, None))[1]):
            rate.caps(1, "mode", None, merged, timezone.now())
        self.assertEqual(len(seen), 1)


# -- MED 8: numeric narrowing ------------------------------------------------------------------------

class NarrowingTests(TestCase):
    def test_a_narrowed_range_waits_for_an_admin_then_is_admitted(self):
        m1 = feeder_manifest(extensions=[feeder_ext(controls=volume(0, 10))])
        registry.approve("petkit", DIGEST_A, m1, None)
        registry.record("petkit", DIGEST_A, m1)
        m2 = feeder_manifest(extensions=[feeder_ext(minor=2, controls=volume(2, 8))])
        v = registry.admission("petkit", DIGEST_B, m2)
        self.assertFalse(v.ok)
        self.assertEqual(v.review, [(EXT_ID, ["petkit_volume: range narrowed"])])
        registry.approve("petkit", DIGEST_B, m2, None)  # doesn't raise: not refused outright
        self.assertTrue(registry.admission("petkit", DIGEST_B, m2).ok)

    def test_negative_control_the_sdk_refuses_it_outright(self):
        old, new = feeder_ext(controls=volume(0, 10)), feeder_ext(minor=2, controls=volume(2, 8))
        self.assertFalse(contracts.is_additive(old, new))
        self.assertTrue(registry.additive(old, new))

    def test_other_non_additive_changes_are_still_refused(self):
        old = feeder_ext(controls=volume(0, 10))
        for new in (feeder_ext(minor=2, controls=volume(0, 10, step=2)),
                    feeder_ext(minor=2, controls={"petkit_volume": ControlDef(type="num", kind="state",
                                                                              label="Volume", min=0, max=10,
                                                                              observe=None)}),
                    feeder_ext(minor=2, controls={})):
            with self.subTest(new=new.controls):
                self.assertFalse(registry.additive(old, new))


# -- HIGH 2: the live lookup -------------------------------------------------------------------------

class LiveLookupTests(TestCase):
    """``registry.get(appliance)`` resolves through the active binding's install: its admitted image's
    approved schema. The stored row (``registry.stored``) is admission's history only."""

    databases = {"default", "history"}

    def setUp(self):
        patcher = mock.patch("appliances.worker.nudge")
        patcher.start()
        self.addCleanup(patcher.stop)
        supervisor_runs_admitted(self, answer_mapping=False)
        self.m_a = feeder_manifest(extensions=[SENSORS_ONLY])
        self.m_b = feeder_manifest(extensions=[WITH_CONTROL])
        registry.record("petkit", DIGEST_A, self.m_a)
        registry.approve("petkit", DIGEST_B, self.m_b, None)
        self.install = make_install(
            "petkit", manifest=self.m_a, runtime=AppInstall.CONTAINER, manifest_fetched_at=timezone.now(),
            manifest_image=DIGEST_A, publisher="blackdiamondhub", admitted_image=DIGEST_A)
        self.feeder = bindings.create_appliance("kitchen", self.install, FEEDER, "Kitchen", local_id="d1")

    def runs(self, manifest, image, admitted):
        AppInstall.objects.filter(pk=self.install.pk).update(manifest=manifest, manifest_image=image,
                                                             admitted_image=admitted)

    def controls(self):
        return set(registry.get(Appliance.objects.get(pk=self.feeder.pk)).controls)

    def test_admitted_a_follows_a(self):
        self.assertEqual(self.controls(), {"feed"})
        self.assertIn("petkit_desiccant_days", registry.sensors(Appliance.objects.get(pk=self.feeder.pk)))

    def test_the_registry_row_is_not_read(self):
        """Mutating or deleting the stored row changes nothing a live appliance follows."""
        registry.record("petkit", DIGEST_B, self.m_b)  # the row now holds B's schema (with petkit_light)
        self.assertEqual(self.controls(), {"feed"})
        ApplianceContract.objects.all().delete()
        self.assertEqual(self.controls(), {"feed"})
        self.assertIn("petkit_desiccant_days", registry.sensors(Appliance.objects.get(pk=self.feeder.pk)))

    def test_a_held_image_keeps_the_admitted_builds_schema_never_its_own(self):
        """Ruling: a held rebuild keeps the last approved authority (A's), never B's, never the base."""
        self.runs(self.m_b, DIGEST_B, DIGEST_A)  # B verified, still A admitted: held
        got = registry.get(Appliance.objects.get(pk=self.feeder.pk))
        self.assertEqual(got.id, EXT_ID)
        self.assertEqual(set(got.controls), {"feed"})
        self.assertNotIn("petkit_light", got.controls)
        self.assertIn("petkit_desiccant_days", got.sensors)

    def test_an_approved_rebuild_then_a_rollback(self):
        self.runs(self.m_b, DIGEST_B, DIGEST_B)
        self.assertEqual(self.controls(), {"feed", "petkit_light"})
        self.runs(self.m_a, DIGEST_A, DIGEST_A)
        self.assertEqual(self.controls(), {"feed"})

    def test_an_unapproved_pair_never_gives_its_schema(self):
        """The same image with a schema nobody approved for it (a manifest edited in place): the appliance
        follows what was approved for that image, never the edit."""
        self.runs(self.m_b, DIGEST_A, DIGEST_A)
        got = registry.get(Appliance.objects.get(pk=self.feeder.pk))
        self.assertNotIn("petkit_light", got.controls)
        self.assertEqual(set(got.controls), {"feed"})

    def test_no_approved_build_gets_the_base(self):
        from appliances.models import ContractApproval

        ContractApproval.objects.filter(image_digest=registry._image_key(DIGEST_A)).delete()
        self.assertEqual(registry.get(Appliance.objects.get(pk=self.feeder.pk)).id, FEEDER)
        self.runs(self.m_b, DIGEST_B, DIGEST_A)  # held, and still nothing approved for A: base
        self.assertEqual(registry.get(Appliance.objects.get(pk=self.feeder.pk)).id, FEEDER)

    def test_an_ended_binding_gets_the_base(self):
        from appliances.models import Binding

        Binding.objects.filter(appliance_id=self.feeder.pk).update(until=timezone.now())
        self.assertEqual(registry.get(Appliance.objects.get(pk=self.feeder.pk)).id, FEEDER)

    def test_negative_control_the_extension_is_really_followed(self):
        self.assertNotEqual(registry.get(Appliance.objects.get(pk=self.feeder.pk)).id, FEEDER)

    def test_only_admission_reads_the_stored_row(self):
        import appliances

        root = __import__("pathlib").Path(appliances.__file__).parent
        users = sorted(str(p.relative_to(root)) for p in root.rglob("*.py")
                       if "tests" not in p.parts and re.search(r"\bstored\(", p.read_text(encoding="utf-8"))
                       and p.name != "registry.py")
        self.assertEqual(users, ["approval.py"])
        # the approval card: describes admission's own review (the same prior it compared against), in snapshot()
        asrc = inspect.getsource(__import__("appliances.approval", fromlist=["x"]))
        acallers = {m.group(1) for m in re.finditer(r"def (\w+)\([^)]*\):(?:(?!\ndef ).)*?\bstored\(", asrc, re.S)}
        self.assertEqual(acallers, {"snapshot"})
        src = inspect.getsource(registry)
        callers = {m.group(1) for m in re.finditer(r"def (\w+)\([^)]*\):(?:(?!\ndef ).)*?\bstored\(", src, re.S)}
        self.assertEqual(callers - {"stored"}, {"admission", "approve"})  # both admission-time


# -- HIGH 3: Connect authorises what the admin saw -----------------------------------------------------

class ConnectStampTests(OpsBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)
        self.register(name="Kitchen feeder", identity={"model": "Fresh Element Mini"})
        self.p = ApplianceProposal.objects.get()

    def stamp(self):
        html = self.client.get(reverse("appliances_connectors")).content.decode()
        start = html.index(f'id="found-{self.p.pk}"')
        return re.search(r'name="stamp" value="([0-9a-f]*)"', html[start:]).group(1)

    def post(self, stamp):
        return self.client.post(reverse("appliances_found_connect", args=[self.p.pk]),
                                {"appliance_name": "Kitchen", "stamp": stamp})

    CHANGES = {
        "renamed": lambda t: t.register(name="Hall feeder", identity={"model": "Fresh Element Mini"}),
        "identity": lambda t: t.register(name="Kitchen feeder", identity={"model": "Other"}),
        "admitted image": lambda t: AppInstall.objects.filter(pk=t.install.pk).update(admitted_image=DIGEST_B),
        "verified image": lambda t: AppInstall.objects.filter(pk=t.install.pk).update(manifest_image=DIGEST_B),
        "reinstalled": lambda t: AppInstall.objects.filter(pk=t.install.pk).update(install_attempt=uuid.uuid4()),
    }

    def test_a_change_between_page_and_submit_connects_nothing(self):
        for what, change in self.CHANGES.items():
            with self.subTest(what):
                stamp = self.stamp()
                change(self)
                with mock.patch.object(bindings, "serves", return_value=True):
                    self.post(stamp)
                self.assertFalse(Appliance.objects.exists())
                html = self.client.get(reverse("appliances_connectors")).content.decode()
                self.assertIn("It changed since you opened this page.", html)

    def test_a_missing_or_forged_stamp_connects_nothing(self):
        for stamp in ("", "0" * 40):
            self.post(stamp)
            self.assertFalse(Appliance.objects.exists())

    def test_serves_is_checked_again_under_the_locks(self):
        stamp = self.stamp()
        with mock.patch.object(bindings, "serves", return_value=False):
            self.post(stamp)
        self.assertFalse(Appliance.objects.exists())

    def test_negative_control_the_stamp_the_page_rendered_connects(self):
        self.post(self.stamp())
        self.assertEqual(Appliance.objects.get().name, "Kitchen")

    def test_a_repeat_after_it_was_consumed_makes_nothing_more(self):
        """A second Connect that started after the first committed finds no proposal: nothing more is
        made (one that raced the first returns the same appliance: ConcurrentTests)."""
        stamp = connector_ops.connect_stamp(self.p, AppInstall.objects.get(pk=self.install.pk))
        connector_ops.connect(self.p.pk, self.admin, stamp=stamp)
        with self.assertRaises(connector_ops.ConnectError):
            connector_ops.connect(self.p.pk, self.admin, stamp=stamp)
        self.assertEqual(Appliance.objects.count(), 1)

    def test_a_connect_that_raced_returns_the_appliance_once_consumed(self):
        """The proposal consumed between the unlocked read and the locks: the appliance it became."""
        real = ApplianceProposal.objects.select_for_update
        stamp = connector_ops.connect_stamp(self.p, AppInstall.objects.get(pk=self.install.pk))
        first = connector_ops.connect(self.p.pk, self.admin, stamp=stamp)
        ApplianceProposal.objects.create(app_id="petkit", install_id=self.install.pk, local_id="d1", type=FEEDER,
                                         contract=EXT_ID, name="x", created=timezone.now(), updated=timezone.now())
        again = ApplianceProposal.objects.get()

        def gone():
            ApplianceProposal.objects.filter(pk=again.pk).delete()
            return real()

        with mock.patch.object(ApplianceProposal.objects, "select_for_update", side_effect=gone):
            self.assertEqual(connector_ops.connect(again.pk, self.admin).pk, first.pk)
        self.assertEqual(Appliance.objects.count(), 1)

    def test_the_proposal_revision_moves_only_on_a_change(self):
        before = ApplianceProposal.objects.get().updated
        self.register(name="Kitchen feeder", identity={"model": "Fresh Element Mini"})  # the same report
        self.assertEqual(ApplianceProposal.objects.get().updated, before)
        self.register(name="Hall feeder", identity={"model": "Fresh Element Mini"})
        self.assertNotEqual(ApplianceProposal.objects.get().updated, before)


# -- HIGH 4: descriptors -------------------------------------------------------------------------------

class ValueReasonTests(SimpleTestCase):
    def test_the_descriptor_narrows_the_range(self):
        base = contracts.BASE[FEEDER]
        self.assertEqual(pipeline.value_reason(base, "feed", 5, {"feed": {"max": 4}}), "invalid_value")
        self.assertEqual(pipeline.value_reason(base, "feed", 4, {"feed": {"max": 4}}), "")
        self.assertEqual(pipeline.value_reason(base, "feed", 5, None), "")  # negative control: no descriptor
        self.assertEqual(pipeline.value_reason(base, "feed", 11, None), "invalid_value")

    def test_a_descriptor_that_no_longer_fits_refuses_everything(self):
        base = contracts.BASE[FEEDER]
        self.assertEqual(pipeline.value_reason(base, "feed", 1, {"feed": {"max": 40}}), "invalid_value")
        self.assertEqual(pipeline.value_reason(None, "feed", 1, None), "unknown_control")

    def test_every_stage_that_may_lead_to_a_write_checks_it(self):
        from appliances.control import execute_path

        for fn in (pipeline._accept_locked, pipeline._checks, execute_path.execute_check):
            with self.subTest(fn.__name__):
                self.assertIn("value_reason(", inspect.getsource(fn))
        # the permit boundary runs the full execute check (which checks the value), never a subset
        self.assertIn("execute_path.execute_check(", inspect.getsource(connector_ops.preflight))
        self.assertIn("_descriptor(", inspect.getsource(pipeline.accept))
        self.assertIn("_checks(", inspect.getsource(pipeline.final_check))


class _Gate:
    """A broker gate whose ``before`` narrows the descriptor: what a describe between accept's first read
    and its lock would do."""

    def __init__(self, appliance, descriptor):
        self.appliance, self.descriptor, self.restarted = appliance, descriptor, False

    def before(self, appliance):
        Appliance.objects.filter(pk=self.appliance.pk).update(descriptor=self.descriptor)

    def credential(self, appliance, now):
        return ""

    def caller_id(self):
        return "test"

    def check(self, appliance, value, now):
        return ""

    def fields(self):
        return {}

    def recorded(self, appliance):
        return []


class DescriptorEnforcedTests(OpsBase):
    def setUp(self):
        super().setUp()
        self.register()
        self.feeder = self.connect()

    def describe(self, descriptor):
        return self.ok("appliances.describe", {"key": self.feeder.key, "descriptor": descriptor})

    def accept(self, value, gate=None):
        return pipeline.accept(Appliance.objects.get(pk=self.feeder.pk), "feed", value, user=self.admin,
                               gate=gate)

    def test_a_command_above_the_reported_max_is_refused_at_accept(self):
        self.describe({"feed": {"max": 4}})
        cmd = self.accept(5)
        self.assertEqual((cmd.state, cmd.reason), (common.REFUSED, "invalid_value"))

    def test_negative_control_within_the_max_is_not_invalid(self):
        self.describe({"feed": {"max": 4}})
        self.assertNotEqual(self.accept(4).reason, "invalid_value")
        Appliance.objects.filter(pk=self.feeder.pk).update(descriptor=None)
        self.assertNotEqual(self.accept(5).reason, "invalid_value")

    def test_a_narrowing_between_the_read_and_the_lock_is_caught_under_the_lock(self):
        cmd = self.accept(3, gate=_Gate(self.feeder, {"feed": {"max": 2}}))
        self.assertEqual((cmd.state, cmd.reason), (common.REFUSED, "invalid_value"))

    def test_describe_is_fenced_by_the_captured_ticket(self):
        from appliances import apply

        with mock.patch.object(apply, "_lock", side_effect=apply.Stale("moved")):
            resp = self.call("appliances.describe", {"key": self.feeder.key, "descriptor": {"feed": {"max": 4}}})
        self.assertEqual(resp.status_code, 404)
        self.assertIsNone(Appliance.objects.get(pk=self.feeder.pk).descriptor)

    def test_describe_from_a_retired_token_is_refused(self):
        with mock.patch.object(bindings, "auth_ok", return_value=False):
            resp = self.call("appliances.describe", {"key": self.feeder.key, "descriptor": {"feed": {"max": 4}}})
        self.assertEqual(resp.status_code, 404)
        self.assertIsNone(Appliance.objects.get(pk=self.feeder.pk).descriptor)

    def test_negative_control_describe_stores_when_current(self):
        self.assertEqual(self.describe({"feed": {"max": 4}}), {"accepted": True})
        self.assertEqual(Appliance.objects.get(pk=self.feeder.pk).descriptor, {"feed": {"max": 4}})


class PreflightGuardTests(OpsBase):
    """Preflight refuses a value the latest descriptor forbids (HIGH 4) and an attempt claimed for another
    build than the caller's (MED 9), each with its negative control."""

    def setUp(self):
        from . import h2_rig

        h2_rig.container_setup(self)  # not OpsMixin's in-process install: its RPCs must sign as a container
        self.register()
        self.feeder = self.connect()
        h2_rig.execute_ready(self, self.install, self.feeder, self.admin)

    def sending(self, value=3, image=None):
        from . import h2_rig

        return h2_rig.sending(self.install, Appliance.objects.get(pk=self.feeder.pk), value=value, image=image)[1]

    def permitted(self):
        from . import h2_rig

        return {"ok": True, "authority": h2_rig.authority(Appliance.objects.get(pk=self.feeder.pk))}

    def preflight(self, attempt):
        return self.ok("appliances.preflight", {"attempt_id": str(attempt.pk), "binding_gen": attempt.command.binding_gen,
                                                "auth_epoch": attempt.command.auth_epoch})

    def test_a_value_the_descriptor_narrowed_away_is_invalid(self):
        attempt = self.sending(value=3)
        Appliance.objects.filter(pk=self.feeder.pk).update(descriptor={"feed": {"max": 2}})
        self.assertEqual(self.preflight(attempt), {"ok": False, "reason": "invalid_value"})
        self.assertIsNone(Command.objects.get(pk=attempt.command_id).permit_attempt)

    def test_negative_control_within_the_descriptor_is_permitted(self):
        attempt = self.sending(value=3)
        Appliance.objects.filter(pk=self.feeder.pk).update(descriptor={"feed": {"max": 4}})
        self.assertEqual(self.preflight(attempt), self.permitted())

    def test_an_attempt_claimed_for_another_build_is_authority_changed(self):
        attempt = self.sending(image="ghcr.io/blackdiamondhub/petkit@sha256:" + "e" * 64)
        self.assertEqual(self.preflight(attempt), {"ok": False, "reason": "authority_changed"})
        self.assertIsNone(Command.objects.get(pk=attempt.command_id).permit_attempt)

    def test_negative_control_the_same_build_is_permitted(self):
        self.assertEqual(self.preflight(self.sending()), self.permitted())


# -- MED 5: atomic under concurrency (PostgreSQL) ------------------------------------------------------

class ConcurrentTests(OpsMixin, TransactionTestCase):
    def race(self, n, fn):
        barrier, results = threading.Barrier(n), [None] * n

        def worker(i):
            try:
                barrier.wait(timeout=10)
                results[i] = fn(i)
            except Exception as exc:  # noqa: BLE001 - the outcome is what's asserted
                results[i] = exc
            finally:
                connection.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        return results

    def test_the_cap_holds_under_a_race(self):
        from django.test import Client
        from broker.tests.base import auth

        token = auth(self.install)

        def register(i):
            resp = Client().post("/_broker/rpc/appliances.register",
                                 f'{{"local_id": "r{i}", "type": "{FEEDER}", "name": "F {i}"}}',
                                 content_type="application/json", SERVER_PORT="8099", HTTP_AUTHORIZATION=token)
            return resp.json()["result"]

        with mock.patch.object(connector_ops, "MAX_PER_INSTALL", 3):
            results = self.race(6, register)
        self.assertEqual(ApplianceProposal.objects.count(), 3, results)
        self.assertEqual(sorted(r["status"] for r in results), ["proposed"] * 3 + ["refused"] * 3, results)

    def test_negative_control_without_the_cap_all_six_land(self):
        from django.test import Client
        from broker.tests.base import auth

        token = auth(self.install)
        self.race(6, lambda i: Client().post(
            "/_broker/rpc/appliances.register", f'{{"local_id": "r{i}", "type": "{FEEDER}", "name": "F {i}"}}',
            content_type="application/json", SERVER_PORT="8099", HTTP_AUTHORIZATION=token))
        self.assertEqual(ApplianceProposal.objects.count(), 6)

    def test_two_connects_of_one_proposal_make_one_appliance(self):
        self.register()
        pk = ApplianceProposal.objects.get().pk
        results = self.race(2, lambda i: connector_ops.connect(pk, self.admin))
        self.assertEqual(Appliance.objects.count(), 1, results)
        made = Appliance.objects.get().pk
        for r in results:
            if isinstance(r, Appliance):
                self.assertEqual(r.pk, made)
            else:
                self.assertIsInstance(r, leases.Busy, r)


# -- MED 6: a connector-found appliance stays with its connector ---------------------------------------

class RegisteredStaysTests(OpsBase):
    def setUp(self):
        super().setUp()
        self.register()
        self.feeder = self.connect()
        self.other = make_install("petkit2", manifest=feeder_manifest("petkit2", extensions=[]))
        self.client.force_login(self.admin)

    def test_no_change_connector_for_it(self):
        self.assertEqual(bindings.candidates(self.feeder), [])
        with self.assertRaises(bindings.BindError) as err:
            bindings.bind(self.feeder.key, "petkit2", by=self.admin, token="x")
        self.assertEqual(err.exception.args, ("registered",))
        resp = self.client.get(reverse("appliances_connect", args=[self.feeder.key]))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(bindings.active(self.feeder).install_id, self.install.pk)

    def test_another_connectors_proposal_never_takes_it_over(self):
        ApplianceProposal.objects.create(app_id="petkit2", install_id=self.other.pk, local_id="x9", type=FEEDER,
                                         contract=FEEDER, name="Theirs", appliance_id=self.feeder.pk,
                                         created=timezone.now(), updated=timezone.now())
        p = ApplianceProposal.objects.get(app_id="petkit2")
        with self.assertRaises(connector_ops.ConnectError) as err:
            connector_ops.connect(p.pk, self.admin)
        self.assertEqual(err.exception.code, "other_connector")
        a = Appliance.objects.get(pk=self.feeder.pk)
        self.assertEqual((a.source_app, a.local_id), ("petkit", "d1"))
        self.assertEqual(bindings.active(a).install_id, self.install.pk)

    def test_negative_control_a_hand_added_appliance_can_change_connector(self):
        econet = connector_install("econet")
        heater = bindings.create_appliance("heater", econet, "water_heater/1", "Heater")
        connector_install("econet2")
        self.assertNotEqual(bindings.candidates(heater), [])


# -- MED 7: a row an older hub inserted ---------------------------------------------------------------

class OldRowTests(TestCase):
    databases = {"default", "history"}

    def setUp(self):
        self.install = connector_install()
        self.admin = get_user_model().objects.create_user("stefan", is_staff=True)
        with connection.cursor() as cur:
            cur.execute(OLD_INSERT, [self.install.pk])
            self.pk = cur.fetchone()[0]
        bindings.reconcile()
        self.row = Appliance.objects.get(pk=self.pk)
        CurrentValue.objects.create(appliance=self.row, sensor="upper_tank_temp", value=51.5,
                                    observed_at=timezone.now(), source="report")
        cond = rules.Condition("jammed", ap.PROBLEM, "Something is wrong")
        patcher = mock.patch.object(rules, "conditions", return_value=({"jammed": cond}, False, ""))
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch("appliances.outbox.on_open")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_fenced_until_connected(self):
        self.assertIsNotNone(bindings.active(self.row))
        self.assertIsNone(self.row.approved_at)
        self.assertFalse(access.visible(self.install, access.READ, self.row, shares=[]))
        self.assertFalse(access.visible(self.install, access.CONTROL, self.row, shares=[], control="mode"))
        rules.evaluate(self.row)
        self.assertFalse(Incident.objects.filter(appliance=self.row).exists())

    def test_staff_still_see_its_saved_reading(self):
        self.client.force_login(self.admin)
        html = self.client.get(reverse("appliances")).content.decode()
        start = html.index('id="appliance-boiler"')
        self.assertIn("51.5", html[start:start + 6000])

    def test_negative_control_after_connect_it_is_visible_and_evaluated(self):
        self.assertTrue(connector_ops.approve_existing(self.pk, self.admin))
        row = Appliance.objects.get(pk=self.pk)
        self.assertTrue(access.visible(self.install, access.READ, row, shares=[]))
        self.assertTrue(Incident.objects.filter(appliance=row, family="jammed").exists())


# -- UX 2/3/4 rules ---------------------------------------------------------------------------------

class ConnectorsPageRuleTests(OpsBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)
        self.register(name="Kitchen feeder")
        self.feeder = self.connect()
        self.econet = connector_install("econet")
        self.heater = bindings.create_appliance("heater", self.econet, "water_heater/1", "Heater")

    def page(self, name="appliances_connectors"):
        return self.client.get(reverse(name)).content.decode()

    def test_no_id_on_a_connector_found_row_and_hand_added_keeps_it(self):
        html = self.page()
        self.assertNotIn(f"id {self.feeder.key}", html)
        self.assertIn("&middot; id heater", html)  # negative control: a hand-added one keeps its id

    def test_reading_from_only_when_the_app_differs(self):
        from appliances import views

        self.assertEqual(views._source_line(self.install, "petkit"), "")
        self.assertEqual(views._source_line(self.install, "econet"), "Reading from: PetKit")
        self.assertEqual(views._source_line(None, "econet"), "")
        self.assertNotIn("Reading from: PetKit", self.page())

    def test_the_older_hub_wording_on_both_pages(self):
        Appliance.objects.filter(pk=self.feeder.pk).update(approved_at=None)
        for name in ("appliances_connectors", "appliances"):
            with self.subTest(name):
                html = self.page(name)
                self.assertIn("Added by an older version of the hub. Connect it to keep it up to date.", html)
                self.assertNotIn("Connect it to read it again.", html)
