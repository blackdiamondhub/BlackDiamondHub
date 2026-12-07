"""The control tables (M3) on a rollback: the previous image, which doesn't know them, must still delete
appliances on this schema (M2's rollback rule, M5 plan §5). Every new table's reference to an existing
table is ``db_constraint=False``; no column is added to an existing table.

- (a) the old delete path, as raw SQL after the children the old models know, succeeds with a row in
  every control table; its negative control adds a real FK and the same delete raises;
- (b) 0009 only creates new tables (nothing for the old image's INSERTs to miss);
- (c) new code deletes an appliance and cascades every control row;
- the schema itself: no FK constraint from a control table to a table outside them.
"""
import importlib
import uuid
from datetime import timedelta

from django.db import IntegrityError, connection, transaction
from django.db.migrations.operations import AddConstraint, AddIndex, CreateModel, RunPython
from django.test import TestCase
from django.utils import timezone

from appliances.models import (Appliance, AuthEpoch, Command, CommandAttempt, CommandRequest, ControlApproval,
                               ControlOverride, Delivery, Incident, Intent)

from .base import appliance, approved_mapping, connector_install

CONTROL = [AuthEpoch, ControlApproval, Command, CommandAttempt, CommandRequest, Intent, ControlOverride]
CONTROL_TABLES = {m._meta.db_table for m in CONTROL}
#: The control tables with an appliance column, and so a row the old image's delete leaves behind.
BY_APPLIANCE = [m for m in CONTROL if any(f.name == "appliance" for f in m._meta.fields)]

# What the previous image (0006) deletes for an appliance, children first: the tables its models know.
OLD_DELETE = [
    "DELETE FROM appliances_delivery WHERE incident_id IN (SELECT id FROM appliances_incident WHERE appliance_id = %s)",
    "DELETE FROM appliances_incident WHERE appliance_id = %s",
    "DELETE FROM appliances_activesignal WHERE appliance_id = %s",
    "DELETE FROM appliances_currentvalue WHERE appliance_id = %s",
    "DELETE FROM appliances_mapping WHERE appliance_id = %s",
    "DELETE FROM appliances_binding WHERE appliance_id = %s",
    "DELETE FROM appliances_appliance WHERE id = %s",
]


def control_rows(heater):
    """One row in every control table for ``heater``."""
    now = timezone.now()
    AuthEpoch.objects.get_or_create(appliance=heater)
    ControlApproval.objects.create(appliance_id=heater.pk, binding_id=1, mapping_version=1, spec_digest="d",
                                   approved_at=now)
    cmd = Command.objects.create(
        command_id=uuid.uuid4(), correlation_id=uuid.uuid4(), appliance_id=heater.pk, contract="water_heater/1",
        control="mode", value="eco", kind="state", principal_class="admin", via="hub", origin="ui",
        binding_gen=1, auth_epoch=0, state="accepted", issued_at=now, send_by=now + timedelta(seconds=30))
    CommandAttempt.objects.create(attempt_id=uuid.uuid4(), command=cmd, n=1, binding_id=1, mapping_version=1,
                                  transport="inhub_esphome", outcome="claimed", claimed_at=now,
                                  send_by=cmd.send_by)
    CommandRequest.objects.create(scope="ui:1", request_id="r1", payload_digest="p", command=cmd,
                                  expires=now + timedelta(hours=24))
    Intent.objects.create(appliance_id=heater.pk, control="mode", value="eco", source="admin", start=now,
                          until=now + timedelta(hours=24), command=cmd)
    ControlOverride.objects.create(appliance_id=heater.pk, control="mode", value_reported="electric",
                                   value_intended="eco", since=now)
    return cmd


class ControlRollbackSchemaTests(TestCase):
    def setUp(self):
        self.heater = appliance(connector_install())
        approved_mapping(self.heater)
        incident = Incident.objects.create(appliance=self.heater, family="offline", severity="warning",
                                           headline="Offline", opened_at=timezone.now())
        Delivery.objects.create(incident=incident, key=f"inc:{incident.pk}:phone:1", reason="open",
                                title="Water heater", message="Offline", due_at=timezone.now())
        control_rows(self.heater)

    def _old_delete(self):
        with connection.cursor() as cur:
            # Django's FKs are DEFERRABLE INITIALLY DEFERRED: check them now, not at a commit the test never makes.
            cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
            for sql in OLD_DELETE:
                cur.execute(sql, [self.heater.pk])

    def test_a_the_old_images_delete_succeeds_with_a_row_in_every_control_table(self):
        for model in CONTROL:
            self.assertTrue(model.objects.exists(), model.__name__)
        self._old_delete()
        self.assertFalse(Appliance.objects.filter(pk=self.heater.pk).exists())
        # It leaves the control rows behind (pipeline.sweep_orphans removes them on the next tick).
        self.assertTrue(Command.objects.filter(appliance_id=self.heater.pk).exists())

    def test_a_negative_control_a_real_fk_makes_the_same_delete_raise(self):
        for model in BY_APPLIANCE:
            table = model._meta.db_table
            with self.subTest(table=table):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    with connection.cursor() as cur:
                        cur.execute("SET CONSTRAINTS ALL IMMEDIATE")  # fire setUp's deferred checks first
                        cur.execute(f'ALTER TABLE "{table}" ADD CONSTRAINT m3_negative_control FOREIGN KEY '
                                    f'("appliance_id") REFERENCES "appliances_appliance" ("id")')
                    self._old_delete()
                self.assertTrue(Appliance.objects.filter(pk=self.heater.pk).exists())

    def test_b_0009_only_creates_new_tables(self):
        migration = importlib.import_module("appliances.migrations.0009_control").Migration
        new = {m._meta.model_name for m in CONTROL}
        for op in migration.operations:
            with self.subTest(op=op.describe()):
                self.assertIsInstance(op, (CreateModel, AddIndex, AddConstraint, RunPython))
                name = getattr(op, "model_name", None) or getattr(op, "name", "")
                if not isinstance(op, RunPython):
                    self.assertIn(name.lower(), new)

    def test_c_new_code_deletes_an_appliance_and_cascades_every_control_row(self):
        Appliance.objects.get(pk=self.heater.pk).delete()
        for model in CONTROL:
            self.assertFalse(model.objects.exists(), model.__name__)

    def test_no_control_table_has_a_database_fk_to_an_older_table(self):
        with connection.cursor() as cur:
            for table in sorted(CONTROL_TABLES):
                for name, c in connection.introspection.get_constraints(cur, table).items():
                    if c.get("foreign_key"):
                        with self.subTest(table=table, constraint=name):
                            self.assertIn(c["foreign_key"][0], CONTROL_TABLES)
