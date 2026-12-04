"""Fields for per-app guest visibility (#469): the install attempt, the image
the stored manifest was verified against, and the install screen's opt-in."""
import uuid

from django.db import migrations, models


def distinct_attempts(apps, schema_editor):
    AppInstall = apps.get_model("broker", "AppInstall")
    for pk in AppInstall.objects.values_list("pk", flat=True):
        AppInstall.objects.filter(pk=pk).update(install_attempt=uuid.uuid4())


class Migration(migrations.Migration):

    dependencies = [
        ("broker", "0006_shares"),
    ]

    operations = [
        migrations.AddField(
            model_name="appinstall",
            name="install_attempt",
            field=models.UUIDField(default=uuid.uuid4),
        ),
        migrations.AddField(
            model_name="appinstall",
            name="manifest_image",
            field=models.CharField(blank=True, max_length=300, null=True),
        ),
        migrations.AddField(
            model_name="appinstall",
            name="guest_opt_in",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="appinstall",
            name="guest_opt_in_attempt",
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.RunPython(distinct_attempts, migrations.RunPython.noop),
    ]
