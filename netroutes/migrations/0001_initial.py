import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    initial = True

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="RouteConfig",
            fields=[
                ("name", models.CharField(max_length=40, primary_key=True, serialize=False)),
                ("route_id", models.CharField(blank=True, max_length=64)),
                ("iface_id", models.CharField(blank=True, max_length=64)),
                ("vlan_route_id", models.CharField(blank=True, max_length=64)),
                ("vlan_network_id", models.CharField(blank=True, max_length=64)),
                ("cert_sha256", models.CharField(blank=True, max_length=64)),
                ("cfg_version", models.PositiveIntegerField(default=1)),
                ("state_seq", models.PositiveBigIntegerField(default=0)),
                ("writes_enabled", models.BooleanField(default=True)),
                ("stop_state", models.CharField(blank=True, max_length=16)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("updated_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                                 related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.CreateModel(
            name="RouteOp",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("route", models.CharField(max_length=40)),
                ("kind", models.CharField(max_length=12)),
                ("tv", models.CharField(blank=True, max_length=40)),
                ("on", models.BooleanField(null=True)),
                ("user_id", models.IntegerField(null=True)),
                ("app_id", models.CharField(blank=True, max_length=64)),
                ("install_pk", models.IntegerField(null=True)),
                ("generation", models.CharField(blank=True, max_length=80)),
                ("request_id", models.CharField(blank=True, max_length=64)),
                ("cfg_version", models.PositiveIntegerField(null=True)),
                ("state", models.CharField(max_length=12)),
                ("outcome", models.CharField(blank=True, max_length=40)),
                ("created", models.DateTimeField(auto_now_add=True)),
                ("finished", models.DateTimeField(null=True)),
            ],
            options={
                "indexes": [models.Index(fields=["route", "-created"], name="netroutes_op_route_created")],
            },
        ),
        migrations.CreateModel(
            name="RouteTv",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("key", models.CharField(max_length=40)),
                ("macs", models.JSONField(default=list)),
                ("route", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="tvs",
                                            to="netroutes.routeconfig")),
            ],
            options={
                "constraints": [models.UniqueConstraint(fields=("route", "key"), name="netroutes_tv_unique")],
            },
        ),
    ]
