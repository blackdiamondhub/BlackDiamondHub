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


class TwoInstanceRows(RuntimeError):
    """Reversing 0013 would lose which instance a pick list belongs to."""


def refuse_two_instance_rows(apps, schema_editor):
    """Reverse of :func:`fill_pick_instances`: schema reversal is not a
    supported rollback (the supported one is the older hub image on this
    schema). It works while every app has each list on one instance only;
    with a list kept on two instances it stops, and nothing is changed."""
    PickState = apps.get_model("broker", "HaPickState")
    seen, clash = set(), []
    for install_id, cap in PickState.objects.values_list("install_id", "cap"):
        if (install_id, cap) in seen:
            clash.append(cap)
        seen.add((install_id, cap))
    if clash:
        raise TwoInstanceRows(
            "Can't reverse broker 0013: Home Assistant lists are kept for two instances ("
            + ", ".join(sorted(set(clash))[:5]) + "). Run the older hub image on this schema "
            "instead (the supported rollback); don't reverse the migration.")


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
        migrations.RunPython(fill_pick_instances, refuse_two_instance_rows),
        migrations.AddConstraint(
            model_name="hapickstate",
            constraint=models.UniqueConstraint(fields=("install", "instance", "cap"),
                                               name="broker_hapickstate_inst_unique"),
        ),
    ]
