import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("appliances", "0002_identity"),
        ("broker", "0006_shares"),
    ]

    operations = [
        migrations.AlterField(
            model_name="appliance",
            name="install",
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="appliances",
                                    to="broker.appinstall"),
        ),
    ]
