"""M5 H1 review round 2: one test class per class of bug, each with a negative control.

- HIGH: admission compares what a connector's *bound appliances* run under before and after a rebuild
  (the effective contract, every appliance cap), so an image that drops an extension, or a cap from it,
  can't silently put its appliances on a looser contract. A narrowing stays automatic.
- (a) The contract a command is checked against is read under the appliance's lock, the same fence as
  the binding generation and auth epoch it captures: accept, the claim/final checks and preflight.
- Ruling 1: while a rebuild is held the appliance keeps the admitted build's contract and every cap; the
  base only when no build was approved. Ruling 2: preflight reports a changed contract as
  authority_changed before stale_attempt or deadline.
- r2b HIGH: the "before" side of admission is the last admitted schema whatever the install's state
  (disabled, stopped, failed, mid-update, any field of the row).
"""
import inspect
import uuid
from datetime import timedelta
from unittest import mock

from bdh_sdk import appliance_contracts as contracts
from bdh_sdk.appliance_contracts import NUM, ControlDef, Extension, SensorDef
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from appliances import bindings, connector_ops, registry
from appliances.control import common, epoch, pipeline, rate
from appliances.models import Appliance, Command, CommandAttempt, ContractApproval
from broker import catalog
from broker.models import AppInstall
from broker.tests.base import make_install, reset_broker

from .base import supervisor_runs_admitted
from .test_m5_registry import DIGEST_A, DIGEST_B, DIGEST_C, EXT_ID, FEEDER, WITH_CONTROL, OpsBase, feeder_manifest

DAILY = Extension(EXT_ID, "PetKit feeder", extends=FEEDER, owner="petkit", rate={"appliance_cap": "1/d"},
                  sensors={"petkit_desiccant_days": SensorDef(NUM)},
                  controls={"petkit_light": ControlDef(type="bool", kind="state", label="Light")})


def variant(minor=2, rate_=None, controls=None, sensors=None):
    return Extension(EXT_ID, "PetKit feeder", extends=FEEDER, owner="petkit", minor=minor,
                     rate=DAILY.rate if rate_ is None else rate_,
                     sensors=sensors if sensors is not None else dict(DAILY.sensors),
                     controls=dict(DAILY.controls) if controls is None else controls)


def base_only():
    return feeder_manifest(extensions=[], types=[FEEDER])


# -- HIGH: effective authority before and after -------------------------------------------------------

class EffectiveChangesTests(SimpleTestCase):
    HEATER = Extension("rheemx.water_heater/1", "Heater", extends="water_heater/1", owner="rheemx",
                       rate={"appliance_cap": "1/min"})

    def test_extension_to_base_loses_the_extensions_cap(self):
        now = registry._effective(DAILY)
        self.assertIn("appliance cap loosened", registry.effective_changes(now, contracts.BASE[FEEDER]))

    def test_every_cap_of_a_merged_contract_is_compared(self):
        """Base 20/h + extension 1/min merge to both caps; dropping the extension keeps 20/h only."""
        now = registry._effective(self.HEATER)
        self.assertEqual(now.rate["appliance_caps"], ["20/h", "1/min"])
        self.assertIn("appliance cap loosened",
                      registry.effective_changes(now, contracts.BASE["water_heater/1"]))

    def test_negative_control_the_single_cap_comparison_misses_it(self):
        """``appliance_cap`` of the merge is 20/h on both sides (the lower per-second rate), so comparing
        that one field says nothing changed: why every cap is compared."""
        now = registry._effective(self.HEATER)
        self.assertNotIn("appliance cap loosened",
                         registry.authority_changes(now, contracts.BASE["water_heater/1"]))

    def test_negative_control_equal_or_tighter_is_no_change(self):
        now = registry._effective(DAILY)
        self.assertEqual(registry.effective_changes(now, registry._effective(variant())), [])
        tighter = variant(rate_={"appliance_cap": "1/d"}, controls={
            "petkit_light": ControlDef(type="bool", kind="state", label="Light", rate={"cap": "2/h"})})
        self.assertEqual(registry.effective_changes(now, registry._effective(tighter)), [])

    def test_no_contract_after_is_a_change(self):
        self.assertEqual(registry.effective_changes(registry._effective(DAILY), None), ["no contract"])


