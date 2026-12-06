"""Provenance on every path that replaces a connector's image (plan §18.2): the publisher is checked
before the supervisor is asked, a change ends the appliances' connector first, and nothing brings it
back; an image the hub hasn't verified can't report."""
import json
from unittest.mock import patch

from django.test import override_settings

from appliances import bindings
from appliances.models import Appliance, Binding, CurrentValue
from broker import catalog, remote, services, supervisor
from broker.models import AppInstall, AuditEntry

from .base import admit, auth, make_install, manifest
from .test_paired_builds import PairedSupervisor
from .test_rebuilds import IMG_A, IMG_B, IMG_C, RebuildTestCase
from .test_supervisor import SUPERVISOR, catalog_data, version

TYPE = "water_heater/1"


@override_settings(**SUPERVISOR)
class AdmitPathTests(RebuildTestCase):
    # A connector's builds are paired with its token (hub M2): only a supervisor that pairs gets them.
    supervisor_class = PairedSupervisor

    def make(self, version_="1.0.0", live=None, publisher="x", **kw):
        m = manifest(id="hello", version=version_, kind="connector", appliance_types=[TYPE], tiles=[], hooks=[],
                     settings=[], settings_pages=[], permissions=["appliances.report"])
        record = make_install("hello", runtime=AppInstall.CONTAINER, version=version_, approved_network="none",
                              manifest=m, requested=["appliances.report"], grants=["appliances.report"], **kw)
        admit(record, IMG_A, publisher=publisher, manifest_image=IMG_A)
        self.sup.seed("hello", version=live or version_, slot=record.slot)
        self.heater = bindings.create_appliance("heater", record, TYPE, "Water heater")
        return record

    def fetch(self, install, **kw):
        # Like remote.fetch_manifest: the manifest is verified against the image that runs now.
        super().fetch(install, **kw)
        AppInstall.objects.filter(pk=install.pk).update(manifest_image=self.sup.state[install.app_id]["image"])

    def publish_from(self, repo, *versions):
        for v in versions:  # a connector build asks for what the install already holds
            v["permissions"] = ["appliances.report"]
        data = catalog_data(*versions)
        data["apps"]["hello"]["repo"] = repo
        self.served = data
        self.sup.catalog = {v["version"]: v["image"] for v in versions}  # the supervisor's catalog agrees
        catalog.refresh(force=True)

    def watch_puts(self):
        """What the heater's connector was each time the supervisor was asked to change the image."""
        seen = []
        real = supervisor.put_app

        def put(*a, **k):
            seen.append(bindings.active(self.heater) is not None)
            return real(*a, **k)

        patcher = patch.object(supervisor, "put_app", side_effect=put)
        patcher.start()
        self.addCleanup(patcher.stop)
        return seen

    def unbinds(self):
        return AuditEntry.objects.filter(app_id="hello", op="appliance_unbind").count()

    # -- update_build (same version, new digest) ---------------------------------------------------

    def test_a_new_build_from_the_same_publisher_keeps_the_connector(self):
        self.publish_from("x/y", version("1.0.0", image=IMG_B))
        record = self.make()
        self.sup.offer()
        services.update_build("hello")
        record.refresh_from_db()
        self.assertEqual((record.publisher, record.admitted_image), ("x", IMG_B))
        self.assertIsNotNone(bindings.active(self.heater))
        self.assertEqual(self.unbinds(), 0)

    def test_the_first_known_publisher_is_recorded_not_a_change(self):
        self.publish_from("x/y", version("1.0.0", image=IMG_B))
        record = self.make(publisher="")
        self.sup.offer()
        services.update_build("hello")
        record.refresh_from_db()
        self.assertEqual(record.publisher, "x")
        self.assertIsNotNone(bindings.active(self.heater))
        self.assertEqual(self.unbinds(), 0)

    def test_a_new_publisher_ends_the_connector_before_the_supervisor_is_asked(self):
        self.publish_from("someoneelse/y", version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()
        seen = self.watch_puts()
        services.update_build("hello")
        self.assertTrue(seen)
        self.assertEqual(set(seen), {False})
        ended = Binding.objects.get(appliance=self.heater)
        self.assertEqual(ended.ended, Binding.PUBLISHER_CHANGED)
        self.assertEqual(AppInstall.objects.get().publisher, "someoneelse")

    def test_a_catalog_naming_no_publisher_is_ambiguous_and_ends_it(self):
        self.publish_from("", version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()
        services.update_build("hello")
        self.assertIsNone(bindings.active(self.heater))

    def test_a_failed_build_after_a_publisher_change_never_brings_it_back(self):
        self.publish_from("someoneelse/y", version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()
        self.sup.outcome = "verify"
        with self.assertRaises(services.InstallFailed):
            services.update_build("hello")
        self.assertIsNone(bindings.active(self.heater))
        bindings.reconcile()
        bindings.reconnect_due()
        bindings.reconnect_after_install(AppInstall.objects.get())
        self.assertIsNone(bindings.active(self.heater))
        self.assertEqual(Binding.objects.filter(appliance=self.heater).count(), 1)
        # The rollback gate says so too: an image rollback would need it connected again first.
        self.assertEqual(bindings.check(), ["heater: no connector"])

    # -- upgrade (new version) -----------------------------------------------------------------------

    def test_an_upgrade_from_the_same_publisher_keeps_the_connector(self):
        self.publish_from("x/y", version("1.1.0", image=IMG_C), version("1.0.0", image=IMG_A))
        record = self.make()
        entry = catalog.find("hello", "1.1.0")
        services.upgrade(record, entry, wait=False)
        self.assertIsNotNone(bindings.active(self.heater))
        row = AppInstall.objects.get()
        # Staged, not admitted: the hub talks to the new image once its manifest was verified against it.
        self.assertEqual((row.pending_image, row.admitted_image), (IMG_C, IMG_A))
        AppInstall.objects.filter(pk=row.pk).update(manifest_image=IMG_C)  # the manifest fetch, later
        self.assertEqual(bindings.admit_running(row), "admitted")
        self.assertEqual(AppInstall.objects.get().admitted_image, IMG_C)
        self.assertIsNotNone(bindings.active(self.heater))

    def test_an_upgrade_to_another_publisher_ends_it_before_the_supervisor_is_asked(self):
        self.publish_from("someoneelse/y", version("1.1.0", image=IMG_C), version("1.0.0", image=IMG_A))
        record = self.make()
        seen = self.watch_puts()
        services.upgrade(record, catalog.find("hello", "1.1.0"), wait=False)
        self.assertEqual(set(seen), {False})
        self.assertIsNone(bindings.active(self.heater))

    def test_an_upgrade_from_an_unadmitted_entry_is_ambiguous(self):
        """A plain dict (no catalog read named its publisher) can't vouch for anything."""
        self.publish_from("x/y", version("1.1.0", image=IMG_C), version("1.0.0", image=IMG_A))
        record = self.make()
        services.upgrade(record, dict(catalog.find("hello", "1.1.0")), wait=False)
        self.assertIsNone(bindings.active(self.heater))

    # -- reports while the image is changing ------------------------------------------------------------

    def report(self, record):
        return self.client.post("/_broker/rpc/appliances.report",
                                json.dumps({"key": "heater", "values": {"hot_water_pct": 80}}),
                                content_type="application/json", SERVER_PORT="8099", HTTP_AUTHORIZATION=auth(record))

    def test_an_image_the_hub_has_not_verified_cannot_report(self):
        self.publish_from("x/y", version("1.0.0", image=IMG_A))
        record = self.make()
        with patch.object(remote, "live_image", return_value=IMG_A):
            self.assertEqual(self.report(record).status_code, 200)
        # The supervisor rebuilt it (or the update is still under way): the live image isn't the one the
        # manifest was verified against, so the old token and binding vouch for nothing.
        with patch.object(remote, "live_image", return_value=IMG_B):
            self.assertEqual(self.report(record).status_code, 404)
        self.assertEqual(CurrentValue.objects.filter(appliance__key="heater").count(), 1)

    def test_a_report_after_a_publisher_change_is_not_found(self):
        self.publish_from("someoneelse/y", version("1.0.0", image=IMG_B))
        record = self.make()
        self.sup.offer()
        services.update_build("hello")
        record.refresh_from_db()
        with patch.object(remote, "live_image", return_value=record.manifest_image):
            self.assertEqual(self.report(record).status_code, 404)
        self.assertFalse(Appliance.objects.get().bindings.filter(until__isnull=True).exists())

    # -- the supervisor rebuilt it on its own, then the hub refreshed the manifest ----------------------

    def rebuilt_and_refreshed(self, record, image=IMG_B):
        from django.db import connections

        from hub import guest_access

        def fetched(install, **_kw):
            AppInstall.objects.filter(pk=install.pk).update(manifest_image=image)
            install.manifest_image = image

        self.sup.state["hello"]["image"] = image  # the supervisor runs it now
        catalog._by_image_forced.clear()
        with patch.object(guest_access, "needs_verify", return_value={"hello"}), \
                patch.object(remote, "fetch_manifest", side_effect=fetched), \
                patch.object(remote, "installs_changed"), patch.object(connections, "close_all"):
            remote._verify("hello")
        record.refresh_from_db()

    def test_a_supervisor_rebuild_from_the_same_publisher_is_admitted_on_the_manifest_refresh(self):
        self.publish_from("x/y", version("1.0.0", image=IMG_B))
        record = self.make()
        self.rebuilt_and_refreshed(record)
        self.assertEqual((record.admitted_image, record.publisher), (IMG_B, "x"))
        self.assertIsNotNone(bindings.active(self.heater))
        self.assertEqual(self.unbinds(), 0)

    def test_a_supervisor_rebuild_from_another_publisher_ends_the_connector(self):
        self.publish_from("someoneelse/y", version("1.0.0", image=IMG_B))
        record = self.make()
        self.rebuilt_and_refreshed(record)
        self.assertIsNone(bindings.active(self.heater))
        self.assertEqual(Binding.objects.get(appliance=self.heater).ended, Binding.PUBLISHER_CHANGED)

    def test_a_rebuild_the_catalog_does_not_list_is_held_not_admitted(self):
        self.publish_from("x/y", version("1.0.0", image=IMG_A))
        record = self.make()
        self.rebuilt_and_refreshed(record, image=IMG_C)
        self.assertEqual(record.admitted_image, IMG_A)
        self.assertFalse(bindings.admitted(record))
        with patch.object(remote, "live_image", return_value=IMG_C):
            self.assertEqual(self.report(record).status_code, 404)
        self.assertIsNotNone(bindings.active(self.heater))

    def test_a_held_image_is_audited_once_per_image_not_on_every_pass(self):
        self.publish_from("x/y", version("1.0.0", image=IMG_A))
        record = self.make()
        self.sup.state["hello"]["image"] = IMG_C
        AppInstall.objects.filter(pk=record.pk).update(manifest_image=IMG_C)
        for _ in range(3):  # the worker's housekeeping tries again on every pass
            self.assertEqual(bindings.admit_running(AppInstall.objects.get(pk=record.pk)), bindings.HELD)
        held = AuditEntry.objects.filter(app_id="hello", op="apps.admit", allowed=False)
        self.assertEqual(held.count(), 1)
        self.sup.state["hello"]["image"] = IMG_B
        AppInstall.objects.filter(pk=record.pk).update(manifest_image=IMG_B)  # another unlisted image
        bindings.admit_running(AppInstall.objects.get(pk=record.pk))
        bindings.admit_running(AppInstall.objects.get(pk=record.pk))
        self.assertEqual(held.count(), 2)

    def test_a_failed_upgrade_keeps_the_old_admission_then_a_retry_admits(self):
        self.publish_from("x/y", version("1.0.0", image=IMG_B))
        record = self.make()
        self.sup.offer()
        self.sup.outcome = "verify"
        with self.assertRaises(services.InstallFailed):
            services.update_build("hello")
        record.refresh_from_db()
        self.assertEqual((record.manifest_image, record.admitted_image), (IMG_A, IMG_A))
        self.assertTrue(bindings.admitted(record))
        self.assertIsNotNone(bindings.active(self.heater))
        self.sup.outcome = "ok"
        self.sup.offer()
        services.update_build("hello")
        record.refresh_from_db()
        self.assertEqual(record.admitted_image, IMG_B)
        self.assertIsNotNone(bindings.active(self.heater))

    # -- a restart (a deploy, a supervisor or connector start) changes nothing ------------------------

    def test_a_restart_keeps_every_connector_with_no_note_audit_or_alert(self):
        """Class test for restarts: every startup path (the worker's first tick with its reconcile and
        housekeeping, the connector coming up and its manifest being verified again, the admission retry)
        leaves an existing connector exactly as it was: same binding, no "no connector" audit, no
        publisher note, no incident and no push. The weekly summary is the one send that doesn't depend
        on a restart: it is due on Sunday evenings whatever happens, so its clock is pinned here (the test
        must not pass or fail by the day it runs) and both sides are checked: out of its window a restart
        sends nothing; in it the only send is that week's one summary, never a second for a restart."""
        from datetime import datetime
        from datetime import timezone as dt_timezone

        from appliances import outbox, worker
        from appliances.models import Delivery, Incident
        from appliances.tests.base import approved_mapping

        class Idle:
            def __init__(self, mapping):
                self.version, self.binding_id = mapping.version, getattr(mapping, "binding_id", None)

            def start(self):
                pass

            def stop(self):
                pass

            def stuck(self):
                return False

        def restart_twice(summary_at):
            real = outbox.weekly_summary
            for _ in range(2):  # the hub restarts twice in a row
                manager = worker.Manager(runner=Idle)
                with patch("django.db.close_old_connections"), \
                        patch.object(outbox, "weekly_summary", lambda now: real(summary_at)):
                    manager.once()
                    manager.housekeeping(force=True)
                self.rebuilt_and_refreshed(record, image=IMG_A)  # the connector came up on the same image
                bindings.admit_due()
                bindings.reconnect_due()

        self.publish_from("x/y", version("1.0.0", image=IMG_A))
        record = self.make()
        approved_mapping(self.heater)
        before = bindings.active(self.heater)
        audits = AuditEntry.objects.count()
        wednesday_noon = datetime(2026, 12, 2, 12, tzinfo=outbox.site_tz())
        sunday_evening = datetime(2026, 12, 6, outbox.SUMMARY_HOUR + 1, tzinfo=outbox.site_tz())
        self.assertNotEqual(wednesday_noon.weekday(), outbox.SUMMARY_DAY)
        self.assertEqual(sunday_evening.weekday(), outbox.SUMMARY_DAY)
        restart_twice(wednesday_noon.astimezone(dt_timezone.utc))
        after = bindings.active(self.heater)
        self.assertIsNotNone(after)
        self.assertEqual(after.pk, before.pk)
        self.assertEqual(Binding.objects.filter(appliance=self.heater).count(), 1)
        self.assertEqual(self.unbinds(), 0)
        self.assertEqual(AuditEntry.objects.count(), audits)
        self.assertEqual(bindings.publisher_lost(record), [])
        self.assertEqual(Incident.objects.count(), 0)
        self.assertEqual(Delivery.objects.count(), 0)
        self.assertNotEqual(Appliance.objects.get(pk=self.heater.pk).headline, bindings.NO_CONNECTOR)
        # Sunday evening: the week's summary, once, and nothing else.
        restart_twice(sunday_evening.astimezone(dt_timezone.utc))
        self.assertEqual(list(Delivery.objects.values_list("reason", "incident")), [("summary", None)])
        self.assertEqual(Incident.objects.count(), 0)
        self.assertEqual(bindings.active(self.heater).pk, before.pk)