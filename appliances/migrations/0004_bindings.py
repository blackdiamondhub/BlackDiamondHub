"""Appliance bindings (apps-and-connectors design §12, milestone 2), schema only.

- ``Binding``: which connector install served an appliance, over which interval.
- ``Appliance.install`` becomes ``legacy_install`` in Python only. The database keeps the column
  ``install_id``, its FK and its index; the only change is ``DROP NOT NULL`` (an appliance can have no
  connector), so the previous hub image still runs on this schema.
- ``Appliance.remove_requested_at``; the outbox claim (``Delivery.claim_id``/``claim_until``, status
  ``sending``).
- 0005 gives the two new foreign keys database ``ON DELETE`` rules, so the previous image (which doesn't
  know ``Binding``) can still delete an appliance or an install. (Django creates foreign keys when a
  migration ends, so it can't be done here.)

Reversing past 0005 is for development only and loses the connector timeline (see 0005).
"""
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class DropInstallNotNull(migrations.RunSQL):
    """``ALTER COLUMN install_id DROP NOT NULL`` on PostgreSQL (the hubs; exactly this statement, so the
    previous image runs on the schema). SQLite (``hub_smoke`` and the smoke tests only) can't alter a
    column; there Django rebuilds the table with the column nullable, same name."""

    @staticmethod
    def _alter(app_label, schema_editor, state, null_from, null_to):
        def with_null(null):
            name, path, args, kwargs = state.models[app_label, "appliance"].fields["install"].deconstruct()
            kwargs["null"] = null
            op = migrations.AlterField("appliance", "install", models.ForeignKey(*args, **kwargs))
            changed = state.clone()
            op.state_forwards(app_label, changed)
            return op, changed

        _, before = with_null(null_from)
        op, after = with_null(null_to)
        op.database_forwards(app_label, schema_editor, before, after)

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == "postgresql":
            return super().database_forwards(app_label, schema_editor, from_state, to_state)
        self._alter(app_label, schema_editor, from_state, False, True)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == "postgresql":
            return super().database_backwards(app_label, schema_editor, from_state, to_state)
        self._alter(app_label, schema_editor, to_state, True, False)


class Migration(migrations.Migration):
    dependencies = [
        ("appliances", "0003_install_protect"),
        ("broker", "0010_provenance_generations"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="Binding",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("app_id", models.CharField(max_length=64)),
                ("publisher", models.CharField(blank=True, max_length=100)),
                ("image", models.CharField(blank=True, max_length=300)),
                ("contract", models.CharField(max_length=48)),
                ("sources", models.JSONField(blank=True, default=dict)),
                ("spec_digest", models.CharField(blank=True, max_length=64)),
                ("since", models.DateTimeField()),
                ("until", models.DateTimeField(blank=True, null=True)),
                ("ended", models.CharField(blank=True, max_length=24)),
                ("approval", models.CharField(max_length=16)),
                ("appliance", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                                related_name="bindings", to="appliances.appliance")),
                ("approved_by", models.ForeignKey(blank=True, null=True,
                                                  on_delete=django.db.models.deletion.SET_NULL,
                                                  related_name="+", to=settings.AUTH_USER_MODEL)),
                ("install", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                              related_name="bindings", to="broker.appinstall")),
            ],
            options={
                "ordering": ["-since", "-pk"],
                "indexes": [models.Index(fields=["app_id", "until"], name="binding_app_until")],
                "constraints": [
                    models.UniqueConstraint(condition=models.Q(("until__isnull", True)), fields=("appliance",),
                                            name="one_active_binding"),
                    models.CheckConstraint(condition=models.Q(("until__isnull", True),
                                                              ("until__gte", models.F("since")), _connector="OR"),
                                           name="binding_interval"),
                    models.CheckConstraint(condition=models.Q(("until__isnull", False),
                                                              ("install__isnull", False), _connector="OR"),
                                           name="active_binding_has_install"),
                ],
            },
        ),
        migrations.AddField(
            model_name="appliance",
            name="remove_requested_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="delivery",
            name="claim_id",
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="delivery",
            name="claim_until",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="delivery",
            name="handed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name="delivery",
            name="status",
            field=models.CharField(choices=[("pending", "pending"), ("sending", "sending"),
                                            ("delivered", "delivered"), ("failed", "failed"),
                                            ("cancelled", "cancelled")],
                                   default="pending", max_length=12),
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RenameField(model_name="appliance", old_name="install", new_name="legacy_install"),
                migrations.AlterField(
                    model_name="appliance",
                    name="legacy_install",
                    field=models.ForeignKey(blank=True, db_column="install_id", null=True,
                                            on_delete=django.db.models.deletion.PROTECT, related_name="+",
                                            to="broker.appinstall"),
                ),
            ],
            database_operations=[
                DropInstallNotNull(
                    sql='ALTER TABLE "appliances_appliance" ALTER COLUMN "install_id" DROP NOT NULL',
                    reverse_sql='ALTER TABLE "appliances_appliance" ALTER COLUMN "install_id" SET NOT NULL',
                ),
            ],
        ),
    ]
