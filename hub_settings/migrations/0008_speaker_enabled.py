from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('hub_settings', '0007_speaker_household_aliases'),
    ]

    operations = [
        migrations.AddField(
            model_name='speaker',
            name='enabled',
            field=models.BooleanField(default=True),
        ),
    ]