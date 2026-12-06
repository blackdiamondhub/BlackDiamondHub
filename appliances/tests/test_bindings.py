"""Bindings: which connector reads an appliance, and what happens when that changes (design §12.2)."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

from appliances import bindings, outbox, rules
from appliances.models import (CANCELLED, OPEN, PENDING, RESOLVED, Appliance, Binding, Delivery, Incident,
                               Mapping)
from broker import catalog, services
from broker.models import AppInstall, AuditEntry
from broker.tests.base import make_install, manifest

from .base import SPEC, TYPE, appliance, approved_mapping, connector_install, supervisor_runs_admitted

DIGEST_A = "ghcr.io/blackdiamondhub/econet@sha256:" + "a" * 64
DIGEST_B = "ghcr.io/blackdiamondhub/econet@sha256:" + "b" * 64


def container_connector(app_id="econet", publisher="blackdiamondhub", image=DIGEST_A, types=(TYPE,)):
    """A connector the hub can vouch for: a container whose manifest was verified against the image the
    catalog admitted, from ``publisher``."""
    m = manifest(id=app_id, name="EcoNet", kind="connector", appliance_types=list(types), tiles=[], hooks=[],
                 settings=[], settings_pages=[], permissions=["appliances.report"])
    return make_install(app_id, manifest=m, runtime=AppInstall.CONTAINER, manifest_fetched_at=timezone.now(),
                        manifest_image=image, publisher=publisher, admitted_image=image)


def uninstall_row(install):
    """What ``services.uninstall`` (keep) does to the database, without a supervisor."""
    bindings.unbind_all(install, Binding.UNINSTALL)
    bindings.release(install)
    install.delete()


def legacy_appliance(install, key, name):
    """An appliance the previous image wrote: the shadow column set, no binding rows."""
    return Appliance.objects.create(key=key, name=name, type=TYPE, legacy_install=install)


def admitted(publisher, image=DIGEST_B):
    entry = catalog.Admitted({"version": "2.0.0", "image": image})
    entry.publisher = publisher
    return entry


class KeyTests(TestCase):
    def test_a_new_appliance_is_read_by_its_connector_from_the_start(self):
        install = connector_install()
        heater = appliance(install)
        b = bindings.active(heater)
        self.assertEqual((b.install_id, b.app_id, b.approval, b.contract), (install.pk, "econet", Binding.ADDED, TYPE))
        self.assertEqual(Appliance.objects.get().legacy_install_id, install.pk)

    def test_a_key_any_appliance_has_is_refused_with_or_without_a_connector(self):
        install = connector_install()
        heater = appliance(install)
        with self.assertRaises(bindings.KeyTaken):
            appliance(install)
        bindings.end(heater, Binding.UNINSTALL)
        with self.assertRaisesMessage(bindings.KeyTaken, "Another appliance has this id."):
            appliance(install)
        Appliance.objects.filter(pk=heater.pk).update(remove_requested_at=timezone.now())
        with self.assertRaises(bindings.KeyTaken):
            appliance(install)
        self.assertEqual(Appliance.objects.count(), 1)

    def test_the_database_allows_one_active_binding_per_appliance(self):
        install = connector_install()
        heater = appliance(install)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Binding.objects.create(appliance=heater, install=install, app_id="econet", contract=TYPE,
                                   since=timezone.now(), approval=Binding.ADMIN)

    def test_an_active_binding_names_an_install(self):
        heater = appliance(connector_install())
        with self.assertRaises(IntegrityError), transaction.atomic():
            Binding.objects.filter(appliance=heater).update(install=None)

    def test_deleting_an_install_row_keeps_ended_bindings_as_history(self):
        install = connector_install()
        heater = appliance(install)
        uninstall_row(install)
        b = Binding.objects.get(appliance=heater)
        self.assertEqual((b.install_id, b.app_id, b.ended), (None, "econet", Binding.UNINSTALL))


class UnbindTests(TestCase):
    """Uninstalling a connector leaves its appliances with no connector: nothing alerts, nothing is lost."""

    def setUp(self):
        patcher = mock.patch("appliances.worker.nudge")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.install = connector_install()
        self.heater = appliance(self.install)
        self.mapping = approved_mapping(self.heater)
        now = timezone.now()
        self.incident = Incident.objects.create(appliance=self.heater, family="offline", severity="problem",
                                                headline="Offline", opened_at=now)
        self.delivery = Delivery.objects.create(incident=self.incident, key=f"inc:{self.incident.pk}:phone:1",
                                                reason="open", title="t", message="m", due_at=now)

    def test_uninstall_keeps_readings_mapping_and_history_and_quiets_incidents(self):
        ended = bindings.unbind_all(self.install, Binding.UNINSTALL)
        self.assertEqual([a.key for a in ended], ["heater"])
        self.assertIsNone(bindings.active(self.heater))
        self.assertTrue(Mapping.objects.filter(appliance=self.heater, version=1).exists())
        self.incident.refresh_from_db()
        self.assertEqual(self.incident.state, RESOLVED)
        self.assertIn("No connector", str(self.incident.evidence))
        self.delivery.refresh_from_db()
        self.assertEqual(self.delivery.status, CANCELLED)
        self.assertIsNone(Appliance.objects.get().legacy_install_id)
        self.assertTrue(AuditEntry.objects.filter(op="appliance_unbind", app_id="econet").exists())
        a = Appliance.objects.get()
        self.assertEqual(a.verdict, "unknown")

    def test_an_appliance_with_no_connector_never_opens_incidents(self):
        bindings.unbind_all(self.install, Binding.UNINSTALL)
        a = Appliance.objects.get()
        now = timezone.now()
        for step in range(3):
            rules.evaluate(a, now + timedelta(hours=step))
            rules.tick(now + timedelta(hours=step))
        self.assertFalse(Incident.objects.filter(appliance=a, state__in=(OPEN,)).exists())
        self.assertFalse(Delivery.objects.filter(status=PENDING).exists())

    def test_ending_twice_is_harmless(self):
        bindings.unbind_all(self.install, Binding.UNINSTALL)
        self.assertEqual(bindings.unbind_all(self.install, Binding.UNINSTALL), [])
        self.assertIsNone(bindings.end(self.heater, Binding.REMOVED))
        self.assertEqual(Binding.objects.count(), 1)


class ReconnectTests(TestCase):
    """Only a reinstall of the same catalog app from the same verified publisher reconnects by itself."""

    databases = {"default", "history"}

    def setUp(self):
        patcher = mock.patch("appliances.worker.nudge")
        patcher.start()
        self.addCleanup(patcher.stop)
        supervisor_runs_admitted(self)  # the new image answers SPEC
        self.first = container_connector()
        self.heater = appliance(self.first)
        self.assertEqual(bindings.active(self.heater).publisher, "blackdiamondhub")
        uninstall_row(self.first)

    def test_same_app_same_publisher_reconnects(self):
        again = container_connector(image=DIGEST_B)
        self.assertEqual([a.key for a in bindings.reconnect_after_install(again)], ["heater"])
        b = bindings.active(self.heater)
        self.assertEqual((b.install_id, b.approval), (again.pk, Binding.REINSTALL))
        self.assertEqual(bindings.reconnect_after_install(again), [])  # idempotent

    def test_another_publisher_does_not(self):
        again = container_connector(publisher="someoneelse")
        self.assertEqual(bindings.reconnect_after_install(again), [])
        self.assertIsNone(bindings.active(self.heater))

    def test_an_unverified_image_does_not(self):
        again = container_connector()
        AppInstall.objects.filter(pk=again.pk).update(admitted_image=DIGEST_B)
        again.refresh_from_db()
        self.assertEqual(bindings.reconnect_after_install(again), [])
        self.assertIsNone(bindings.active(self.heater))

    def test_another_app_serving_the_type_does_not(self):
        other = container_connector(app_id="rheem")
        self.assertEqual(bindings.reconnect_after_install(other), [])
        self.assertIsNone(bindings.active(self.heater))
        self.assertEqual([i.app_id for i in bindings.candidates(self.heater)], ["rheem"])

    def test_a_type_no_longer_listed_does_not(self):
        again = container_connector(types=("heat_pump/1",))
        self.assertEqual(bindings.reconnect_after_install(again), [])

    def test_an_appliance_being_removed_does_not(self):
        Appliance.objects.filter(pk=self.heater.pk).update(remove_requested_at=timezone.now())
        self.assertEqual(bindings.reconnect_after_install(container_connector()), [])

    def test_a_binding_from_before_the_hub_knew_publishers_does_not(self):
        Binding.objects.update(publisher="")  # the backfill's: unknown
        self.assertEqual(bindings.reconnect_after_install(container_connector()), [])

    def test_the_housekeeping_retry_reconnects_once_the_manifest_is_verified(self):
        again = container_connector()
        AppInstall.objects.filter(pk=again.pk).update(manifest_image=None)
        self.assertEqual(bindings.reconnect_due(), [])
        AppInstall.objects.filter(pk=again.pk).update(manifest_image=DIGEST_A)
        self.assertEqual([a.key for a in bindings.reconnect_due()], ["heater"])


class StageAndAdmitTests(TestCase):
    """Every image-replacing path: a publisher change ends the bindings before the new image is asked

    databases = {"default", "history"}
    for (``stage_image``), and the hub talks to a replaced image only once it admitted the image that
    actually runs (``admit_running``), with the publisher the catalog lists for that very build."""

    def setUp(self):
        patcher = mock.patch("appliances.worker.nudge")
        patcher.start()
        self.addCleanup(patcher.stop)
        supervisor_runs_admitted(self, answer_mapping=False)
        self.install = container_connector()
        self.heater = appliance(self.install)

    def run_image(self, image=DIGEST_B):
        """The manifest was verified against ``image`` (an update finished, or the supervisor rebuilt it)."""
        AppInstall.objects.filter(pk=self.install.pk).update(manifest_image=image)
        self.install.refresh_from_db()

    def listed(self, publisher, image=DIGEST_B):
        return mock.patch.object(catalog, "by_image", return_value=admitted(publisher, image))

    def test_same_publisher_keeps_the_connector(self):
        self.assertEqual(bindings.stage_image(self.install, admitted("blackdiamondhub")), [])
        self.run_image()
        self.assertEqual(bindings.admit_running(self.install), "admitted")
        self.assertIsNotNone(bindings.active(self.heater))
        row = AppInstall.objects.get()
        self.assertEqual((row.admitted_image, row.pending_image), (DIGEST_B, ""))
        self.assertTrue(bindings.admitted(row))

    def test_unknown_before_records_it_and_is_not_a_change(self):
        AppInstall.objects.update(publisher="")
        self.install.refresh_from_db()
        self.assertEqual(bindings.stage_image(self.install, admitted("blackdiamondhub")), [])
        self.run_image()
        bindings.admit_running(self.install)
        self.assertIsNotNone(bindings.active(self.heater))
        self.assertEqual(AppInstall.objects.get().publisher, "blackdiamondhub")
        self.assertFalse(AuditEntry.objects.filter(op="appliance_unbind").exists())

    def test_a_different_publisher_ends_its_bindings_first(self):
        ended = bindings.stage_image(self.install, admitted("someoneelse"))
        self.assertEqual([a.key for a in ended], ["heater"])
        self.assertEqual(Binding.objects.get().ended, Binding.PUBLISHER_CHANGED)
        self.assertEqual([a.key for a in bindings.publisher_lost(self.install)], ["heater"])

    def test_an_ambiguous_entry_ends_them_too(self):
        for entry in (admitted(""), {"version": "2.0.0", "image": DIGEST_B}):
            Binding.objects.all().delete()
            Appliance.objects.all().delete()
            heater = appliance(self.install)
            self.assertEqual([a.key for a in bindings.stage_image(self.install, entry)], ["heater"])
            self.assertIsNone(bindings.active(heater))

    def test_a_failed_update_keeps_the_old_admission_and_never_brings_an_ended_binding_back(self):
        bindings.stage_image(self.install, admitted("someoneelse"))
        # The update failed: the old image still runs and its manifest is the verified one.
        row = AppInstall.objects.get()
        self.assertEqual((row.manifest_image, row.admitted_image, row.publisher), (DIGEST_A, DIGEST_A, "blackdiamondhub"))
        self.assertTrue(bindings.admitted(row))
        bindings.stage_image(self.install, admitted("blackdiamondhub"))  # a retry, or a rollback of it
        self.assertIsNone(bindings.active(self.heater))
        self.assertEqual(bindings.reconcile(), [])
        self.assertIsNone(bindings.active(self.heater))

    def test_a_failed_update_then_a_retry_of_the_same_publisher(self):
        bindings.stage_image(self.install, admitted("blackdiamondhub"))
        self.assertTrue(bindings.admitted(AppInstall.objects.get()))  # failed: old admission stays
        self.assertIsNotNone(bindings.active(self.heater))
        bindings.stage_image(self.install, admitted("blackdiamondhub"))
        self.run_image()
        self.assertEqual(bindings.admit_running(self.install), "admitted")
        self.assertIsNotNone(bindings.active(self.heater))

    def test_an_image_the_supervisor_rebuilt_from_the_same_publisher_is_admitted(self):
        self.run_image()  # no staging: the supervisor applied a rebuild on its own
        self.assertFalse(bindings.admitted(self.install))  # not before the hub decided
        with self.listed("blackdiamondhub"):
            self.assertEqual(bindings.admit_running(self.install), "admitted")
        self.assertTrue(bindings.admitted(AppInstall.objects.get()))
        self.assertIsNotNone(bindings.active(self.heater))

    def test_a_rebuild_from_another_publisher_ends_the_bindings(self):
        self.run_image()
        with self.listed("someoneelse"):
            self.assertEqual(bindings.admit_running(self.install), "admitted")
        self.assertIsNone(bindings.active(self.heater))
        self.assertEqual(Binding.objects.get().ended, Binding.PUBLISHER_CHANGED)

    def test_an_unlisted_image_or_an_unreadable_catalog_is_held_and_retried(self):
        self.run_image()
        with mock.patch.object(catalog, "by_image", return_value=None):
            self.assertEqual(bindings.admit_running(self.install), bindings.HELD)
        with mock.patch.object(catalog, "by_image", side_effect=catalog.CatalogError("down")):
            self.assertEqual(bindings.admit_due(), [])
        self.assertFalse(bindings.admitted(AppInstall.objects.get()))
        self.assertIsNotNone(bindings.active(self.heater))  # held, not ended: readings just go stale
        self.assertFalse(bindings.serves(AppInstall.objects.get(), TYPE))
        with self.listed("blackdiamondhub"):
            self.assertEqual(bindings.admit_due(), ["econet"])
        self.assertTrue(bindings.admitted(AppInstall.objects.get()))

    def test_outbound_calls_refuse_an_image_not_admitted(self):
        from appliances import connector

        self.run_image()
        with mock.patch("broker.remote.signed_request") as req, self.assertRaises(connector.ConnectorError):
            connector.mapping(self.install)
        req.assert_not_called()

    def test_bind_candidates_are_admitted_connectors_only(self):
        other = container_connector(app_id="rheem", image=DIGEST_B)
        plain = make_install("hello", manifest=manifest(id="hello", appliance_types=[TYPE], tiles=[], hooks=[],
                                                        settings=[], settings_pages=[]),
                             manifest_fetched_at=timezone.now())
        bindings.end(self.heater, Binding.UNINSTALL)
        self.assertEqual([i.app_id for i in bindings.candidates(self.heater)], ["econet", "rheem"])
        AppInstall.objects.filter(pk=other.pk).update(manifest_image=DIGEST_A)  # running something else
        self.assertEqual([i.app_id for i in bindings.candidates(self.heater)], ["econet"])
        self.assertNotIn(plain.app_id, [i.app_id for i in bindings.candidates(self.heater)])


class BindTests(TestCase):
    """An admin connects an appliance with no connector, or moves it to another connector."""

    databases = {"default", "history"}

    def setUp(self):
        patcher = mock.patch("appliances.worker.nudge")
        patcher.start()
        self.addCleanup(patcher.stop)
        supervisor_runs_admitted(self)
        self.admin = get_user_model().objects.create_user("admin", is_staff=True)
        self.old = connector_install()
        self.heater = appliance(self.old)
        approved_mapping(self.heater)
        self.new = container_connector(app_id="rheem")

    def token(self, spec=SPEC):
        return bindings.preview_token(Appliance.objects.get(pk=self.heater.pk), self.new, spec)

    def test_moves_it_and_keeps_the_mapping_when_the_spec_is_the_same(self):
        b, review = bindings.bind("heater", "rheem", by=self.admin, token=self.token(), spec=SPEC)
        self.assertTrue(review["kept"])
        self.assertEqual((b.install_id, b.approval, b.approved_by), (self.new.pk, Binding.ADMIN, self.admin))
        ended = Binding.objects.exclude(pk=b.pk).get()
        self.assertEqual(ended.ended, Binding.REBIND)
        self.assertIsNotNone(Mapping.objects.get().approved_at)

    def test_a_changed_spec_needs_the_mapping_reviewed(self):
        spec = dict(SPEC, roles=dict(SPEC["roles"], upper_temp=dict(SPEC["roles"]["upper_temp"], match="other")))
        _, review = bindings.bind("heater", "rheem", by=self.admin, token=self.token(spec), spec=spec)
        self.assertFalse(review["kept"])
        self.assertIsNone(Mapping.objects.get().approved_at)

    def test_the_review_never_says_the_sources_stay_the_same_when_the_mapping_needs_review(self):
        from appliances.views import _compare

        heater = Appliance.objects.get(pk=self.heater.pk)
        same = {r["label"]: r["after"] for r in _compare(heater, self.new, SPEC, timezone.now())["rows"]}
        self.assertEqual(same["Reads from"], [{"text": "Same", "flag": ""}])
        spec = dict(SPEC, roles=dict(SPEC["roles"], upper_temp=dict(SPEC["roles"]["upper_temp"], match="other")))
        changed = {r["label"]: r["after"] for r in _compare(heater, self.new, spec, timezone.now())["rows"]}
        self.assertEqual(changed["Reads from"], [{"text": "Mapping needs review", "flag": "warn"}])

    def test_a_newly_required_role_that_isnt_mapped_needs_review(self):
        spec = dict(SPEC, roles=dict(SPEC["roles"], lower_temp={"domain": "sensor", "match": "lower",
                                                                "required": True, "help": ""}))
        self.assertFalse(bindings.review_mapping(Mapping.objects.get(), spec)["kept"])

    def test_a_stale_preview_is_refused_and_nothing_changes(self):
        token = self.token()
        Mapping.objects.update(version=2)  # the mapping was approved again meanwhile
        with self.assertRaisesMessage(bindings.BindError, "stale"):
            bindings.bind("heater", "rheem", by=self.admin, token=token, spec=SPEC)
        self.assertEqual(bindings.active(self.heater).install_id, self.old.pk)

    def test_a_preview_of_another_spec_is_refused(self):
        token = self.token()
        spec = dict(SPEC, freshness={"upper_temp": 60})
        with self.assertRaisesMessage(bindings.BindError, "stale"):
            bindings.bind("heater", "rheem", by=self.admin, token=token, spec=spec)

    def test_a_missing_token_is_refused(self):
        with self.assertRaisesMessage(bindings.BindError, "stale"):
            bindings.bind("heater", "rheem", by=self.admin, token="", spec=SPEC)

    def test_an_appliance_being_removed_is_refused(self):
        token = self.token()
        Appliance.objects.update(remove_requested_at=timezone.now())
        with self.assertRaisesMessage(bindings.BindError, "removing"):
            bindings.bind("heater", "rheem", by=self.admin, token=token, spec=SPEC)

    def test_an_app_that_doesnt_read_the_type_is_refused(self):
        make_install("hello")
        token = bindings.preview_token(self.heater, AppInstall.objects.get(app_id="hello"), SPEC)
        with self.assertRaisesMessage(bindings.BindError, "not_a_connector"):
            bindings.bind("heater", "hello", by=self.admin, token=token, spec=SPEC)


class UninstallTokenTests(TestCase):
    """The uninstall form's token: what it listed, for this very install."""

    databases = {"default", "history"}  # a Remove asks the history database first

    def setUp(self):
        patcher = mock.patch("appliances.worker.nudge")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.install = connector_install()

    def test_a_missing_token_is_refused(self):
        appliance(self.install)
        for token in ("", None):
            with self.assertRaises(services.UninstallStale):
                services.uninstall("econet", expect=token)
        self.assertTrue(AppInstall.objects.exists())
        self.assertIsNotNone(bindings.active(Appliance.objects.get()))

    def test_a_token_from_before_an_appliance_was_added_is_refused(self):
        token = bindings.uninstall_token(self.install)
        appliance(self.install)
        with self.assertRaises(services.UninstallStale):
            services.uninstall("econet", expect=token, appliances=services.REMOVE)
        self.assertTrue(Appliance.objects.exists())

    def test_an_empty_list_token_from_a_previous_install_is_refused(self):
        token = bindings.uninstall_token(self.install)
        AppInstall.objects.filter(pk=self.install.pk).delete()
        connector_install()
        with self.assertRaises(services.UninstallStale):
            services.uninstall("econet", expect=token)
        self.assertTrue(AppInstall.objects.exists())

    def test_the_current_token_uninstalls(self):
        appliance(self.install)
        result = services.uninstall("econet", expect=bindings.uninstall_token(self.install))
        self.assertEqual(result["appliances"]["kept"], ["heater"])


