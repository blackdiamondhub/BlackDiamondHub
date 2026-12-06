from django.db import migrations, models


def record_held(apps, schema_editor):
    """The generations installs hold now were issued: never draw them again. Each is recorded as minted
    for the build admitted now (a token identifies one build): the build they run, so a connector's
    writes go on being accepted across the deploy. An install that is held (no admitted image) records
    "": its first admission mints a new one."""
    AppInstall = apps.get_model("broker", "AppInstall")
    IssuedGeneration = apps.get_model("broker", "IssuedGeneration")
    rows = []
    for app_id, gen, prev, image in AppInstall.objects.values_list("app_id", "generation", "previous_generation",
                                                                    "admitted_image"):
        rows += [IssuedGeneration(app_id=app_id, generation=g, image=image or "") for g in {gen, prev} if g]
    IssuedGeneration.objects.bulk_create(rows, ignore_conflicts=True)


def admit_running(apps, schema_editor):
    """The images installed apps run now were installed before the hub kept provenance: admitted as
    they are, publisher unknown (its first catalog-verified update records it; not a change). Any
    later image is admitted only through the catalog (appliances.bindings.admit_running)."""
    AppInstall = apps.get_model("broker", "AppInstall")
    for row in AppInstall.objects.filter(runtime="container", admitted_image="").exclude(manifest_image=None) \
            .exclude(manifest_image=""):
        AppInstall.objects.filter(pk=row.pk).update(admitted_image=row.manifest_image)


class Migration(migrations.Migration):
    """Provenance on installs and issued token generations (apps-and-connectors design §12, milestone 2).

    The new AppInstall columns have database defaults, so the previous hub image (which doesn't know them)
    can still insert rows on this schema after a rollback."""

    dependencies = [
        ("broker", "0009_settings_pending"),
    ]

    operations = [
        migrations.AddField(
            model_name="appinstall",
            name="publisher",
            field=models.CharField(blank=True, db_default="", default="", max_length=100),
        ),
        migrations.AddField(
            model_name="appinstall",
            name="admitted_image",
            field=models.CharField(blank=True, db_default="", default="", max_length=300),
        ),
        migrations.AddField(
            model_name="appinstall",
            name="pending_publisher",
            field=models.CharField(blank=True, db_default="", default="", max_length=100),
        ),
        migrations.AddField(
            model_name="appinstall",
            name="pending_image",
            field=models.CharField(blank=True, db_default="", default="", max_length=300),
        ),
        migrations.CreateModel(
            name="IssuedGeneration",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("app_id", models.CharField(max_length=64)),
                ("generation", models.PositiveIntegerField()),
                ("image", models.CharField(blank=True, db_default="", default="", max_length=300)),
                ("issued_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "constraints": [models.UniqueConstraint(fields=("app_id", "generation"),
                                                        name="issued_generation_once")],
            },
        ),
        migrations.RunPython(admit_running, migrations.RunPython.noop),
        migrations.RunPython(record_held, migrations.RunPython.noop),
    ]