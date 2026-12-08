"""The M5 tables and columns on a rollback (M2's rollback rule, M5 plan §5): the previous image, which
doesn't know them, must still insert and delete appliances, installs and users on this schema, and a row it
inserts is fenced (``approved_at`` NULL) until an admin connects it.

- the old INSERT of an appliance names none of 0012's columns: they take database defaults;
- the old delete path succeeds with a proposal naming the appliance; its negative control adds a real FK
  and the same delete raises;
- no M5 table has a database FK at all; 0011/0012 add only nullable or defaulted columns to old tables.
"""
import importlib

from django.db import IntegrityError, connection, transaction
from django.db.migrations.operations import AddField, AlterField
from django.db.models import NOT_PROVIDED
from django.test import TestCase
from django.utils import timezone

from appliances import bindings
from appliances.models import Appliance, ApplianceContract, ApplianceProposal, ContractApproval, IgnoredProposal

from .base import appliance, connector_install

M5 = [ApplianceContract, ContractApproval, ApplianceProposal, IgnoredProposal]
M5_TABLES = {m._meta.db_table for m in M5}

OLD_INSERT = ("INSERT INTO appliances_appliance (key, install_id, type, name, created, verdict, headline, "
              "recent_events, identity, identity_staff) VALUES ('boiler', %s, 'water_heater/1', 'Boiler', "
              "now(), 'unknown', '', '[]', '{}', '{}') RETURNING id")
OLD_DELETE = [
    "DELETE FROM appliances_binding WHERE appliance_id = %s",
    "DELETE FROM appliances_appliance WHERE id = %s",
]


class M5RollbackSchemaTests(TestCase):
    def setUp(self):
        self.install = connector_install()
        self.heater = appliance(self.install)
        now = timezone.now()
        ApplianceProposal.objects.create(app_id="econet", install_id=self.install.pk, local_id="d1",
                                         type="water_heater/1", contract="water_heater/1", name="Heater",
                                         appliance_id=self.heater.pk, created=now, updated=now)
        IgnoredProposal.objects.create(app_id="econet", local_id="d2", ignored_at=now)

    def old_insert(self):
        with connection.cursor() as cur:
            cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
            cur.execute(OLD_INSERT, [self.install.pk])
            return cur.fetchone()[0]

    def old_delete(self, pk):
        with connection.cursor() as cur:
            cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
            for sql in OLD_DELETE:
                cur.execute(sql, [pk])

    def test_the_old_insert_works_and_the_row_is_fenced(self):
        pk = self.old_insert()
        row = Appliance.objects.get(pk=pk)
        self.assertEqual((row.source_app, row.local_id, row.approved_at, row.descriptor), ("", "", None, None))
        bindings.reconcile()  # the hub binds it to its connector, as M2 does ...
        self.assertIsNotNone(bindings.active(row))
        self.assertIsNone(bindings.capture(self.install, "boiler"))  # ... but it gets no ticket

    def test_negative_control_a_column_with_no_database_default_breaks_the_old_insert(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            with connection.cursor() as cur:
                cur.execute("SET CONSTRAINTS ALL IMMEDIATE")  # fire setUp's deferred checks first
                cur.execute("ALTER TABLE appliances_appliance ALTER COLUMN source_app DROP DEFAULT")
            self.old_insert()

    def test_the_old_delete_succeeds_with_a_proposal_naming_the_appliance(self):
        self.old_delete(self.heater.pk)
        self.assertFalse(Appliance.objects.filter(pk=self.heater.pk).exists())
        self.assertTrue(ApplianceProposal.objects.filter(appliance_id=self.heater.pk).exists())

    def test_negative_control_a_real_fk_makes_the_same_delete_raise(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            with connection.cursor() as cur:
                cur.execute('ALTER TABLE "appliances_applianceproposal" ADD CONSTRAINT m5_negative_control '
                            'FOREIGN KEY ("appliance_id") REFERENCES "appliances_appliance" ("id")')
            self.old_delete(self.heater.pk)
        self.assertTrue(Appliance.objects.filter(pk=self.heater.pk).exists())

    def test_no_m5_table_has_a_database_fk(self):
        with connection.cursor() as cur:
            for table in sorted(M5_TABLES):
                for name, c in connection.introspection.get_constraints(cur, table).items():
                    with self.subTest(table=table, constraint=name):
                        self.assertFalse(c.get("foreign_key"))

    def test_old_tables_only_get_nullable_or_defaulted_columns(self):
        for mod in ("0011_contracts", "0012_register"):
            migration = importlib.import_module(f"appliances.migrations.{mod}").Migration
            for op in migration.operations:
                if not isinstance(op, (AddField, AlterField)):
                    continue
                with self.subTest(migration=mod, op=op.describe()):
                    f = op.field
                    self.assertTrue(f.null or f.db_default is not NOT_PROVIDED, op.describe())