class _Bound(TestCase):
    """A container connector admitted at A (``DAILY``: a 1/d appliance cap) with a feeder bound to it."""

    databases = {"default", "history"}

    def setUp(self):
        patcher = mock.patch("appliances.worker.nudge")
        patcher.start()
        self.addCleanup(patcher.stop)
        supervisor_runs_admitted(self, answer_mapping=False)
        self.m_a = feeder_manifest(extensions=[DAILY])
        registry.record("petkit", DIGEST_A, self.m_a)
        self.install = make_install(
            "petkit", manifest=self.m_a, runtime=AppInstall.CONTAINER, manifest_fetched_at=timezone.now(),
            manifest_image=DIGEST_A, publisher="blackdiamondhub", admitted_image=DIGEST_A)
        self.feeder = bindings.create_appliance("kitchen", self.install, FEEDER, "Kitchen", local_id="d1")
        self.assertEqual(self.contract().id, EXT_ID)  # really bound to the extension

    def contract(self):
        return registry.get(Appliance.objects.get(pk=self.feeder.pk))

    def run_image(self, image, manifest):
        AppInstall.objects.filter(pk=self.install.pk).update(manifest_image=image, manifest=manifest)
        self.install.refresh_from_db()

    def listed(self, image):
        entry = catalog.Admitted({"version": "0.3.0", "image": image})
        entry.publisher = "blackdiamondhub"
        return mock.patch.object(catalog, "by_image", return_value=entry)

    def fed_an_hour_ago(self):
        now = timezone.now()
        gen, ep = epoch.current(self.feeder.pk)
        cmd = Command.objects.create(
            command_id=uuid.uuid4(), correlation_id=uuid.uuid4(), appliance_id=self.feeder.pk, binding_id=gen,
            contract=EXT_ID, control="feed", value=1, kind="action", principal_class="admin", via="screen",
            origin="ui", binding_gen=gen, auth_epoch=ep, transport=common.INHUB, state="observed",
            issued_at=now - timedelta(hours=1), send_by=now - timedelta(minutes=59))
        CommandAttempt.objects.create(
            attempt_id=uuid.uuid4(), command=cmd, n=1, binding_id=gen, mapping_version=0, image="",
            transport=common.INHUB, outcome="sent", claimed_at=now - timedelta(hours=1),
            sent_at=now - timedelta(hours=1), send_by=now - timedelta(minutes=59))

    def second_feed_fits(self):
        c = self.contract()
        return rate.caps(self.feeder.pk, "feed", c.controls["feed"], c, timezone.now())[0]


