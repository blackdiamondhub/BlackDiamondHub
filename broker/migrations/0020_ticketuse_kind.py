from django.db import migrations, models


class Migration(migrations.Migration):
    """M8a-1: a spent ticket's kind (page, read, action, status). A DB default: the previous image spends
    page tickets with an INSERT that doesn't name the column, and still succeeds."""

    dependencies = [
        ("broker", "0019_ticketuse"),
    ]

    operations = [
        migrations.AddField(model_name="ticketuse", name="kind",
                            field=models.CharField(db_default="page", default="page", max_length=8)),
    ]
