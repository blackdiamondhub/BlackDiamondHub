from django.db import migrations, models


def fill_marks(apps, schema_editor):
    """Every app id's mark starts at the generation it has now."""
    AppInstall = apps.get_model("broker", "AppInstall")
    Mark = apps.get_model("broker", "AppGenerationMark")
    for app_id, gen in AppInstall.objects.values_list("app_id", "generation"):
        Mark.objects.update_or_create(app_id=app_id, defaults={"high": gen or 0})


def fill_pick_instances(apps, schema_editor):
    """Pick states before this had no instance: the hub's default one."""
    PickState = apps.get_model("broker", "HaPickState")
    if not PickState.objects.filter(instance="").exists():
        return
    try:
        from hub_settings import ha as instances

        default = instances.default_id() or "ha"
    except Exception:
        default = "ha"
    PickState.objects.filter(instance="").update(instance=default)


class Migration(migrations.Migration):
    dependencies = [("broker", "0012_ha_cascade")]

    operations = [
        migrations.CreateModel(
            name="AppGenerationMark",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("app_id", models.CharField(max_length=64, unique=True)),
                ("high", models.PositiveIntegerField(default=0)),
            ],
        ),
        migrations.RunPython(fill_marks, migrations.RunPython.noop),
        migrations.RemoveConstraint(model_name="hapickstate", name="broker_hapickstate_unique"),
        migrations.AddField(model_name="hapickstate", name="instance",
                            field=models.CharField(default="", max_length=40)),
        migrations.RunPython(fill_pick_instances, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="hapickstate",
            constraint=models.UniqueConstraint(fields=("install", "instance", "cap"),
                                               name="broker_hapickstate_inst_unique"),
        ),
    ]
