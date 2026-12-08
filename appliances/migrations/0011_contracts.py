# M5 (hub H1): the appliance contract registry (appliances.registry). New tables only, with no database
# FK to a table the previous image knows (rollback rule, M5 plan §5).

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('appliances', '0010_consumer'),
    ]

    operations = [
        migrations.CreateModel(
            name='ApplianceContract',
            fields=[
                ('id', models.CharField(max_length=48, primary_key=True, serialize=False)),
                ('minor', models.PositiveIntegerField(default=0)),
                ('extends', models.CharField(max_length=48)),
                ('owner_app_id', models.CharField(max_length=64)),
                ('schema', models.JSONField()),
                ('digest', models.CharField(max_length=64)),
                ('sensitivity', models.CharField(default='normal', max_length=12)),
                ('first_seen', models.DateTimeField()),
                ('updated', models.DateTimeField()),
            ],
        ),
        migrations.CreateModel(
            name='ContractApproval',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('app_id', models.CharField(max_length=64)),
                ('image_digest', models.CharField(max_length=300)),
                ('schema_digest', models.CharField(max_length=64)),
                ('contract_id', models.CharField(max_length=48)),
                ('schema', models.JSONField(default=dict)),
                ('approved_by_id', models.IntegerField(blank=True, null=True)),
                ('approved_at', models.DateTimeField()),
            ],
            options={
                'indexes': [models.Index(fields=['contract_id', 'schema_digest'], name='contract_approval_schema')],
                'constraints': [models.UniqueConstraint(fields=('image_digest', 'schema_digest'),
                                                        name='contract_approval_once')],
            },
        ),
    ]
