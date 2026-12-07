from django.db import migrations, models


class Migration(migrations.Migration):
    """Spent principal tickets (seam S5, M3 PR2). A new table only: the previous hub image runs unchanged
    on this schema (it mints and spends no tickets)."""

    dependencies = [
        ("broker", "0018_issuedgeneration_legacy"),
    ]

    operations = [
        migrations.CreateModel(
            name="TicketUse",
            fields=[
                ("tid_hash", models.CharField(max_length=64, primary_key=True, serialize=False)),
                ("app_id", models.CharField(max_length=64)),
                ("expires", models.DateTimeField(db_index=True)),
            ],
        ),
    ]
