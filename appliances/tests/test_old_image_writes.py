"""M8a-1 (plan §2.8, H9): the previous hub image keeps writing on the migrated schema.

A rollback (``.env`` ``HUB_IMAGE_TAG=sha-<previous>``) runs the previous image on a database M8 has
migrated. Every column M8 adds to an existing table is nullable or has a DB default, so the previous
image's INSERTs, which don't name it, still succeed; no new table has a DB FK to an older one, so its
deletes do too.

- each table that gained a column: a row is built with today's models, then written again by raw SQL
  naming only the previous image's columns (today's minus :data:`NEW`); it succeeds, and each new column
  reads back its default;
- the old image's ack (an UPDATE of ``state`` and ``acknowledged_at``) and its delete of an install that
  has M8 rows;
- the class rule: every ``AddField`` above PR2's migrations is nullable or has a ``db_default``, and every
  new table's FK is ``db_constraint=False`` (a future migration is checked without being listed here).
"""
import importlib
import pkgutil
import uuid
from datetime import timedelta

from django.db import connection
from django.db.migrations.operations import AddField, CreateModel
from django.test import TestCase
from django.utils import timezone

from appliances.models import ActionReceipt, Command, CommandRequest, Incident, PendingChange, ViewRev
from broker.models import AppInstall, TicketUse, WakeState
from broker.tests.base import make_install, manifest
from hub_settings.models import GuestShares

from .base import appliance, connector_install

#: (model, field name, the value a row written without it reads back) for every column M8 adds.
NEW = [
    (TicketUse, "kind", "page"),
    (Incident, "acknowledged_by_id", None),
    (CommandRequest, "caller", ""),
    (GuestShares, "appliance_connectors", None),
]
#: The last migration before M8 per app: anything above it is checked by the class rule.
BASELINE = {"appliances": 10, "broker": 19, "hub_settings": 12}


def _row(model, pk):
    table = model._meta.db_table
    with connection.cursor() as cur:
        cur.execute(f'SELECT * FROM "{table}" WHERE "{model._meta.pk.column}" = %s', [pk])
        names = [c[0] for c in cur.description]
        return dict(zip(names, cur.fetchone()))


def _old_insert(model, obj):
    """Delete ``obj``'s row and write it again with the previous image's columns only."""
    new = {model._meta.get_field(f).column for m, f, _ in NEW if m is model}
    row = _row(model, obj.pk)
    for col in new:
        row.pop(col)
    table = model._meta.db_table
    with connection.cursor() as cur:
        cur.execute(f'DELETE FROM "{table}" WHERE "{model._meta.pk.column}" = %s', [obj.pk])
        cols = list(row)
        cur.execute(f'INSERT INTO "{table}" ({", ".join(f'"{c}"' for c in cols)}) '
                    f'VALUES ({", ".join(["%s"] * len(cols))})',
                    [_adapt(model, c, row[c]) for c in cols])


def _adapt(model, column, value):
    field = next(f for f in model._meta.concrete_fields if f.column == column)
    if field.get_internal_type() == "JSONField" and value is not None:
        return field.get_db_prep_value(value, connection)
    return value


class OldImageWriteTests(TestCase):
    def setUp(self):
        self.heater = appliance(connector_install())
        now = timezone.now()
        self.objs = {
            TicketUse: TicketUse.objects.create(tid_hash="a" * 64, app_id="dash", expires=now),
            Incident: Incident.objects.create(appliance=self.heater, family="offline", severity="warning",
                                              headline="Offline", opened_at=now),
            # The singleton row may already exist (another test or the default row), so upsert it.
            GuestShares: GuestShares.objects.update_or_create(pk=1, defaults={"apps": ["dash"], "revision": 1})[0],
        }
        cmd = Command.objects.create(
            command_id=uuid.uuid4(), correlation_id=uuid.uuid4(), appliance_id=self.heater.pk,
            contract="water_heater/1", control="mode", value="eco", kind="state", principal_class="admin",
            via="hub", origin="ui", binding_gen=1, auth_epoch=0, state="accepted", issued_at=now,
            send_by=now + timedelta(seconds=30))
        self.objs[CommandRequest] = CommandRequest.objects.create(scope="ui:1", request_id="r1", payload_digest="p",
                                                                  command=cmd, expires=now + timedelta(hours=24))

    def test_every_new_column_is_listed(self):
        self.assertEqual({m for m, _f, _d in NEW}, set(self.objs))

    def test_the_previous_images_inserts_succeed_and_read_back_the_defaults(self):
        for model, field, default in NEW:
            with self.subTest(table=model._meta.db_table, column=field):
                obj = self.objs[model]
                _old_insert(model, obj)
                self.assertEqual(getattr(model.objects.get(pk=obj.pk), field), default)

    def test_the_previous_images_ack_succeeds(self):
        inc = self.objs[Incident]
        with connection.cursor() as cur:
            cur.execute('UPDATE "appliances_incident" SET "state" = %s, "acknowledged_at" = %s WHERE "id" = %s',
                        ["acknowledged", timezone.now(), inc.pk])
        inc.refresh_from_db()
        self.assertEqual((inc.state, inc.acknowledged_by_id), ("acknowledged", None))

    def test_the_previous_images_uninstall_succeeds_with_m8_rows(self):
        app = make_install("dash", manifest=manifest(id="dash", name="Dashboard"))
        PendingChange.objects.create(install=app, keys=["heater"], rev=1)
        WakeState.objects.create(install=app, coalesced=2)
        with connection.cursor() as cur:
            cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
            cur.execute('DELETE FROM "broker_appinstall" WHERE "id" = %s', [app.pk])
        self.assertFalse(AppInstall.objects.filter(pk=app.pk).exists())

    def test_the_new_tables_exist_and_viewrev_is_seeded(self):
        self.assertEqual(ViewRev.objects.get(pk=1).rev, 0)
        self.assertFalse(ActionReceipt.objects.exists())


class MigrationRuleTests(TestCase):
    """The class rule, for every migration above :data:`BASELINE` (so the next one is checked too)."""

    def migrations(self):
        for app, base in BASELINE.items():
            pkg = importlib.import_module(f"{app}.migrations")
            for info in pkgutil.iter_modules(pkg.__path__):
                head = info.name.split("_", 1)[0]
                if head.isdigit() and int(head) > base:
                    yield app, info.name, importlib.import_module(f"{app}.migrations.{info.name}").Migration

    def test_added_columns_are_nullable_or_db_defaulted(self):
        seen = 0
        for app, name, migration in self.migrations():
            for op in migration.operations:
                if isinstance(op, AddField):
                    seen += 1
                    f = op.field
                    with self.subTest(migration=f"{app}.{name}", field=op.name):
                        from django.db.models import NOT_PROVIDED

                        self.assertTrue(f.null or f.db_default is not NOT_PROVIDED,
                                        "the previous image's INSERT doesn't name this column")
        self.assertGreaterEqual(seen, 4)

    def test_new_tables_have_no_db_fk(self):
        for app, name, migration in self.migrations():
            for op in migration.operations:
                if isinstance(op, CreateModel):
                    for fname, f in op.fields:
                        if getattr(f, "remote_field", None) is not None:
                            with self.subTest(migration=f"{app}.{name}", model=op.name, field=fname):
                                self.assertFalse(f.db_constraint)