class BoundAuthorityTests(_Bound):
    # dropping the whole extension

    def test_a_base_only_rebuild_waits_for_an_admin(self):
        v = registry.admission("petkit", DIGEST_B, base_only())
        self.assertFalse(v.ok)
        self.assertEqual([cid for cid, _ in v.review], [EXT_ID])
        self.assertIn(f"dropped: follows {FEEDER}", v.review[0][1])
        self.assertIn("appliance cap loosened", v.review[0][1])
        self.assertEqual(registry.pending(self._as_running(DIGEST_B, base_only())), v.review)

    def _as_running(self, image, manifest):
        self.run_image(image, manifest)
        return AppInstall.objects.get(pk=self.install.pk)

    def test_held_through_admission_and_the_cap_still_holds(self):
        """The reviewer's repro: a base-only PetKit rebuild must not let a second feed past 1/d. Held, the
        rebuild gets no token (nothing is dispatched for it), and while it is held the appliance keeps A's
        contract and cap (ruling 1), not the base."""
        self.fed_an_hour_ago()
        self.assertFalse(self.second_feed_fits())
        self.run_image(DIGEST_B, base_only())
        with self.listed(DIGEST_B):
            self.assertEqual(bindings.admit_running(self.install), bindings.HELD)
        self.assertEqual(AppInstall.objects.get().admitted_image, DIGEST_A)
        self.assertEqual(self.contract().id, EXT_ID)  # during the hold
        self.assertFalse(self.second_feed_fits())
        self.run_image(DIGEST_A, self.m_a)  # the rebuild is rolled back while it waits
        self.assertEqual(self.contract().id, EXT_ID)
        self.assertFalse(self.second_feed_fits())

    def test_after_the_admin_approves_the_drop_it_follows_the_base(self):
        self.fed_an_hour_ago()
        registry.approve("petkit", DIGEST_B, base_only(), None)
        self.run_image(DIGEST_B, base_only())
        with self.listed(DIGEST_B):
            self.assertEqual(bindings.admit_running(self.install), "admitted")
        self.assertEqual(self.contract().id, FEEDER)
        self.assertTrue(self.second_feed_fits())

    def test_negative_control_without_the_bound_check_it_was_admitted(self):
        self.fed_an_hour_ago()
        self.run_image(DIGEST_B, base_only())
        with self.listed(DIGEST_B), mock.patch.object(registry, "bound_changes", return_value=[]):
            self.assertEqual(bindings.admit_running(self.install), "admitted")
        self.assertEqual(self.contract().id, FEEDER)
        self.assertTrue(self.second_feed_fits())  # the widening the check prevents

    def test_an_approved_drop_survives_rollbacks_both_ways(self):
        registry.approve("petkit", DIGEST_B, base_only(), None)
        drop = ContractApproval.objects.get(image_digest=DIGEST_B.rpartition("@")[2], contract_id=EXT_ID)
        self.assertEqual(drop.schema, {})  # a marker, never a schema a lookup could follow
        AppInstall.objects.filter(pk=self.install.pk).update(admitted_image=DIGEST_B, manifest=base_only(),
                                                             manifest_image=DIGEST_B)
        self.assertTrue(registry.admission("petkit", DIGEST_A, self.m_a).ok)  # back to A
        AppInstall.objects.filter(pk=self.install.pk).update(admitted_image=DIGEST_A, manifest=self.m_a,
                                                             manifest_image=DIGEST_A)
        self.assertTrue(registry.admission("petkit", DIGEST_B, base_only()).ok)  # forward to B again
        self.assertFalse(registry.admission("petkit", DIGEST_C, base_only()).ok)  # another build: its own

    def test_negative_control_nothing_bound_nothing_to_lose(self):
        from appliances.models import Binding

        Binding.objects.filter(appliance_id=self.feeder.pk).update(until=timezone.now())
        self.assertTrue(registry.admission("petkit", DIGEST_B, base_only()).ok)

    def test_negative_control_dropping_an_extension_that_loosened_nothing_is_automatic(self):
        sensors_only = Extension(EXT_ID, "PetKit feeder", extends=FEEDER, owner="petkit",
                                 sensors={"petkit_desiccant_days": SensorDef(NUM)})
        m = feeder_manifest(extensions=[sensors_only])
        registry._approve_pair("petkit", DIGEST_C, registry.declared("petkit", m)[0], None)
        AppInstall.objects.filter(pk=self.install.pk).update(admitted_image=DIGEST_C, manifest=m,
                                                             manifest_image=DIGEST_C)
        self.assertEqual(self.contract().id, EXT_ID)
        self.assertEqual(registry.bound_changes("petkit", []), [
            registry.Bound(EXT_ID, registry._drop_digest(EXT_ID), True, [])])
        self.assertTrue(registry.admission("petkit", DIGEST_B, base_only()).ok)

    # dropping part of it

    def test_dropping_the_cap_from_the_extension_waits_for_an_admin(self):
        m = feeder_manifest(extensions=[variant(rate_={})])
        v = registry.admission("petkit", DIGEST_B, m)
        self.assertFalse(v.ok)
        self.assertEqual(v.review, [(EXT_ID, ["appliance cap loosened"])])

    def test_dropping_one_control_is_held(self):
        m = feeder_manifest(extensions=[variant(controls={})])
        v = registry.admission("petkit", DIGEST_B, m)
        self.assertFalse(v.ok)
        self.run_image(DIGEST_B, m)
        with self.listed(DIGEST_B):
            self.assertEqual(bindings.admit_running(self.install), bindings.HELD)
        self.assertEqual(AppInstall.objects.get().admitted_image, DIGEST_A)
        self.run_image(DIGEST_A, self.m_a)
        self.assertIn("petkit_light", self.contract().controls)

    # the reverse: a narrowing stays automatic

    def test_negative_control_a_tighter_rebuild_is_automatic(self):
        tighter = variant(rate_={"appliance_cap": "1/d"}, controls={
            "petkit_light": ControlDef(type="bool", kind="state", label="Light", rate={"cap": "2/h"})},
            sensors={"petkit_desiccant_days": SensorDef(NUM), "petkit_bowl_g": SensorDef(NUM)})
        m = feeder_manifest(extensions=[tighter])
        self.assertEqual(registry.bound_changes("petkit", registry.declared("petkit", m))[0].changes, [])
        self.run_image(DIGEST_B, m)
        with self.listed(DIGEST_B):
            self.assertEqual(bindings.admit_running(self.install), "admitted")
        self.assertEqual(self.contract().controls["petkit_light"].rate, {"cap": "2/h"})

    def test_admission_reads_the_bound_contracts(self):
        src = inspect.getsource(registry.admission)
        self.assertIn("bound_changes(", src)
        self.assertIn("bound_changes(", inspect.getsource(registry.approve))


