"""``Appliance.remove_confirmed_at``: when a pending removal may delete history (``appliances.remove``).

An uninstall's "Remove them and their history" marks its appliances first (prepared: no connector,
fenced, nothing deleted) and confirms them only once the supervisor confirmed the app is gone, so a
refused or failed uninstall never purges history. "Delete appliance" confirms at once.

Nullable: the previous image never writes it. Forward: a removal already pending was confirmed (the
previous code purged as soon as it was marked). Reverse: drops the column.
"""
from django.db import migrations, models


def forward(apps, schema_editor):
    Appliance = apps.get_model("appliances", "Appliance")
    for a in Appliance.objects.filter(remove_requested_at__isnull=False, remove_confirmed_at__isnull=True):
        Appliance.objects.filter(pk=a.pk).update(remove_confirmed_at=a.remove_requested_at)


class Migration(migrations.Migration):
    dependencies = [
        ("appliances", "0005_backfill_bindings"),
    ]

    operations = [
        migrations.AddField(
            model_name="appliance",
            name="remove_confirmed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(forward, migrations.RunPython.noop),
    ]
