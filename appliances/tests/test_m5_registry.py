"""M5 hub H1 (plan-delta-hub §H1): the contract registry and its admission gate, the connector ops
(``appliances.register`` / ``mine`` / ``describe`` / ``preflight``) and the admin's side of proposals
(Settings → Connectors: Connect, Ignore, the Ignored list, Connect again)."""
import json
import uuid
from datetime import timedelta
from pathlib import Path
from unittest import mock

from bdh_sdk import appliance_contracts as contracts
from bdh_sdk.appliance_contracts import NUM, ControlDef, Extension, SensorDef
from django.contrib.auth import get_user_model
from django.db import connection
from django.db.transaction import TransactionManagementError
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from appliances import bindings, connector_ops, registry
from appliances.control import common, epoch
from appliances.models import (Appliance, ApplianceContract, ApplianceProposal, AuthEpoch, Binding, Command,
                               CommandAttempt, ContractApproval, CurrentValue, IgnoredProposal)
from broker import catalog
from broker.models import AppInstall, AuditEntry
from broker.tests.base import auth, make_install, manifest, reset_broker

from .base import supervisor_runs_admitted

FEEDER = "pet_feeder/1"
EXT_ID = "petkit.feeder/1"
DIGEST_A = "ghcr.io/blackdiamondhub/petkit@sha256:" + "a" * 64
DIGEST_B = "ghcr.io/blackdiamondhub/petkit@sha256:" + "b" * 64
DIGEST_C = "ghcr.io/blackdiamondhub/petkit@sha256:" + "c" * 64

SENSORS_ONLY = Extension(EXT_ID, "PetKit feeder", extends=FEEDER, owner="petkit",
                         sensors={"petkit_desiccant_days": SensorDef(NUM)})
WITH_CONTROL = Extension(EXT_ID, "PetKit feeder", extends=FEEDER, owner="petkit", minor=1,
                         sensors={"petkit_desiccant_days": SensorDef(NUM)},
                         controls={"petkit_light": ControlDef(type="bool", kind="state", label="Light", observe=None)})


def ext(c, digest=None):
    return {"contract": c.to_dict(), "schema_digest": digest or contracts.schema_digest(c)}


def feeder_manifest(app_id="petkit", extensions=(), types=None, permissions=("appliances.report", "appliances.register")):
    exts = [ext(e) if isinstance(e, Extension) else e for e in extensions]
    if types is None:
        types = [FEEDER] + [e["contract"]["id"] for e in exts]
    return manifest(id=app_id, name="PetKit", kind="connector", appliance_types=list(types), tiles=[], hooks=[],
                    settings=[], settings_pages=[], permissions=list(permissions), extensions=exts)


def feeder_connector(app_id="petkit", extensions=(SENSORS_ONLY,), **kw):
    """An in-process connector (the hub runs it: admitted as it is) for pet feeders."""
    return make_install(app_id, manifest=feeder_manifest(app_id, extensions), **kw)


# -- registry -----------------------------------------------------------------------------------------

class DeclaredTests(SimpleTestCase):
    def test_a_well_formed_extension_is_declared(self):
        got = registry.declared("petkit", feeder_manifest(extensions=[SENSORS_ONLY]))
        self.assertEqual([d.contract.id for d in got], [EXT_ID])
        self.assertEqual(got[0].digest, contracts.schema_digest(SENSORS_ONLY))

    def test_the_digest_is_recomputed_never_trusted(self):
        bad = ext(SENSORS_ONLY, digest="0" * 64)
        with self.assertRaisesRegex(registry.RegistryError, "digest"):
            registry.declared("petkit", feeder_manifest(extensions=[bad]))

    def test_another_apps_namespace_is_refused(self):
        with self.assertRaisesRegex(registry.RegistryError, "namespace"):
            registry.declared("gemstone", feeder_manifest("gemstone", extensions=[SENSORS_ONLY]))

    def test_only_first_party_states_a_base_and_only_the_hubs_own(self):
        base = contracts.BASE[FEEDER]
        m = feeder_manifest(extensions=[ext(base)], types=[FEEDER])
        with self.assertRaisesRegex(registry.RegistryError, "first-party"):
            registry.declared("petkit", m, publisher="someoneelse")
        self.assertEqual(registry.declared("petkit", m, publisher="blackdiamondhub"), [])
        changed = contracts.Contract(FEEDER, "Pet feeder", sensors={"online": SensorDef("bool", required=True)})
        with self.assertRaisesRegex(registry.RegistryError, "doesn't have"):
            registry.declared("petkit", feeder_manifest(extensions=[ext(changed)], types=[FEEDER]),
                              publisher="blackdiamondhub")

    def test_an_extension_listed_but_not_declared_is_refused(self):
        with self.assertRaisesRegex(registry.RegistryError, "not declared"):
            registry.declared("petkit", feeder_manifest(extensions=[], types=[FEEDER, EXT_ID]))


