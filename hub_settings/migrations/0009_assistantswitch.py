import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('hub_settings', '0008_speaker_enabled'),
    ]

    operations = [
        migrations.CreateModel(
            name='AssistantSwitch',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('at', models.DateTimeField(db_index=True, default=django.utils.timezone.now)),
                ('enabled', models.BooleanField()),
                ('source', models.CharField(max_length=40)),
                ('actor', models.CharField(blank=True, max_length=150)),
                ('reason', models.CharField(blank=True, max_length=120)),
            ],
            options={
                'ordering': ['-at', '-id'],
            },
        ),
    ]