# -- ruling 1: a held rebuild keeps the admitted build's authority -------------------------------------

HEATER_ID = "rheemx.water_heater/1"
HEATER = Extension(HEATER_ID, "Heater", extends="water_heater/1", owner="rheemx",
                   rate={"appliance_cap": "1/min"})
H_A = "ghcr.io/blackdiamondhub/rheemx@sha256:" + "a" * 64
H_B = "ghcr.io/blackdiamondhub/rheemx@sha256:" + "b" * 64


class HeldKeepsAdmittedTests(TestCase):
    """While a rebuild is held, the appliance's effective contract and every cap equal the admitted
    build's; the base only when no build was ever approved."""

    databases = {"default", "history"}

    def setUp(self):
        patcher = mock.patch("appliances.worker.nudge")
        patcher.start()
        self.addCleanup(patcher.stop)
        supervisor_runs_admitted(self, answer_mapping=False)
        self.m_a = feeder_manifest("rheemx", extensions=[HEATER], types=["water_heater/1", HEATER_ID])
        registry.record("rheemx", H_A, self.m_a)
        self.install = make_install(
            "rheemx", manifest=self.m_a, runtime=AppInstall.CONTAINER, manifest_fetched_at=timezone.now(),
            manifest_image=H_A, publisher="blackdiamondhub", admitted_image=H_A)
        self.heater = bindings.create_appliance("hpwh", self.install, "water_heater/1", "Water heater",
                                                local_id="w1")
        self.admitted = self.contract()
        self.assertEqual(self.admitted.id, HEATER_ID)
        self.assertEqual(self.admitted.rate["appliance_caps"], ["20/h", "1/min"])

    def contract(self):
        return registry.get(Appliance.objects.get(pk=self.heater.pk))

    def hold(self, manifest):
        AppInstall.objects.filter(pk=self.install.pk).update(manifest_image=H_B, manifest=manifest)
        self.install.refresh_from_db()
        entry = catalog.Admitted({"version": "0.3.0", "image": H_B})
        entry.publisher = "blackdiamondhub"
        with mock.patch.object(catalog, "by_image", return_value=entry):
            self.assertEqual(bindings.admit_running(self.install), bindings.HELD)
        self.assertEqual(AppInstall.objects.get(pk=self.install.pk).admitted_image, H_A)

    def assert_admitted_authority(self):
        got = self.contract()
        self.assertEqual(got.id, self.admitted.id)
        self.assertEqual(got.rate, self.admitted.rate)  # every cap, both windows
        self.assertEqual(set(got.controls), set(self.admitted.controls))
        for name, ctl in self.admitted.controls.items():
            self.assertEqual(got.controls[name], ctl)
        self.assertEqual(set(got.sensors), set(self.admitted.sensors))

    def test_a_base_only_rebuild_held_keeps_both_caps(self):
        self.hold(feeder_manifest("rheemx", extensions=[], types=["water_heater/1"]))
        self.assert_admitted_authority()

    def test_a_looser_rebuild_held_keeps_the_admitted_caps(self):
        looser = Extension(HEATER_ID, "Heater", extends="water_heater/1", owner="rheemx", minor=1,
                           rate={"appliance_cap": "10/min"})
        self.hold(feeder_manifest("rheemx", extensions=[looser], types=["water_heater/1", HEATER_ID]))
        self.assert_admitted_authority()

    def test_no_approved_build_follows_the_base(self):
        ContractApproval.objects.filter(contract_id=HEATER_ID).delete()
        self.assertEqual(self.contract().id, "water_heater/1")
        self.assertEqual(self.contract().rate, contracts.BASE["water_heater/1"].rate)

    def test_negative_control_the_held_images_own_schema_would_differ(self):
        """What following the held image (or the base) would have given: a looser contract."""
        base = contracts.BASE["water_heater/1"]
        self.assertNotEqual(registry._effective(HEATER).rate, base.rate)
        self.assertIn("appliance cap loosened", registry.effective_changes(self.admitted, base))