class AdmissionTests(TestCase):
    """Approval is bound to (image digest, schema digest) at admission (plan §12.6, reviewer 6)."""

    def test_sensors_only_is_approved_automatically_and_bound_to_the_build(self):
        m = feeder_manifest(extensions=[SENSORS_ONLY])
        self.assertTrue(registry.admission("petkit", DIGEST_A, m).ok)
        registry.record("petkit", DIGEST_A, m)
        row = ContractApproval.objects.get()
        self.assertEqual((row.image_digest, row.schema_digest, row.approved_by_id),
                         ("sha256:" + "a" * 64, contracts.schema_digest(SENSORS_ONLY), None))
        self.assertEqual(ApplianceContract.objects.get().digest, row.schema_digest)

    def test_a_new_control_waits_for_an_admin_then_that_build_is_admitted(self):
        m = feeder_manifest(extensions=[WITH_CONTROL])
        v = registry.admission("petkit", DIGEST_A, m)
        self.assertFalse(v.ok)
        self.assertEqual(v.review, [(EXT_ID, ["new control petkit_light"])])
        admin = get_user_model().objects.create_user("stefan", is_staff=True)
        registry.approve("petkit", DIGEST_A, m, admin)
        self.assertTrue(registry.admission("petkit", DIGEST_A, m).ok)

    def test_each_build_gets_its_own_approval_and_only_a_wider_schema_waits(self):
        """The approval names the build: the same schema in the next build gains nobody anything, so it
        is approved for that build automatically (by None); a wider one in it waits even though the
        previous build's was approved."""
        m = feeder_manifest(extensions=[WITH_CONTROL])
        admin = get_user_model().objects.create_user("stefan", is_staff=True)
        registry.approve("petkit", DIGEST_A, m, admin)
        registry.record("petkit", DIGEST_A, m)
        self.assertTrue(registry.admission("petkit", DIGEST_B, m).ok)
        registry.record("petkit", DIGEST_B, m)
        rows = dict(ContractApproval.objects.values_list("image_digest", "approved_by_id"))
        self.assertEqual(rows, {"sha256:" + "a" * 64: admin.pk, "sha256:" + "b" * 64: None})
        wider = Extension(EXT_ID, "PetKit feeder", extends=FEEDER, owner="petkit", minor=2,
                          sensors=dict(WITH_CONTROL.sensors),
                          controls={**WITH_CONTROL.controls,
                                    "petkit_fan": ControlDef(type="bool", kind="state", label="Fan", observe=None)})
        self.assertFalse(registry.admission("petkit", DIGEST_C, feeder_manifest(extensions=[wider])).ok)

    def test_a_sensor_addition_is_automatic_and_a_guest_widening_waits(self):
        m1 = feeder_manifest(extensions=[WITH_CONTROL])
        registry.approve("petkit", DIGEST_A, m1, None)
        registry.record("petkit", DIGEST_A, m1)
        sensors_more = Extension(EXT_ID, "PetKit feeder", extends=FEEDER, owner="petkit", minor=2,
                                 sensors={"petkit_desiccant_days": SensorDef(NUM), "petkit_bowl_g": SensorDef(NUM)},
                                 controls=dict(WITH_CONTROL.controls))
        self.assertTrue(registry.admission("petkit", DIGEST_B, feeder_manifest(extensions=[sensors_more])).ok)
        wider = Extension(EXT_ID, "PetKit feeder", extends=FEEDER, owner="petkit", minor=2,
                          sensors=dict(WITH_CONTROL.sensors),
                          controls={**WITH_CONTROL.controls,
                                    "petkit_light": ControlDef(type="bool", kind="state", label="Light", guest=True,
                                                               observe=None)})
        v = registry.admission("petkit", DIGEST_C, feeder_manifest(extensions=[wider]))
        self.assertEqual(v.review, [(EXT_ID, ["petkit_light: guests allowed"])])

    def test_a_non_additive_change_is_never_admitted(self):
        m1 = feeder_manifest(extensions=[WITH_CONTROL])
        registry.approve("petkit", DIGEST_A, m1, None)
        registry.record("petkit", DIGEST_A, m1)
        dropped = Extension(EXT_ID, "PetKit feeder", extends=FEEDER, owner="petkit", minor=2,
                            sensors=dict(WITH_CONTROL.sensors))
        m2 = feeder_manifest(extensions=[dropped])
        v = registry.admission("petkit", DIGEST_B, m2)
        self.assertFalse(v.ok)
        self.assertIn("additive", v.reason)
        with self.assertRaises(registry.RegistryError):
            registry.approve("petkit", DIGEST_B, m2, None)

    def test_a_rollback_to_an_approved_build_is_admitted_at_once(self):
        m1 = feeder_manifest(extensions=[SENSORS_ONLY])
        registry.record("petkit", DIGEST_A, m1)
        m2 = feeder_manifest(extensions=[WITH_CONTROL])
        registry.approve("petkit", DIGEST_B, m2, None)
        registry.record("petkit", DIGEST_B, m2)
        # Back to A: its schema dropped the control (not additive from B), but A was approved.
        self.assertTrue(registry.admission("petkit", DIGEST_A, m1).ok)


