from django.db import migrations, models
import django.utils.timezone


class Migration(migrations.Migration):
    """#592 (SmartHQ): the rotation counter of a versioned secret (plan §1.4) and the account card's
    challenges (§1.7.1). Both additive: the previous image doesn't name the column or the table."""

    dependencies = [
        ("hub_settings", "0013_guestshares_appliance_connectors"),
    ]

    operations = [
        migrations.AddField(model_name="appsecret", name="rev",
                            field=models.BigIntegerField(blank=True, null=True)),
        migrations.CreateModel(
            name="AccountChallenge",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("challenge_hash", models.CharField(max_length=64, unique=True)),
                ("app_id", models.CharField(max_length=64)),
                ("install_pk", models.BigIntegerField()),
                ("image_digest", models.CharField(blank=True, default="", max_length=255)),
                ("purpose", models.CharField(max_length=16)),
                ("stage", models.CharField(blank=True, default="", max_length=8)),
                ("user_id", models.BigIntegerField()),
                ("session_hash", models.CharField(max_length=64)),
                ("cred_rev", models.CharField(max_length=64)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("expires_at", models.DateTimeField()),
                ("consumed_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "indexes": [models.Index(fields=["app_id"], name="hub_setting_app_id_7c1f0e_idx"),
                            models.Index(fields=["expires_at"], name="hub_setting_expires_4b2d9a_idx")],
            },
        ),
    ]