# -- r2b HIGH: the "before" side of admission never depends on the install's state ----------------------

class _View:
    """A supervisor view of the install (what ``remote.running_image`` parses), per state."""

    def __init__(self, test, **view):
        self.view = view
        p = mock.patch("broker.remote.running_image", side_effect=self.running)
        p.start()
        test.addCleanup(p.stop)

    def running(self, install, any_version=False):
        from hub import guest_access

        if not install.is_container:
            return ""
        row = AppInstall.objects.get(pk=install.pk)
        return guest_access.running_image({"installed_version": row.version, **self.view},
                                          None if any_version else row.version)


class InstallStateTests(_Bound):
    """Disabling, stopping or a failed update keeps the appliance bindings, so it must not turn off the
    comparison against the last admitted schema (reviewer's builder repro: broker_app --disable, a base-only
    rebuild admitted unreviewed, --enable, a second feed past 1/d)."""

    def rebuild_to_base_only(self):
        self.run_image(DIGEST_B, base_only())
        with self.listed(DIGEST_B):
            return bindings.admit_running(self.install)

    def assert_cap_kept(self):
        self.assertEqual(AppInstall.objects.get(pk=self.install.pk).admitted_image, DIGEST_A)
        self.assertEqual(self.contract().id, EXT_ID)
        self.assertFalse(self.second_feed_fits())

    def test_disable_rebuild_enable_through_the_commands(self):
        from io import StringIO

        from django.core.management import call_command

        self.fed_an_hour_ago()
        call_command("broker_app", "petkit", "--disable", stdout=StringIO())
        self.install.refresh_from_db()
        self.assertFalse(self.install.enabled)
        self.assertEqual(self.rebuild_to_base_only(), bindings.HELD)
        call_command("broker_app", "petkit", "--enable", stdout=StringIO())
        self.install.refresh_from_db()
        self.assertTrue(self.install.enabled)
        self.assert_cap_kept()

    def test_negative_control_the_enabled_only_lookup_let_it_through(self):
        """The class of bug: the before side read through the live (enabled-only) lookup."""
        from io import StringIO

        from django.core.management import call_command

        self.fed_an_hour_ago()
        call_command("broker_app", "petkit", "--disable", stdout=StringIO())
        def live_only(install, cid):  # the old enabled-gated live lookup, emulated
            e = registry.last_admitted(install, cid) if install is not None and install.enabled else None
            return [e] if e is not None else []

        with mock.patch.object(registry, "_admitted_schemas", side_effect=live_only):
            self.assertEqual(self.rebuild_to_base_only(), "admitted")
        call_command("broker_app", "petkit", "--enable", stdout=StringIO())
        self.assertEqual(self.contract().id, FEEDER)
        self.assertTrue(self.second_feed_fits())

    def test_a_stopped_install(self):
        self.fed_an_hour_ago()
        _View(self, status="installed", state="stopped", image=DIGEST_B)
        self.assertEqual(self.rebuild_to_base_only(), bindings.HELD)
        self.assert_cap_kept()

    def test_a_failed_install_still_running_the_rebuild(self):
        self.fed_an_hour_ago()
        _View(self, status="failed", rebuild_failed=True, image=DIGEST_B)
        self.assertEqual(self.rebuild_to_base_only(), bindings.HELD)
        self.assert_cap_kept()

    def test_mid_update(self):
        self.fed_an_hour_ago()
        AppInstall.objects.filter(pk=self.install.pk).update(pending_image=DIGEST_B,
                                                             pending_publisher="blackdiamondhub")
        self.assertEqual(self.rebuild_to_base_only(), bindings.HELD)
        self.assert_cap_kept()

    # every state the row can be in: a new field can't open a way around the check

    SKIP = {"id", "app_id", "port", "runtime", "admitted_image", "created", "updated"}

    def states(self):
        """One variant per AppInstall field: each boolean flipped, each nullable field null, each blank
        string blank, each choice field at every choice."""
        out = []
        for f in AppInstall._meta.concrete_fields:
            if f.name in self.SKIP:
                continue
            cur = getattr(AppInstall.objects.get(pk=self.install.pk), f.attname)
            values = []
            if f.get_internal_type() == "BooleanField":
                values.append(not cur)
            if f.null:
                values.append(None)
            if f.blank and f.get_internal_type() == "CharField":
                values.append("" if cur else "x")
            if f.choices:
                values += [c for c, _ in f.choices]
            out += [(f.attname, v) for v in values if v != cur]
        # and the meaningful ones by value: mid-update, an on-demand app stopped
        out += [("pending_image", DIGEST_B), ("pending_publisher", "blackdiamondhub"),
                ("lifecycle", "on_demand"), ("manifest_image", DIGEST_B)]
        return out

    def test_every_install_state_keeps_the_before_side(self):
        states = self.states()
        for must in (("enabled", False), ("settings_pending", True), ("manifest", None),
                     ("manifest_image", None), ("pending_image", DIGEST_B)):
            self.assertIn(must, states)
        for name, value in states:
            with self.subTest(field=name, value=value):
                sid = transaction_savepoint()
                try:
                    AppInstall.objects.filter(pk=self.install.pk).update(**{name: value})
                    got = registry.bound_changes("petkit", [])
                    self.assertEqual([b.contract_id for b in got], [EXT_ID])
                    self.assertIn("appliance cap loosened", got[0].changes)
                    self.assertFalse(registry.admission("petkit", DIGEST_B, base_only()).ok)
                finally:
                    transaction_rollback(sid)

    def test_the_before_side_reads_no_state_field(self):
        """Source guard: the before-side functions never look at a state of the install."""
        for fn in (registry.last_admitted, registry._approved_for_image, registry._admitted_schemas,
                   registry.bound_changes):
            src = inspect.getsource(fn)
            for word in (".enabled", "lifecycle", "pending_", "settings_pending", "manifest_image",
                         "running_image", "live_image", "admitted_build", "admitted_extension("):
                with self.subTest(fn=fn.__name__, word=word):
                    self.assertNotIn(word, src.split('"""', 2)[-1])

    def test_the_live_lookup_is_last_admitted_in_every_state(self):
        """r2c ruling: install state never changes authority, so the live lookup every consumer uses is
        the before side of admission, field by field."""
        for name, value in self.states():
            with self.subTest(field=name, value=value):
                sid = transaction_savepoint()
                try:
                    AppInstall.objects.filter(pk=self.install.pk).update(**{name: value})
                    row = AppInstall.objects.get(pk=self.install.pk)
                    self.assertEqual(registry.admitted_extension(row, EXT_ID), registry.last_admitted(row, EXT_ID))
                    self.assertEqual(self.contract().id, EXT_ID)
                    self.assertEqual(self.contract().rate, registry._effective(DAILY).rate)
                finally:
                    transaction_rollback(sid)


