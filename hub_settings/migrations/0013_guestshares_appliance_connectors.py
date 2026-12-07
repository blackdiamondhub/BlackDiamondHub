from django.db import migrations, models


class Migration(migrations.Migration):
    """M8a-1: the connectors whose appliances guests can see (plan §2.5). Nullable (null = none), so the
    previous image's INSERT, which doesn't name the column, still succeeds."""

    dependencies = [
        ("hub_settings", "0012_guest_shares"),
    ]

    operations = [
        migrations.AddField(model_name="guestshares", name="appliance_connectors",
                            field=models.JSONField(blank=True, null=True)),
    ]
