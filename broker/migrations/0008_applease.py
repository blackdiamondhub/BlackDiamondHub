from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('broker', '0007_guest_fields'),
    ]

    operations = [
        migrations.CreateModel(
            name='AppLease',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('app_id', models.CharField(max_length=64, unique=True)),
                ('op', models.CharField(max_length=32)),
                ('token', models.CharField(max_length=32)),
                ('boot_id', models.CharField(max_length=64)),
                ('heartbeat', models.DateTimeField()),
                ('holder', models.CharField(blank=True, max_length=120)),
                ('created', models.DateTimeField(auto_now_add=True)),
            ],
        ),
    ]
