from django.db import migrations, models


class Migration(migrations.Migration):
    """Home Assistant writes paused while the hub can't verify the build an app
    runs, for Manage and the Apps list to say so (#584). Nullable, so the
    previous image can still insert rows."""

    dependencies = [("broker", "0022_ha_dropped")]

    operations = [
        migrations.AddField(model_name="appinstall", name="ha_paused",
                            field=models.JSONField(blank=True, null=True)),
    ]