class AdmitRunningGateTests(TestCase):
    """The gate inside ``bindings.admit_running``: a held image gets no admission (so no ticket and no
    dispatch), with one audit row per image and reason."""

    databases = {"default", "history"}

    def setUp(self):
        patcher = mock.patch("appliances.worker.nudge")
        patcher.start()
        self.addCleanup(patcher.stop)
        supervisor_runs_admitted(self, answer_mapping=False)
        self.install = make_install(
            "petkit", manifest=feeder_manifest(extensions=[SENSORS_ONLY]), runtime=AppInstall.CONTAINER,
            manifest_fetched_at=timezone.now(), manifest_image=DIGEST_A, publisher="blackdiamondhub",
            admitted_image=DIGEST_A)

    def run_image(self, image, extensions):
        AppInstall.objects.filter(pk=self.install.pk).update(manifest_image=image,
                                                             manifest=feeder_manifest(extensions=extensions))
        self.install.refresh_from_db()

    def listed(self, image):
        entry = catalog.Admitted({"version": "0.3.0", "image": image})
        entry.publisher = "blackdiamondhub"
        return mock.patch.object(catalog, "by_image", return_value=entry)

    def test_an_unapproved_control_holds_the_image_until_an_admin_approves(self):
        self.run_image(DIGEST_B, [WITH_CONTROL])
        with self.listed(DIGEST_B):
            self.assertEqual(bindings.admit_running(self.install), bindings.HELD)
            self.assertEqual(bindings.admit_running(self.install), bindings.HELD)
        row = AppInstall.objects.get()
        self.assertEqual(row.admitted_image, DIGEST_A)
        self.assertFalse(bindings.admitted(row))
        denials = AuditEntry.objects.filter(op="apps.admit", allowed=False)
        self.assertEqual(denials.count(), 1)  # once per image and reason, not every pass
        self.assertIn("new control petkit_light", denials.get().detail)
        registry.approve("petkit", DIGEST_B, row.manifest, None)
        with self.listed(DIGEST_B):
            self.assertEqual(bindings.admit_running(self.install), "admitted")
        self.assertEqual(AppInstall.objects.get().admitted_image, DIGEST_B)
        self.assertEqual(registry.stored(EXT_ID).controls.keys(), {"petkit_light"})

    def test_without_the_gate_the_same_image_would_be_admitted(self):
        """Negative control: the hold above comes from the registry, nothing else."""
        self.run_image(DIGEST_B, [WITH_CONTROL])
        with self.listed(DIGEST_B), mock.patch.object(registry, "admission", return_value=registry.Verdict(True)):
            self.assertEqual(bindings.admit_running(self.install), "admitted")


class ReportValidationTests(TestCase):
    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        self.install = feeder_connector()
        registry.record("petkit", "", self.install.manifest)
        self.feeder = bindings.create_appliance("kitchen", self.install, FEEDER, "Kitchen feeder", local_id="d1")

    def call(self, op, payload):
        return self.client.post(f"/_broker/rpc/{op}", json.dumps(payload), content_type="application/json",
                                SERVER_PORT="8099", HTTP_AUTHORIZATION=auth(self.install))

    def test_the_binding_follows_the_declared_extension_and_its_sensors_are_accepted(self):
        self.assertEqual(bindings.active(self.feeder).contract, EXT_ID)
        resp = self.call("appliances.report", {"key": "kitchen", "values": {"online": True, "petkit_desiccant_days": 12}})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(CurrentValue.objects.get(sensor="petkit_desiccant_days").value, 12)

    def test_an_undeclared_or_mistyped_sensor_is_refused(self):
        for values in ({"petkit_bowl_g": 3}, {"petkit_desiccant_days": "soon"}, {"gemstone_pattern": "x"}):
            resp = self.call("appliances.report", {"key": "kitchen", "values": values})
            self.assertEqual(resp.status_code, 400, values)
        self.assertFalse(CurrentValue.objects.exists())


