from django.db import migrations, models


class Migration(migrations.Migration):
    """M3 PR2: app commands. Nullable or defaulted columns and one index only: the previous image runs
    unchanged on this schema (it never reads them)."""

    dependencies = [
        ("appliances", "0009_control"),
    ]

    operations = [
        migrations.AddField(model_name="command", name="install_gen",
                            field=models.PositiveIntegerField(blank=True, null=True)),
        migrations.AddField(model_name="command", name="app_name",
                            field=models.CharField(blank=True, db_default="", default="", max_length=80)),
        migrations.AddField(model_name="command", name="principal_until",
                            field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(model_name="command", name="principal_ref",
                            field=models.TextField(blank=True, db_default="", default="")),
        migrations.AddIndex(model_name="command",
                            index=models.Index(fields=["install_id", "appliance", "state"],
                                               name="command_install_open")),
    ]
