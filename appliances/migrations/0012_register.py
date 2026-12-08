# M5 (hub H1): appliances a connector registers (appliances.register) and the admin's Connect. Every new
# Appliance column is nullable or has a database default, so the previous image's INSERT works; a row it
# inserts gets approved_at NULL and is fenced until an admin connects it (fail closed). No new table has a
# database FK to a table the previous image knows (rollback rule, M5 plan §5;
# appliances/tests/test_m5_rollback_schema.py).

import django.utils.timezone
from django.db import migrations, models
from django.db.models import F, Q


def approve_existing(apps, schema_editor):
    """Every appliance there was is connected already: approved when it was created."""
    Appliance = apps.get_model('appliances', 'Appliance')
    Appliance.objects.update(approved_at=F('created'))


class Migration(migrations.Migration):

    dependencies = [
        ('appliances', '0011_contracts'),
    ]

    operations = [
        migrations.AddField(
            model_name='appliance', name='source_app',
            field=models.CharField(blank=True, db_default='', default='', max_length=64)),
        migrations.AddField(
            model_name='appliance', name='local_id',
            field=models.CharField(blank=True, db_default='', default='', max_length=128)),
        migrations.AddField(
            model_name='appliance', name='approved_at',
            field=models.DateTimeField(blank=True, null=True)),
        migrations.RunPython(approve_existing, migrations.RunPython.noop),
        # The column is NULL by default in the database (the previous image's INSERT); new code sets it.
        migrations.AlterField(
            model_name='appliance', name='approved_at',
            field=models.DateTimeField(blank=True, default=django.utils.timezone.now, null=True)),
        migrations.AddField(
            model_name='appliance', name='descriptor',
            field=models.JSONField(blank=True, null=True)),
        migrations.AddConstraint(
            model_name='appliance',
            constraint=models.UniqueConstraint(condition=~Q(local_id=''), fields=('source_app', 'local_id'),
                                               name='appliance_local_id_once')),
        migrations.CreateModel(
            name='ApplianceProposal',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('app_id', models.CharField(max_length=64)),
                ('install_id', models.IntegerField()),
                ('publisher', models.CharField(blank=True, max_length=100)),
                ('local_id', models.CharField(max_length=128)),
                ('type', models.CharField(max_length=48)),
                ('contract', models.CharField(max_length=48)),
                ('name', models.CharField(max_length=80)),
                ('identity', models.JSONField(blank=True, default=dict)),
                ('appliance_id', models.BigIntegerField(blank=True, null=True)),
                ('created', models.DateTimeField()),
                ('updated', models.DateTimeField()),
            ],
            options={
                'ordering': ['app_id', 'name', 'local_id'],
                'indexes': [models.Index(fields=['install_id'], name='proposal_install')],
                'constraints': [models.UniqueConstraint(fields=('app_id', 'local_id'), name='proposal_once')],
            },
        ),
        migrations.CreateModel(
            name='IgnoredProposal',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('app_id', models.CharField(max_length=64)),
                ('local_id', models.CharField(max_length=128)),
                ('name', models.CharField(blank=True, default='', max_length=80)),
                ('ignored_at', models.DateTimeField()),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('app_id', 'local_id'),
                                                        name='ignored_proposal_once')],
            },
        ),
    ]
