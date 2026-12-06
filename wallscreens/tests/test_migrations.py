"""Rollback compatibility for wallscreens 0002 (render telemetry).

After 0002 runs, the previous hub image may run again on this schema (a rollback never runs reverse
migrations). That image knows only the 0001 columns, so its INSERT of a new screen must still work: the
new columns have database defaults. Written the way the old image does, in raw SQL.
"""
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from wallscreens.models import WallScreen

OLD_COLUMNS = ("public_id", "name", "secret_hash", "created", "last_ip", "last_seen", "app_version",
               "created_by_id")


def _migrate(targets):
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate(targets)


class RollbackTests(TransactionTestCase):
    databases = {"default"}

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())

    def test_the_previous_image_can_still_enrol_a_screen(self):
        _migrate([("wallscreens", "0002_render_telemetry")])
        cols = ", ".join(OLD_COLUMNS)
        marks = ", ".join(["%s"] * len(OLD_COLUMNS))
        with connection.cursor() as c:
            c.execute(f"INSERT INTO wallscreens_wallscreen ({cols}) VALUES ({marks})",
                      ["abcdef0123456789", "Kitchen", "0" * 64, timezone.now(), "", None, "1.18", None])
        screen = WallScreen.objects.get(public_id="abcdef0123456789")
        self.assertEqual((screen.render_rejects, screen.render_reject_reason, screen.render_reject_at),
                         (0, "", None))

    def test_every_new_wallscreen_column_has_a_database_default_or_is_nullable(self):
        """The class: a column the old image doesn't know must not break its INSERT."""
        from django.db.models import NOT_PROVIDED

        for field in WallScreen._meta.concrete_fields:
            if field.column in OLD_COLUMNS or field.primary_key:
                continue
            with self.subTest(field=field.name):
                self.assertTrue(field.null or field.db_default is not NOT_PROVIDED,
                                f"{field.name} needs db_default (or null=True) for a hub image rollback")