# -- connector ops ----------------------------------------------------------------------------------

class OpsMixin:
    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        self.install = feeder_connector()
        registry.record("petkit", "", self.install.manifest)
        self.admin = get_user_model().objects.create_user("stefan", is_staff=True)

    def call(self, op, payload, install=None):
        resp = self.client.post(f"/_broker/rpc/{op}", json.dumps(payload), content_type="application/json",
                                SERVER_PORT="8099", HTTP_AUTHORIZATION=auth(install or self.install))
        return resp

    def ok(self, op, payload, install=None):
        resp = self.call(op, payload, install)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["result"]

    def register(self, local_id="d1", name="Kitchen feeder", **kw):
        return self.ok("appliances.register", {"local_id": local_id, "type": FEEDER, "name": name, **kw})

    def connect(self, local_id="d1", name=None):
        p = ApplianceProposal.objects.get(local_id=local_id)
        return connector_ops.connect(p.pk, self.admin, name=name)


class OpsBase(OpsMixin, TestCase):
    pass


class AutocommitWritersTests(OpsMixin, TransactionTestCase):
    """Every registry / connector-op writer is safe to call with no transaction open (the admission
    pass, a view, a management command): one that locked rows without opening its own transaction
    only worked under TestCase's wrapping atomic. setUp's registry.record is the first such call."""

    def test_no_transaction_is_open_here(self):  # negative control: the rows-lock rule really applies
        self.assertFalse(connection.in_atomic_block)
        with self.assertRaises(TransactionManagementError):
            list(ApplianceContract.objects.select_for_update().all())

    def test_every_writer_runs_in_autocommit(self):
        registry.record("petkit", "", self.install.manifest)  # again: the update path
        registry.approve("petkit", "", self.install.manifest, self.admin)
        self.register()
        self.register("d2", "Hall feeder")
        p2 = ApplianceProposal.objects.get(local_id="d2")
        self.assertIsNotNone(connector_ops.ignore(p2.pk))
        self.assertIsNotNone(connector_ops.unignore(IgnoredProposal.objects.get().pk))
        a = self.connect()
        Appliance.objects.filter(pk=a.pk).update(approved_at=None)
        self.assertTrue(connector_ops.approve_existing(a.pk, self.admin))
        self.assertEqual(connector_ops.forget_install(self.install), 1)
        self.assertFalse(connection.in_atomic_block)


