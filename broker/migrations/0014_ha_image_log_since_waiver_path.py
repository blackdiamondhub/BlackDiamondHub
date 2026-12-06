from django.db import migrations, models


class Migration(migrations.Migration):
    """Home Assistant access bound to a build (``ha_image``), the gate's
    window anchored to entering log mode (``log_since``), and waivers per
    piece of evidence (``path``) and evidence revision. Every new column is
    nullable or has a database default, so the previous image can still
    insert rows on this schema."""

    dependencies = [("broker", "0013_generation_mark_pick_instance")]

    operations = [
        migrations.AddField(model_name="appinstall", name="ha_image",
                            field=models.CharField(blank=True, max_length=300, null=True)),
        migrations.AddField(model_name="hapolicystate", name="log_since",
                            field=models.DateTimeField(blank=True, null=True)),
        migrations.AlterField(model_name="hagatewaiver", name="app_id",
                              field=models.CharField(max_length=64)),
        migrations.AddField(model_name="hagatewaiver", name="path",
                            field=models.CharField(blank=True, db_default="", default="", max_length=64)),
        migrations.AddField(model_name="hagatewaiver", name="revision",
                            field=models.CharField(blank=True, db_default="", default="", max_length=32)),
        migrations.AddConstraint(
            model_name="hagatewaiver",
            constraint=models.UniqueConstraint(fields=("app_id", "path", "revision"),
                                               name="broker_hagatewaiver_unique"),
        ),
    ]
