# M5 H2: the execute path for connector appliances. Rollback rule (M5 plan §5): every new column on an old
# table has a database default, so the previous image's INSERTs work; new tables have no database FK. An
# execute approval has no Mapping, so the previous image reads it "renew" (fails closed). An old image with
# execute rows in flight is not safe by schema alone: run ``manage.py appliances_quiesce`` before rolling
# back (docs: "Hub rollback past an execute-capable build").

from django.db import migrations, models
from django.db.models import Q


class Migration(migrations.Migration):

    dependencies = [
        ('appliances', '0012_register'),
    ]

    operations = [
        migrations.AddField(
            model_name='controlapproval', name='transport',
            field=models.CharField(db_default='inhub_esphome', default='inhub_esphome', max_length=16)),
        migrations.AddField(
            model_name='controlapproval', name='controls',
            field=models.JSONField(blank=True, db_default=[], default=list)),
        migrations.AddField(
            model_name='command', name='authority',
            field=models.CharField(blank=True, db_default='', default='', max_length=64)),
        migrations.AddField(
            model_name='command', name='cause',
            field=models.CharField(blank=True, db_default='', default='', max_length=16)),
        migrations.AddField(
            model_name='commandattempt', name='boot',
            field=models.CharField(blank=True, db_default='', default='', max_length=32)),
        migrations.AddField(
            model_name='command', name='settle_class',
            field=models.CharField(blank=True, db_default='', default='', max_length=1)),
        migrations.AddField(
            model_name='command', name='observe_rule',
            field=models.JSONField(blank=True, null=True)),
        migrations.AddField(
            model_name='commandattempt', name='results_level',
            field=models.PositiveSmallIntegerField(db_default=1, default=1)),
        migrations.AddConstraint(
            model_name='commandattempt',
            constraint=models.UniqueConstraint(condition=Q(transport='execute'), fields=('command',),
                                               name='attempt_execute_once')),
        migrations.AddConstraint(
            model_name='commandattempt',
            constraint=models.CheckConstraint(condition=~Q(transport='execute') | Q(n=1),
                                              name='attempt_execute_first')),
        migrations.CreateModel(
            name='AttemptEvidence',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('attempt_id', models.UUIDField()),
                ('command_id', models.UUIDField()),
                ('install_id', models.IntegerField()),
                ('binding_gen', models.BigIntegerField()),
                ('observed_at', models.DateTimeField()),
                ('values', models.JSONField(default=dict)),
                ('received_at', models.DateTimeField()),
                ('build', models.CharField(blank=True, default='', max_length=300)),
                ('source', models.CharField(default='attempt', max_length=8)),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('attempt_id', 'observed_at', 'source'),
                                                        name='evidence_once')],
                'indexes': [models.Index(fields=['command_id'], name='evidence_command')],
            },
        ),
        migrations.CreateModel(
            name='SettleNote',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('install_id', models.IntegerField(unique=True)),
                ('image', models.CharField(blank=True, default='', max_length=300)),
                ('version', models.CharField(blank=True, default='', max_length=40)),
                ('changes', models.JSONField(default=list)),
                ('created', models.DateTimeField()),
                ('dismissed_at', models.DateTimeField(blank=True, null=True)),
            ],
        ),
        migrations.CreateModel(
            name='ControlPause',
            fields=[
                ('id', models.PositiveSmallIntegerField(default=1, primary_key=True, serialize=False)),
                ('paused_at', models.DateTimeField()),
                ('by', models.CharField(blank=True, max_length=80)),
            ],
        ),
        migrations.CreateModel(
            name='ConsumerReasons',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('install_id', models.IntegerField()),
                ('generation', models.PositiveIntegerField()),
                ('level', models.PositiveSmallIntegerField(default=1)),
                ('updated', models.DateTimeField(auto_now=True)),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('install_id', 'generation'),
                                                        name='consumer_reasons_once')],
            },
        ),
        migrations.CreateModel(
            name='Confirmation',
            fields=[
                ('id', models.UUIDField(primary_key=True, serialize=False)),
                ('session_hash', models.CharField(max_length=64)),
                ('user_id', models.IntegerField(blank=True, null=True)),
                ('principal_class', models.CharField(max_length=8)),
                ('principal_ref', models.TextField(blank=True, default='')),
                ('install_id', models.IntegerField()),
                ('install_gen', models.PositiveIntegerField(blank=True, null=True)),
                ('binding_gen', models.BigIntegerField()),
                ('auth_epoch', models.BigIntegerField()),
                ('appliance_key', models.CharField(max_length=64)),
                ('control', models.CharField(max_length=40)),
                ('value', models.JSONField(null=True)),
                ('value_digest', models.CharField(max_length=64)),
                ('request_id', models.CharField(max_length=64)),
                ('state', models.CharField(default='pending', max_length=10)),
                ('expires', models.DateTimeField()),
                ('created', models.DateTimeField()),
                ('used_at', models.DateTimeField(blank=True, null=True)),
                ('command_id', models.UUIDField(blank=True, null=True)),
                ('authority', models.CharField(blank=True, default='', max_length=64)),
            ],
        ),
    ]