def transaction_savepoint():
    from django.db import transaction

    return transaction.savepoint()


def transaction_rollback(sid):
    from django.db import transaction

    transaction.savepoint_rollback(sid)


# -- (a): the contract under the appliance's lock --------------------------------------------------------

class _DropBeforeLock:
    """A broker gate whose ``before`` (between accept's first read and its appliance lock) takes the
    extension away: what an admission committing in that gap does."""

    restarted = False

    def before(self, appliance):
        ContractApproval.objects.all().delete()

    def check(self, appliance, value, now):
        return ""

    def fields(self):
        return {}

    def recorded(self, appliance):
        return []


class _Nothing(_DropBeforeLock):
    def before(self, appliance):
        pass


class ContractUnderLockTests(OpsBase):
    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        from .test_m5_registry import feeder_connector

        self.install = feeder_connector(extensions=(WITH_CONTROL,))
        registry.record("petkit", "", self.install.manifest)
        self.admin = get_user_model().objects.create_user("stefan", is_staff=True)
        self.register()
        self.feeder = self.connect()
        self.assertEqual(registry.get(Appliance.objects.get(pk=self.feeder.pk)).id, EXT_ID)

    def accept(self, control, value, gate):
        return pipeline.accept(Appliance.objects.get(pk=self.feeder.pk), control, value, user=self.admin,
                               gate=gate)

    def test_accept_checks_the_contract_read_under_the_lock(self):
        cmd = self.accept("petkit_light", True, _DropBeforeLock())
        self.assertEqual((cmd.state, cmd.reason), (common.REFUSED, "unknown_control"))

    def test_the_command_records_the_contract_its_epoch_was_current_with(self):
        cmd = self.accept("feed", 1, _DropBeforeLock())
        self.assertEqual(cmd.contract, FEEDER)

    def test_negative_control_no_change_before_the_lock(self):
        cmd = self.accept("petkit_light", True, _Nothing())
        self.assertNotEqual(cmd.reason, "unknown_control")
        self.assertEqual(self.accept("feed", 1, _Nothing()).contract, EXT_ID)

    def sending(self, send_in=30):
        now = timezone.now()
        gen, ep = epoch.current(self.feeder.pk)
        held = bindings.capture(self.install, self.feeder.key)
        cmd = Command.objects.create(
            command_id=uuid.uuid4(), correlation_id=uuid.uuid4(), appliance_id=self.feeder.pk, binding_id=gen,
            contract=EXT_ID, control="feed", value=1, kind="action", principal_class="admin", via="screen",
            origin="ui", binding_gen=gen, auth_epoch=ep, transport=common.EXECUTE, state=common.ACCEPTED,
            issued_at=now - timedelta(seconds=60), send_by=now + timedelta(seconds=send_in))
        return CommandAttempt.objects.create(
            attempt_id=uuid.uuid4(), command=cmd, n=1, binding_id=gen, mapping_version=0, image=held.image,
            transport=common.EXECUTE, outcome="sending", claimed_at=now - timedelta(seconds=60),
            send_by=now + timedelta(seconds=send_in))

    def preflight(self, attempt):
        return self.ok("appliances.preflight", {"attempt_id": str(attempt.pk),
                                                "binding_gen": attempt.command.binding_gen,
                                                "auth_epoch": attempt.command.auth_epoch})

    def test_preflight_refuses_a_contract_that_changed_since_accept(self):
        attempt = self.sending()
        ContractApproval.objects.all().delete()
        self.assertEqual(self.preflight(attempt), {"ok": False, "reason": "authority_changed"})
        self.assertIsNone(Command.objects.get(pk=attempt.command_id).permit_attempt)

    def test_negative_control_preflight_with_the_same_contract(self):
        self.assertEqual(self.preflight(self.sending()), {"ok": True})

    # ruling 2: a stale authority reports authority_changed before any deadline

    def test_a_changed_contract_past_its_deadline_is_authority_changed(self):
        attempt = self.sending(send_in=-5)
        ContractApproval.objects.all().delete()
        self.assertEqual(self.preflight(attempt), {"ok": False, "reason": "authority_changed"})

    def test_negative_control_past_its_deadline_with_the_same_contract_is_deadline(self):
        self.assertEqual(self.preflight(self.sending(send_in=-5)), {"ok": False, "reason": "deadline"})

    def test_the_contract_check_comes_before_stale_attempt_and_deadline(self):
        src = inspect.getsource(connector_ops.preflight)
        at = src.index("contract.id != cmd.contract")
        self.assertLess(at, src.index('no("stale_attempt")', src.index("newest =")))
        self.assertLess(at, src.index('no("deadline")'))

    def checks(self, attempt):
        stale = registry.get(Appliance.objects.get(pk=self.feeder.pk))  # what dispatch read before the lock
        t = bindings.capture(self.install, self.feeder.key)

        class Transport:
            name = common.EXECUTE

        if self._drop:
            ContractApproval.objects.all().delete()
        return pipeline._checks(attempt.command, stale.controls["feed"], stale, t, [], "connector", Transport(),
                                timezone.now())

    def test_the_claim_and_final_checks_read_the_contract_themselves(self):
        self._drop = True
        self.assertIn("authority_changed", self.checks(self.sending()))

    def test_negative_control_the_checks_with_the_same_contract(self):
        self._drop = False
        self.assertNotIn("authority_changed", self.checks(self.sending()))
