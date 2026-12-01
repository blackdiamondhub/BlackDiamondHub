"""Saved values from before the hub's roles were "guest" and "admin".

* Voice assistant switch changes made by a signed-in user: source "owner" -> "admin".
* Quick actions modes per app: "owner" -> "admin", "dashboard" -> "guest".
* The assistant's "control things between stays" switch: the
  ``assistant_dashboard_control`` hub setting is now
  ``assistant_between_stays_control``.
"""
from django.db import migrations

ROLES = {"owner": "admin", "dashboard": "guest"}
OLD_CONTROL, NEW_CONTROL = "assistant_dashboard_control", "assistant_between_stays_control"


def fold_modes(modes):
    """A quick actions ``modes`` dict with pre-0.57 mode names folded into roles."""
    if not isinstance(modes, dict):
        return modes
    out = {}
    for app, allowed in modes.items():
        if isinstance(allowed, list):
            allowed = list(dict.fromkeys(ROLES.get(m, m) for m in allowed))
        out[app] = allowed
    return out


def forwards(apps, schema_editor):
    AssistantSwitch = apps.get_model("hub_settings", "AssistantSwitch")
    AppSetting = apps.get_model("hub_settings", "AppSetting")
    AssistantSwitch.objects.filter(source="owner").update(source="admin")
    for row in AppSetting.objects.filter(app_id="hub", key="quick"):
        if isinstance(row.value, dict) and "modes" in row.value:
            folded = fold_modes(row.value["modes"])
            if folded != row.value["modes"]:
                AppSetting.objects.filter(pk=row.pk).update(value={**row.value, "modes": folded})
    old = AppSetting.objects.filter(app_id="hub", key=OLD_CONTROL).first()
    if old is not None:
        if not AppSetting.objects.filter(app_id="hub", key=NEW_CONTROL).exists():
            AppSetting.objects.filter(pk=old.pk).update(key=NEW_CONTROL)
        else:
            old.delete()


def backwards(apps, schema_editor):
    AssistantSwitch = apps.get_model("hub_settings", "AssistantSwitch")
    AppSetting = apps.get_model("hub_settings", "AppSetting")
    AssistantSwitch.objects.filter(source="admin").update(source="owner")
    AppSetting.objects.filter(app_id="hub", key=NEW_CONTROL).update(key=OLD_CONTROL)
    for row in AppSetting.objects.filter(app_id="hub", key="quick"):
        modes = row.value.get("modes") if isinstance(row.value, dict) else None
        if isinstance(modes, dict):
            back = {"admin": "owner"}
            # "guest" covered both modes the old hub had.
            unfolded = {app: [x for m in allowed for x in (["guest", "dashboard"] if m == "guest" else [back.get(m, m)])]
                        if isinstance(allowed, list) else allowed for app, allowed in modes.items()}
            AppSetting.objects.filter(pk=row.pk).update(value={**row.value, "modes": unfolded})


class Migration(migrations.Migration):

    dependencies = [
        ("hub_settings", "0010_preference"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]