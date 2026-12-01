import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('hub_settings', '0009_assistantswitch'),
    ]

    operations = [
        migrations.CreateModel(
            name='Preference',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('text', models.CharField(max_length=120)),
                ('kind', models.CharField(choices=[('diet', 'Diet & allergies'), ('likes', 'Likes & dislikes'), ('general', 'General')], default='general', max_length=16)),
                ('scope', models.CharField(db_index=True, default='household', max_length=64)),
                ('source', models.CharField(blank=True, max_length=200)),
                ('created_at', models.DateTimeField(default=django.utils.timezone.now)),
                ('updated_at', models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                'ordering': ['kind', 'created_at', 'id'],
            },
        ),
    ]