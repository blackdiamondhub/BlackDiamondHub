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
    ]
