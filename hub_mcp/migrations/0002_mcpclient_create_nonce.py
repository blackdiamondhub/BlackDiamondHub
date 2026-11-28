from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("hub_mcp", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="mcpclient",
            name="create_nonce",
            field=models.CharField(blank=True, editable=False, max_length=32, null=True, unique=True),
        ),
    ]
