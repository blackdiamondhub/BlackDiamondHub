from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [("broker", "0008_applease")]

    operations = [
        migrations.AddField(
            model_name="appinstall",
            name="settings_pending",
            field=models.BooleanField(
                default=False,
                help_text="A settings sync (a new token) was sent but not confirmed; resent until it is."),
        ),
        migrations.AddField(
            model_name="appinstall",
            name="previous_generation",
            field=models.PositiveIntegerField(
                null=True, blank=True,
                help_text="While a token change is pending, the generation it replaces (still accepted)."),
        ),
    ]
