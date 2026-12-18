from django.db import migrations, models


class Migration(migrations.Migration):
    """The Home Assistant writes the hub turned off itself, for Manage to say so
    (#584). Nullable, so the previous image can still insert rows."""

    dependencies = [("broker", "0021_wake_state")]

    operations = [
        migrations.AddField(model_name="appinstall", name="ha_dropped",
                            field=models.JSONField(blank=True, null=True)),
    ]