class ReconcileTests(TestCase):
    """The previous image may run on this schema (a rollback): it writes only the old column."""

    def setUp(self):
        patcher = mock.patch("appliances.worker.nudge")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.install = connector_install()

    def test_an_appliance_the_previous_image_created_gets_a_binding(self):
        a = Appliance.objects.create(key="heater", type=TYPE, name="Water heater", legacy_install=self.install)
        self.assertEqual(bindings.check(), ["heater: no connector"])
        self.assertEqual(len(bindings.reconcile()), 1)
        b = bindings.active(a)
        self.assertEqual((b.install_id, b.approval, b.publisher), (self.install.pk, Binding.BACKFILL, ""))
        self.assertEqual(bindings.check(), [])
        self.assertEqual(bindings.reconcile(), [])

    def test_an_ended_binding_is_never_brought_back(self):
        heater = appliance(self.install)
        bindings.end(heater, Binding.UNINSTALL)
        Appliance.objects.update(legacy_install=self.install)  # the previous image wrote the old column
        bindings.reconcile()
        self.assertIsNone(bindings.active(heater))
        self.assertIsNone(Appliance.objects.get().legacy_install_id)

    def test_the_shadow_follows_the_active_binding(self):
        heater = appliance(self.install)
        other = connector_install("rheem")
        Appliance.objects.update(legacy_install=other)
        bindings.reconcile()
        self.assertEqual(Appliance.objects.get().legacy_install_id, self.install.pk)
        self.assertEqual(bindings.active(heater).install_id, self.install.pk)