class RegisterTests(OpsBase):
    def test_a_found_device_is_a_proposal_not_an_appliance(self):
        self.assertEqual(self.register(identity={"model": "Fresh Element Mini"}), {"status": "proposed"})
        p = ApplianceProposal.objects.get()
        self.assertEqual((p.app_id, p.local_id, p.type, p.contract, p.name), ("petkit", "d1", FEEDER, EXT_ID,
                                                                              "Kitchen feeder"))
        self.assertFalse(Appliance.objects.exists())
        self.assertEqual(self.ok("appliances.mine", {}), {"appliances": []})
        self.assertEqual(AuditEntry.objects.filter(op="appliances.register").count(), 1)

    def test_register_is_idempotent_and_takes_the_newest_name(self):
        self.register()
        self.register(name="Feeder Mini")
        self.assertEqual(list(ApplianceProposal.objects.values_list("name", flat=True)), ["Feeder Mini"])
        self.assertEqual(AuditEntry.objects.filter(op="appliances.register").count(), 1)

    def test_needs_the_register_grant(self):
        other = make_install("petkit2", manifest=feeder_manifest("petkit2", extensions=[],
                                                                 permissions=["appliances.report"]))
        resp = self.call("appliances.register", {"local_id": "d1", "type": FEEDER, "name": "x"}, install=other)
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(ApplianceProposal.objects.exists())

    def test_a_type_the_manifest_does_not_list_is_refused(self):
        got = self.ok("appliances.register", {"local_id": "d1", "type": "lights/1", "name": "Deck"})
        self.assertEqual(got, {"status": "refused", "reason": "unknown_type"})
        got = self.ok("appliances.register", {"local_id": "d1", "type": FEEDER, "name": "x",
                                              "extends": "gemstone.lights/1"})
        self.assertEqual(got["reason"], "unknown_type")

    def test_bad_input_is_invalid(self):
        for bad in ({"local_id": "", "type": FEEDER, "name": "x"}, {"local_id": "x" * 129, "type": FEEDER, "name": "x"},
                    {"local_id": "d", "type": FEEDER, "name": ""}, {"local_id": "d", "type": FEEDER, "name": "x" * 81}):
            self.assertEqual(self.call("appliances.register", bad).status_code, 400, bad)

    def test_at_most_fifty_per_install(self):
        for i in range(connector_ops.MAX_PER_INSTALL):
            self.register(local_id=f"d{i}", name=f"Feeder {i}")
        self.assertEqual(self.register(local_id="one-more"), {"status": "refused", "reason": "too_many"})
        self.assertEqual(self.register(local_id="d3", name="Renamed"), {"status": "proposed"})  # known: an update

    def test_connected_once_an_admin_connects_it(self):
        self.register()
        a = self.connect(name="Kitchen")
        self.assertEqual((a.name, a.source_app, a.local_id, a.type), ("Kitchen", "petkit", "d1", FEEDER))
        self.assertTrue(a.key.startswith("petkit-"))
        b = bindings.active(a)
        self.assertEqual((b.install_id, b.contract), (self.install.pk, EXT_ID))
        self.assertIsNotNone(a.approved_at)
        self.assertTrue(AuthEpoch.objects.filter(appliance_id=a.pk).exists())
        self.assertEqual(self.register(), {"status": "connected", "key": a.key})
        self.assertFalse(ApplianceProposal.objects.exists())
        self.assertEqual(self.ok("appliances.mine", {})["appliances"],
                         [{"key": a.key, "type": FEEDER, "name": "Kitchen", "extends": EXT_ID, "local_id": "d1",
                           "binding_gen": b.pk}])

    def test_two_devices_with_clashing_slugs_get_distinct_keys(self):
        self.register(local_id="A 1")
        self.register(local_id="a-1")
        keys = {self.connect("A 1").key, self.connect("a-1").key}
        self.assertEqual(len(keys), 2)

    def test_ignored_is_refused_for_good_and_can_be_connected_from_the_ignored_list(self):
        self.register()
        p = ApplianceProposal.objects.get()
        connector_ops.ignore(p.pk)
        self.assertEqual(connector_ops.found(), [])
        self.assertEqual([(r.local_id, q.pk) for r, q in connector_ops.ignored()], [("d1", p.pk)])
        self.assertEqual(self.register(), {"status": "refused", "reason": "ignored"})
        a = connector_ops.connect(p.pk, self.admin)
        self.assertFalse(IgnoredProposal.objects.exists())
        self.assertEqual(self.register(), {"status": "connected", "key": a.key})

    def test_an_uninstall_forgets_proposals_but_keeps_the_ignored_list(self):
        self.register(local_id="d1")
        self.register(local_id="d2")
        connector_ops.ignore(ApplianceProposal.objects.get(local_id="d2").pk)
        connector_ops.forget_install(self.install)
        self.assertFalse(ApplianceProposal.objects.exists())
        self.assertEqual([(r.local_id, q) for r, q in connector_ops.ignored()], [("d2", None)])

    def test_proposals_of_an_install_that_is_gone_are_not_shown(self):
        self.register()
        ApplianceProposal.objects.update(install_id=self.install.pk + 1000)
        self.assertEqual(connector_ops.found(), [])
        with self.assertRaises(connector_ops.ConnectError):
            connector_ops.connect(ApplianceProposal.objects.get().pk, self.admin)

    def test_a_non_connector_is_forbidden(self):
        app = make_install("notes", manifest=manifest(id="notes", name="Notes", permissions=["appliances.register"]))
        resp = self.call("appliances.register", {"local_id": "d1", "type": FEEDER, "name": "x"}, install=app)
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.call("appliances.mine", {}, install=app).status_code, 403)


class ApproveExistingTests(OpsBase):
    """A row an older hub image inserted (approved_at NULL): fenced (no ticket) until an admin connects it."""

    def test_a_rollback_era_row_is_fenced_until_connected(self):
        self.register()
        a = self.connect()
        Appliance.objects.filter(pk=a.pk).update(approved_at=None)
        self.assertIsNone(bindings.capture(self.install, a.key))
        self.assertEqual(self.ok("appliances.mine", {}), {"appliances": []})
        self.assertEqual([x.pk for x in connector_ops.unapproved()], [a.pk])
        self.assertTrue(connector_ops.approve_existing(a.pk, self.admin))
        self.assertIsNotNone(bindings.capture(self.install, a.key))
        self.assertFalse(connector_ops.approve_existing(a.pk, self.admin))  # once


