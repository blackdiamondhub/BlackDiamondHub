from django.db import migrations, models


class Migration(migrations.Migration):
    """Provenance on installs and retired token generations (apps-and-connectors design §12, milestone 2).

    The new AppInstall columns have database defaults, so the previous hub image (which doesn't know them)
    can still insert rows on this schema after a rollback."""

    dependencies = [
        ("broker", "0009_settings_pending"),
    ]

    operations = [
        migrations.AddField(
            model_name="appinstall",
            name="publisher",
            field=models.CharField(blank=True, db_default="", default="", max_length=100),
        ),
        migrations.AddField(
            model_name="appinstall",
            name="admitted_image",
            field=models.CharField(blank=True, db_default="", default="", max_length=300),
        ),
        migrations.CreateModel(
            name="RetiredGeneration",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("app_id", models.CharField(max_length=64)),
                ("generation", models.PositiveIntegerField()),
                ("retired_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "constraints": [models.UniqueConstraint(fields=("app_id", "generation"),
                                                        name="retired_generation_once")],
            },
        ),
    ]
