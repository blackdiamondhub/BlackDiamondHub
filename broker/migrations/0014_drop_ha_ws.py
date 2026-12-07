"""Apps can't send raw Home Assistant WebSocket commands any more (the
``ha.ws`` permission is gone): drop it from every install's lists."""
from django.db import migrations


def strip_ha_ws(apps, schema_editor):
    AppInstall = apps.get_model("broker", "AppInstall")
    for install in AppInstall.objects.all():
        req = [p for p in install.requested_permissions or () if p != "ha.ws"]
        got = [p for p in install.granted_permissions or () if p != "ha.ws"]
        if req != list(install.requested_permissions or ()) or got != list(install.granted_permissions or ()):
            install.requested_permissions, install.granted_permissions = req, got
            install.save(update_fields=["requested_permissions", "granted_permissions"])


class Migration(migrations.Migration):
    dependencies = [("broker", "0013_ha_scope")]
    operations = [migrations.RunPython(strip_ha_ws, migrations.RunPython.noop)]