class DescribeTests(OpsBase):
    def setUp(self):
        super().setUp()
        self.register()
        self.feeder = self.connect()

    def test_a_valid_descriptor_is_stored(self):
        self.assertEqual(self.ok("appliances.describe", {"key": self.feeder.key, "descriptor": {"feed": {"max": 4}}}),
                         {"accepted": True})
        self.assertEqual(Appliance.objects.get(pk=self.feeder.pk).descriptor, {"feed": {"max": 4}})

    def test_an_invalid_one_is_refused_and_nothing_stored(self):
        for bad in ({"feed": {"max": 40}}, {"nope": {}}, "x"):
            resp = self.call("appliances.describe", {"key": self.feeder.key, "descriptor": bad})
            self.assertEqual(resp.status_code, 400, bad)
        self.assertIsNone(Appliance.objects.get(pk=self.feeder.pk).descriptor)

    def test_another_installs_appliance_is_not_found(self):
        other = feeder_connector("petkit2", extensions=[])
        resp = self.call("appliances.describe", {"key": self.feeder.key, "descriptor": {}}, install=other)
        self.assertEqual(resp.status_code, 404)


class PreflightTests(OpsBase):
    """S15.4 then the S4 permit, under the appliance's lock and its epoch row FOR SHARE."""

    def setUp(self):
        from . import h2_rig

        h2_rig.container_setup(self)  # not OpsMixin's in-process install: its RPCs must sign as a container
        self.register()
        self.feeder = self.connect()
        h2_rig.execute_ready(self, self.install, self.feeder, self.admin)  # H2: an admitted build, Allow control
        self.cmd, self.attempt = self.sending()

    def sending(self, send_by=timedelta(seconds=30)):
        from . import h2_rig

        return h2_rig.sending(self.install, Appliance.objects.get(pk=self.feeder.pk), send_in=send_by)

    def permitted(self):
        from . import h2_rig

        return {"ok": True, "authority": h2_rig.authority(Appliance.objects.get(pk=self.feeder.pk))}

    def preflight(self, attempt=None, **over):
        a = attempt or self.attempt
        payload = {"attempt_id": str(a.pk), "binding_gen": a.command.binding_gen,
                   "auth_epoch": a.command.auth_epoch, **over}
        return self.ok("appliances.preflight", payload)

    def test_the_bound_connector_gets_the_one_permit(self):
        self.assertEqual(self.preflight(), self.permitted())
        cmd = Command.objects.get(pk=self.cmd.pk)
        self.assertEqual(cmd.permit_attempt, self.attempt.pk)
        self.assertIsNotNone(CommandAttempt.objects.get(pk=self.attempt.pk).preflight_at)
        self.assertEqual(self.preflight(), {"ok": False, "reason": "already_permitted"})

    def test_a_revoke_after_accept_is_authority_changed(self):
        with self.subTest("epoch bump"):
            epoch.bump(self.feeder.pk)
            self.assertEqual(self.preflight(), {"ok": False, "reason": "authority_changed"})
        self.assertIsNone(Command.objects.get(pk=self.cmd.pk).permit_attempt)

    def test_negative_control_the_same_attempt_passes_when_the_epoch_is_unchanged(self):
        """The refusal above is the bump alone: a fresh command captured after it is permitted."""
        epoch.bump(self.feeder.pk)
        _cmd, attempt = self.sending()
        self.assertEqual(self.preflight(attempt), self.permitted())

    def test_values_that_are_not_the_commands_are_authority_changed(self):
        self.assertEqual(self.preflight(auth_epoch=self.cmd.auth_epoch + 1)["reason"], "authority_changed")
        self.assertEqual(self.preflight(binding_gen=self.cmd.binding_gen + 1)["reason"], "authority_changed")

    def test_a_passed_send_by_is_deadline(self):
        CommandAttempt.objects.filter(pk=self.attempt.pk).update(send_by=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.preflight(), {"ok": False, "reason": "deadline"})
        self.assertIsNone(Command.objects.get(pk=self.cmd.pk).permit_attempt)

    def test_a_second_execute_attempt_cant_exist_and_a_settled_command_is_stale(self):
        from django.db import IntegrityError, transaction

        # H2 §6: one claim per command; an execute attempt is only ever the first (the constraint).
        with self.assertRaises(IntegrityError), transaction.atomic():
            CommandAttempt.objects.create(
                attempt_id=uuid.uuid4(), command=self.cmd, n=2, binding_id=self.attempt.binding_id,
                mapping_version=0, transport=common.EXECUTE, outcome="sending", claimed_at=timezone.now(),
                send_by=self.attempt.send_by)
        Command.objects.filter(pk=self.cmd.pk).update(state=common.REFUSED)
        self.assertEqual(self.preflight(), {"ok": False, "reason": "stale_attempt"})
        self.assertEqual(self.preflight(attempt=None, attempt_id=str(uuid.uuid4()))["reason"], "stale_attempt")

    def test_another_connector_or_an_unbound_appliance_is_not_bound(self):
        other = feeder_connector("petkit2", extensions=[])
        resp = self.call("appliances.preflight", {"attempt_id": str(self.attempt.pk),
                                                  "binding_gen": self.cmd.binding_gen,
                                                  "auth_epoch": self.cmd.auth_epoch}, install=other)
        self.assertEqual(resp.json()["result"], {"ok": False, "reason": "not_bound"})
        Binding.objects.filter(appliance_id=self.feeder.pk).update(until=timezone.now())
        self.assertEqual(self.preflight(), {"ok": False, "reason": "not_bound"})

    def test_every_answer_is_a_connector_reason(self):
        import inspect
        import re

        from bdh_sdk import appliances as ap

        reasons = re.findall(r'no\("([a-z_]+)"\)', inspect.getsource(connector_ops.preflight))
        reasons += list(connector_ops._TO_CONNECTOR.values())  # a recorded refusal's answer (H2)
        self.assertIn("_refuse_attempt(", inspect.getsource(connector_ops.preflight))
        self.assertGreaterEqual(len(set(reasons)), 5)
        for reason in reasons:
            self.assertIn(reason, ap.CONNECTOR_REASONS)

    def test_bad_input_is_invalid(self):
        for bad in ({"attempt_id": "x", "binding_gen": 1, "auth_epoch": 0},
                    {"attempt_id": str(self.attempt.pk), "binding_gen": True, "auth_epoch": 0},
                    {"attempt_id": str(self.attempt.pk), "binding_gen": 1, "auth_epoch": -1}):
            self.assertEqual(self.call("appliances.preflight", bad).status_code, 400, bad)


