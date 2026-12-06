from django.db import migrations, models


class Migration(migrations.Migration):
    """The journal of image-changing supervisor requests (apps-and-connectors design §12, milestone 2):
    each is on record before it is sent, so a hub restarted with one in flight settles it with the
    supervisor before it re-pairs the app's token. A new table only: the previous hub image runs
    unchanged on this schema."""

    dependencies = [
        ("broker", "0011_admittedbuild"),
    ]

    operations = [
        migrations.CreateModel(
            name="PendingOp",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("app_id", models.CharField(db_index=True, max_length=64)),
                ("op", models.CharField(max_length=64, unique=True)),
                ("kind", models.CharField(max_length=16)),
                ("image", models.CharField(blank=True, default="", max_length=300)),
                ("generation", models.PositiveIntegerField(blank=True, null=True)),
                ("created", models.DateTimeField(auto_now_add=True)),
            ],
        ),
    ]