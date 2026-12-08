from django.db import migrations, models


def seed(apps, schema_editor):
    apps.get_model("appliances", "ViewRev").objects.get_or_create(pk=1)


class Migration(migrations.Migration):
    """M8a-1: the Appliances app's view (plan §2.8). New tables, plus two columns on existing ones that are
    nullable or have a DB default, so the previous image's INSERTs still succeed. No new table has a DB FK
    to an older table (``test_control_rollback_schema``'s rule): the previous image deletes installs and
    appliances without knowing them."""

    dependencies = [
        ("appliances", "0010_consumer"),
        ("broker", "0019_ticketuse"),
    ]

    operations = [
        migrations.AddField(model_name="incident", name="acknowledged_by_id",
                            field=models.IntegerField(blank=True, null=True)),
        migrations.AddField(model_name="commandrequest", name="caller",
                            field=models.CharField(blank=True, db_default="", default="", max_length=64)),
        migrations.CreateModel(
            name="ViewRev",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("rev", models.BigIntegerField(db_default=0, default=0)),
            ],
        ),
        migrations.CreateModel(
            name="PendingChange",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("keys", models.JSONField(default=list)),
                ("all_keys", models.BooleanField(default=False)),
                ("rev", models.BigIntegerField(default=0)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("install", models.OneToOneField(db_constraint=False, on_delete=models.deletion.DO_NOTHING,
                                                 related_name="+", to="broker.appinstall")),
            ],
        ),
        migrations.CreateModel(
            name="ActionReceipt",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("scope", models.CharField(max_length=24)),
                ("request_id", models.CharField(max_length=64)),
                ("op", models.CharField(max_length=40)),
                ("payload_digest", models.CharField(max_length=64)),
                ("caller", models.CharField(max_length=64)),
                ("key", models.CharField(blank=True, max_length=64)),
                ("state", models.CharField(max_length=24)),
                ("result", models.JSONField(default=dict)),
                ("created", models.DateTimeField()),
                ("expires", models.DateTimeField(db_index=True)),
            ],
            options={"constraints": [models.UniqueConstraint(fields=("scope", "request_id"),
                                                             name="action_request_once")]},
        ),
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