# -- Settings → Connectors ---------------------------------------------------------------------------

class ProposalViewTests(OpsBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)
        self.register(name="Kitchen feeder")
        self.p = ApplianceProposal.objects.get()

    def page(self):
        resp = self.client.get(reverse("appliances_connectors"))
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()

    def stamp(self, html=None, where="found"):
        """The stamp the page's Connect form for ``self.p`` carries (Found, or the Ignored list)."""
        import re

        html = html if html is not None else self.page()
        anchor = (f'id="found-{self.p.pk}"' if where == "found"
                  else f'action="{reverse("appliances_found_connect", args=[self.p.pk])}"')
        start = html.index(anchor) if where == "found" else html.rindex(anchor)
        return re.search(r'name="stamp" value="([0-9a-f]*)"', html[start:]).group(1)

    def test_the_found_row_and_connect_with_an_edited_name(self):
        html = self.page()
        self.assertIn("PetKit found a pet feeder: Kitchen feeder", html)
        self.assertIn('name="appliance_name" value="Kitchen feeder"', html)
        self.assertIn("Connect it to see how it's doing and get its alerts on the hub.", html)
        resp = self.client.post(reverse("appliances_found_connect", args=[self.p.pk]),
                                {"appliance_name": "Feeder Mini", "stamp": self.stamp(html)})
        self.assertEqual(resp.status_code, 302)
        a = Appliance.objects.get()
        self.assertEqual(a.name, "Feeder Mini")
        html = self.page()
        self.assertIn("Feeder Mini is connected to PetKit.", html)
        self.assertNotIn("found a pet feeder", html)
        # Under PetKit's own header: no "Reading from: PetKit" (UX: only when it differs).
        self.assertNotIn("Reading from:", html)

    def test_ignore_then_connect_from_the_ignored_list(self):
        resp = self.client.post(reverse("appliances_found_ignore", args=[self.p.pk]))
        self.assertTrue(resp["Location"].endswith(f"#found-{self.p.pk}"))
        html = self.page()
        # The card stays in place as the note, with Connect there (no toast at the top).
        start = html.index(f'id="found-{self.p.pk}"')
        card = html[start:html.index("</section>", start)]
        self.assertIn("Ignored. It's under “Ignored” below.", card)
        self.assertIn(">Connect</button>", card)
        self.assertNotIn("Ignore</button>", card)
        self.assertNotIn("Ignored Kitchen feeder.", html)
        self.assertNotIn("found a pet feeder", html)
        # The Ignored list is open after an Ignore: its toggle reads ⌄ open, › closed (CSS picks one).
        self.assertIn("<details open><summary><span class=\"when-open\">Ignored (1) ⌄</span>"
                      "<span class=\"when-closed\">Ignored (1) ›</span></summary>", html)
        later = self.page()  # the note is once: a later visit has the list closed and no note
        self.assertNotIn("It's under “Ignored” below.", later)
        self.assertIn("<details><summary>", later)
        self.client.post(reverse("appliances_found_connect", args=[self.p.pk]),
                         {"stamp": self.stamp(later, where="ignored")})
        self.assertEqual(Appliance.objects.get().name, "Kitchen feeder")
        self.assertNotIn("Ignored (1)", self.page())

    def test_connect_from_the_note_after_ignore(self):
        self.client.post(reverse("appliances_found_ignore", args=[self.p.pk]))
        html = self.page()
        self.client.post(reverse("appliances_found_connect", args=[self.p.pk]), {"stamp": self.stamp(html)})
        self.assertEqual(Appliance.objects.get().name, "Kitchen feeder")

    def test_a_bad_name_connects_nothing(self):
        self.client.post(reverse("appliances_found_connect", args=[self.p.pk]),
                         {"appliance_name": "  ", "stamp": self.stamp()})
        self.assertFalse(Appliance.objects.exists())
        self.assertIn("Not connected: Give it a name", self.page())

    def test_guests_and_signed_out_users_get_nothing(self):
        guest = get_user_model().objects.create_user("guest")
        self.client.force_login(guest)
        resp = self.client.post(reverse("appliances_found_connect", args=[self.p.pk]))
        self.assertNotEqual(resp.status_code, 200)
        self.assertFalse(Appliance.objects.exists())
        self.client.logout()
        self.client.post(reverse("appliances_found_ignore", args=[self.p.pk]))
        self.assertFalse(IgnoredProposal.objects.exists())

    def test_connect_again_for_a_fenced_row(self):
        a = connector_ops.connect(self.p.pk, self.admin)
        Appliance.objects.filter(pk=a.pk).update(approved_at=None)
        html = self.page()
        self.assertIn("Added by an older version of the hub. Connect it to keep it up to date.", html)
        self.assertNotIn("Connect it to read it again.", html)
        self.client.post(reverse("appliances_approve", args=[a.key]), {"pk": a.pk})
        self.assertIsNotNone(Appliance.objects.get(pk=a.pk).approved_at)


