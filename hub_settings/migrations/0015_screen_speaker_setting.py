from django.db import migrations, models


class Migration(migrations.Migration):
    """#597: the per-screen "Offer for announcements" switch of wall screen speakers. A new table with no
    foreign key: the previous image doesn't name it, so a rollback just ignores it."""

    dependencies = [
        ("hub_settings", "0014_secret_rev_account_challenge"),
    ]

    operations = [
        migrations.CreateModel(
            name="ScreenSpeakerSetting",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("public_id", models.CharField(max_length=32, unique=True)),
                ("enabled", models.BooleanField(default=True)),
            ],
        ),
    ]
