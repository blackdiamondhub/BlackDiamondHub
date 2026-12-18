"""Migrations 0004-0006 and 0009 and rollback compatibility (plan §2.3, §2.5, §12.4).

Release A keeps the previous image (milestone 1) working on its schema: that image still writes
``appliances_appliance.install_id`` and deletes rows without knowing ``appliances_binding``. These tests
run the real migrations, then write the way the previous image does, in raw SQL.
"""
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

BEFORE = [("appliances", "0003_install_protect"), ("broker", "0009_settings_pending")]
# The deploy migrates the broker to its latest schema: the live models below query every column.
AFTER = [("appliances", "0006_remove_confirmed"), ("broker", "0017_ha_image_log_since_waiver_path")]


def _latest():
    """The schema a deploy runs (every app at its leaf): the tests that use the live models need it, and the
    previous image's raw SQL below must still work on it (M5 0012 adds Appliance columns with defaults)."""
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate(executor.loader.graph.leaf_nodes())


def _migrate(targets):
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate(targets)
    executor.loader.build_graph()
    return executor.loader.project_state(targets).apps


class MigrationTests(TransactionTestCase):
    databases = {"default"}

    def setUp(self):
        self.old = _migrate(BEFORE)

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())

    def _seed(self):
        """What a milestone 1 hub has: an ESPHome-mapped heater, an Arctic-style appliance with no mapping
        and one whose mapping was never approved."""
        AppInstall = self.old.get_model("broker", "AppInstall")
        Appliance = self.old.get_model("appliances", "Appliance")
        Mapping = self.old.get_model("appliances", "Mapping")
        econet = AppInstall.objects.create(app_id="rheem_hpwh", port=9300, upstream="http://127.0.0.1:9300")
        arctic = AppInstall.objects.create(app_id="arctic", port=9301, upstream="http://127.0.0.1:9301")
        heater = Appliance.objects.create(key="heater", install_id=econet.pk, type="water_heater/1", name="Water heater")
        Mapping.objects.create(appliance_id=heater.pk, version=1, esphome_host="192.0.2.28", ha_device="dev1",
                               approved_at=timezone.now())
        Appliance.objects.create(key="hp1", install_id=arctic.pk, type="heat_pump/1", name="Heat pump 1")
        draft = Appliance.objects.create(key="heater2", install_id=econet.pk, type="water_heater/1", name="Heater 2")
        Mapping.objects.create(appliance_id=draft.pk, version=0)
        return econet, arctic

    def test_forward_gives_each_appliance_one_backfill_binding(self):
        econet, arctic = self._seed()
        new = _migrate(AFTER)
        Binding = new.get_model("appliances", "Binding")
        Appliance = new.get_model("appliances", "Appliance")
        rows = {b.appliance.key: b for b in Binding.objects.select_related("appliance")}
        self.assertEqual(sorted(rows), ["heater", "heater2", "hp1"])
        for b in rows.values():
            self.assertIsNone(b.until)
            self.assertEqual((b.approval, b.publisher), ("backfill", ""))
        self.assertEqual(rows["heater"].sources, {"primary": "esphome", "fallback": "ha", "commands": None})
        self.assertEqual(rows["hp1"].sources["primary"], "connector")
        self.assertEqual(rows["heater2"].sources["primary"], "connector")
        self.assertEqual(rows["hp1"].install_id, arctic.pk)
        self.assertEqual(dict(Appliance.objects.values_list("key", "legacy_install_id")),
                         {"heater": econet.pk, "heater2": econet.pk, "hp1": arctic.pk})
        AppInstall = new.get_model("broker", "AppInstall")
        self.assertEqual(set(AppInstall.objects.values_list("publisher", "admitted_image")), {("", "")})

    def test_an_installed_connectors_token_stays_its_builds_across_the_deploy(self):
        """A token identifies one build: the generations a container install holds before the deploy are
        recorded as minted for the image it runs (admitted as it is), so its writes go on committing after
        the restart; an install the hub ran nothing for records "" (its first admission mints)."""
        econet, arctic = self._seed()
        image = "ghcr.io/blackdiamondhub/econet@sha256:" + "a" * 64
        AppInstall = self.old.get_model("broker", "AppInstall")
        AppInstall.objects.filter(pk=econet.pk).update(runtime="container", manifest_image=image, generation=7,
                                                       previous_generation=6, settings_pending=True)
        AppInstall.objects.filter(pk=arctic.pk).update(generation=3)
        new = _migrate(AFTER)
        Issued = new.get_model("broker", "IssuedGeneration")
        self.assertEqual(sorted(Issued.objects.values_list("app_id", "generation", "image")),
                         [("arctic", 3, ""), ("rheem_hpwh", 6, image), ("rheem_hpwh", 7, image)])
        self.assertEqual(new.get_model("broker", "AppInstall").objects.get(pk=econet.pk).admitted_image, image)

        from broker import tokens
        from broker.models import AppInstall as Live

        _latest()  # the live model queries every column a later migration adds
        row = Live.objects.get(pk=econet.pk)
        self.assertTrue(tokens.minted_for(row, 7) and tokens.minted_for(row, 6))
        # Proof of admission for the build it runs (what a rollback to it restores); none for arctic,
        # which runs nothing the hub admitted.
        Admitted = new.get_model("broker", "AdmittedBuild")
        self.assertEqual(list(Admitted.objects.values_list("install_id", "image", "publisher", "generation")),
                         [(econet.pk, image, "", 7)])

    def test_an_admission_record_never_blocks_the_previous_image_from_uninstalling(self):
        """The previous image doesn't know broker_admittedbuild: its DELETE of an install must not trip a
        foreign key (the column has no database constraint)."""
        AppInstall = self.old.get_model("broker", "AppInstall")
        image = "ghcr.io/blackdiamondhub/hello@sha256:" + "b" * 64
        hello = AppInstall.objects.create(app_id="hello", port=9303, upstream="", runtime="container",
                                          manifest_image=image, generation=4)
        new = _migrate(AFTER)
        self.assertEqual(new.get_model("broker", "AdmittedBuild").objects.filter(install_id=hello.pk).count(), 1)
        with connection.cursor() as c:
            c.execute("DELETE FROM broker_appinstall WHERE id = %s", [hello.pk])
            c.execute("SELECT count(*) FROM broker_appinstall WHERE id = %s", [hello.pk])
            self.assertEqual(c.fetchone(), (0,))

    def test_reverse_refuses_while_an_appliance_has_no_connector_and_then_works(self):
        self._seed()
        _migrate(AFTER)
        with connection.cursor() as c:
            c.execute("UPDATE appliances_binding SET until = now(), ended = 'uninstall' "
                      "WHERE appliance_id = (SELECT id FROM appliances_appliance WHERE key = 'hp1')")
            c.execute("UPDATE appliances_appliance SET install_id = NULL WHERE key = 'hp1'")
        with self.assertRaisesMessage(RuntimeError, "hp1"):
            _migrate(BEFORE)
        with connection.cursor() as c:
            c.execute("DELETE FROM appliances_appliance WHERE key = 'hp1'")
        old = _migrate(BEFORE)
        self.assertEqual(sorted(old.get_model("appliances", "Appliance").objects.values_list("key", flat=True)),
                         ["heater", "heater2"])

    def test_the_previous_image_can_still_write_on_this_schema(self):
        """Milestone 1's own SQL: INSERT an install (without the new columns) and an appliance, DELETE
        an appliance with bindings and an install whose bindings all ended."""
        econet, arctic = self._seed()
        _migrate(AFTER)
        _latest()
        with connection.cursor() as c:
            # M1 installs an app: its INSERT names only the columns it knows.
            c.execute("INSERT INTO broker_appinstall (app_id, runtime, version, generation, port, upstream, network, "
                      "lifecycle, requested_permissions, granted_permissions, approved_network, allow_lan, "
                      "approved_companions, enabled, auto_update, install_attempt, guest_opt_in, settings_pending, "
                      "created, updated) VALUES ('newconn', 'container', '1.0.0', 1, 9302, '', '', '', '[]', '[]', "
                      "'', false, '[]', true, true, gen_random_uuid(), false, false, now(), now()) RETURNING id")
            new_install = c.fetchone()[0]
            # M1 creates an appliance with install_id.
            c.execute("INSERT INTO appliances_appliance (key, install_id, type, name, created, verdict, headline, "
                      "recent_events, identity, identity_staff) VALUES ('boiler', %s, 'water_heater/1', 'Boiler', "
                      "now(), 'unknown', '', '[]', '{}', '{}')", [new_install])
            # M1 deletes an appliance: Django deletes the children M1 knows (here its mapping), then the row;
            # the bindings, which M1 doesn't know, go by the database's own cascade.
            c.execute("DELETE FROM appliances_mapping WHERE appliance_id IN "
                      "(SELECT id FROM appliances_appliance WHERE key = 'heater2')")
            c.execute("DELETE FROM appliances_appliance WHERE key = 'heater2'")
            # M1 uninstalls arctic: it deletes its appliances, then the install row.
            c.execute("DELETE FROM appliances_mapping WHERE appliance_id IN "
                      "(SELECT id FROM appliances_appliance WHERE install_id = %s)", [arctic.pk])
            c.execute("DELETE FROM appliances_appliance WHERE install_id = %s", [arctic.pk])
            c.execute("DELETE FROM broker_appinstall WHERE id = %s", [arctic.pk])
            c.execute("SELECT publisher, admitted_image FROM broker_appinstall WHERE id = %s", [new_install])
            self.assertEqual(c.fetchone(), ("", ""))

        from appliances import bindings
        from appliances.models import Appliance, Binding

        self.assertEqual(bindings.check(), ["boiler: no connector"])
        did = bindings.reconcile()
        self.assertEqual(len(did), 1, did)
        self.assertEqual(bindings.check(), [])
        self.assertEqual(Binding.objects.get(appliance__key="boiler").approval, Binding.BACKFILL)
        self.assertEqual(sorted(Appliance.objects.values_list("key", flat=True)), ["boiler", "heater"])
        self.assertFalse(Binding.objects.filter(app_id="arctic", until__isnull=True).exists())
        # M5: a row the previous image inserted isn't connected (fenced until an admin connects it); one
        # from before 0012 was connected when it was made.
        self.assertIsNone(Appliance.objects.get(key="boiler").approved_at)
        self.assertEqual(Appliance.objects.get(key="boiler").source_app, "")
        self.assertIsNotNone(Appliance.objects.get(key="heater").approved_at)

    def test_an_appliance_with_no_connector_is_not_brought_back_by_the_old_column(self):
        econet, _ = self._seed()
        _migrate(AFTER)
        _latest()
        from appliances import bindings
        from appliances.models import Appliance, Binding

        heater = Appliance.objects.get(key="heater")
        bindings.end(heater, Binding.UNINSTALL)
        with connection.cursor() as c:  # the previous image wrote the old column back
            c.execute("UPDATE appliances_appliance SET install_id = %s WHERE key = 'heater'", [econet.pk])
        bindings.reconcile()
        self.assertIsNone(bindings.active(heater))
        self.assertIsNone(Appliance.objects.get(key="heater").legacy_install_id)
        self.assertEqual(Binding.objects.filter(appliance=heater).count(), 1)

    def test_0009_gives_each_existing_appliance_its_epoch_row_before_any_approval(self):
        """S15: an appliance from before control has its epoch row as soon as 0009 runs, at 0. Without
        it every command on it would be refused authority_changed."""
        self._seed()
        _migrate(AFTER)
        _migrate([("appliances", "0009_control")])
        from appliances.control import epoch
        from appliances.models import Appliance, AuthEpoch, ControlApproval

        self.assertFalse(ControlApproval.objects.exists())
        self.assertEqual(dict(AuthEpoch.objects.values_list("appliance__key", "auth_epoch")),
                         {"heater": 0, "heater2": 0, "hp1": 0})
        for pk in Appliance.objects.values_list("pk", flat=True):
            self.assertTrue(epoch.usable(epoch.current(pk)), pk)