# -- capabilities ----------------------------------------------------------------------------------

class CapabilityReadsTests(SimpleTestCase):
    """Whether an app is a connector is decided in one place (``broker.remote.capabilities``): no module
    reads ``kind == "connector"`` itself (plan §2.2)."""

    #: The one definition, and the guest seed, which is frozen once released (it may import nothing that
    #: changes) and so inlines the same rule.
    ALLOWED_RAW_KIND = {"broker/remote.py", "hub_settings/guest_seed/v1.py"}

    def test_no_raw_kind_reads_outside_remote(self):
        import re

        root = Path(__file__).resolve().parents[2]
        pattern = re.compile(r"""\[\s*["']kind["']\s*\]\s*==\s*["']connector["']|\.get\(\s*["']kind["']\s*\)\s*==\s*["']connector["']""")
        hits = []
        for path in root.rglob("*.py"):
            rel = path.relative_to(root).as_posix()
            if "/tests/" in f"/{rel}" or "/migrations/" in f"/{rel}" or rel.startswith((".venv", "node_modules")) \
                    or rel in self.ALLOWED_RAW_KIND or "/test_" in f"/{rel}":
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            hits += [f"{rel}:{text[:m.start()].count(chr(10)) + 1}" for m in pattern.finditer(text)]
        self.assertEqual(hits, [])

    def test_the_static_check_catches_a_raw_read(self):
        """Negative control: the pattern matches the reads it bans."""
        import re

        pattern = re.compile(r"""\[\s*["']kind["']\s*\]\s*==\s*["']connector["']|\.get\(\s*["']kind["']\s*\)\s*==\s*["']connector["']""")
        for src in ('m["kind"] == "connector"', "m.get('kind') == 'connector'"):
            self.assertTrue(pattern.search(src), src)
