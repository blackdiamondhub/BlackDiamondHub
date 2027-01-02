from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("netroutes", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="routeconfig",
            name="stop_op",
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="routeconfig",
            name="placeholder_mac",
            field=models.CharField(blank=True, max_length=17),
        ),
    ]
