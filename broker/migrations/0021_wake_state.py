from django.db import migrations, models


class Migration(migrations.Migration):
    """M8a-1: the flagged-wake cap (plan §2.10). A new table with no DB FK to ``AppInstall``: the previous
    image deletes installs without knowing it."""

    dependencies = [
        ("broker", "0020_ticketuse_kind"),
    ]

    operations = [
        migrations.CreateModel(
            name="WakeState",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("last_wake_at", models.DateTimeField(blank=True, null=True)),
                ("deferred_until", models.DateTimeField(blank=True, null=True)),
                ("deferred_gen", models.PositiveIntegerField(blank=True, null=True)),
                ("deferred_event", models.CharField(blank=True, db_default="", default="", max_length=64)),
                ("coalesced", models.PositiveIntegerField(db_default=0, default=0)),
                ("deferred_scope", models.JSONField(blank=True, null=True)),
                ("claim", models.JSONField(blank=True, null=True)),
                ("claimed_until", models.DateTimeField(blank=True, null=True)),
                ("install", models.OneToOneField(db_constraint=False, on_delete=models.deletion.CASCADE,
                                                 related_name="+", to="broker.appinstall")),
            ],
        ),
    ]
