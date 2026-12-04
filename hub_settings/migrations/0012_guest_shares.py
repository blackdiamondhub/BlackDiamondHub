"""Seed the apps guests can use (#469) from what they could reach before.

Computed by the frozen ``hub_settings.guest_seed.v1`` from the installs and
the saved Quick actions and assistant settings; never calls an app, wakes
one or reads the catalog. ``manage.py guest_seed --dry-run`` runs the same
``seed_inputs`` and ``compute_seed`` read-only. Once the row exists (the
marker) this migration never recomputes it.
"""
import hashlib
import os
from pathlib import Path

from django.conf import settings
from django.db import migrations, models
from django.utils import timezone

from hub_settings.guest_seed import v1

SETTING_KEYS = ("quick", "assistant_apps")


def v1_sha256():
    return hashlib.sha256(Path(v1.__file__).read_bytes()).hexdigest()


def raw_setting(AppSetting, key):
    """``(value, source)`` as ``bdh_sdk.settings.app_setting("hub", key)`` resolves
    it: the saved row, else ``BDH_HUB_<KEY>``, else Django settings."""
    row = AppSetting.objects.filter(app_id="hub", key=key).first()
    if row is not None:
        return row.value, "db"
    name = f"BDH_HUB_{key.upper()}"
    if name in os.environ:
        return os.environ[name], "env"
    if hasattr(settings, name):
        return getattr(settings, name), "settings"
    return None, "default"


def seed_inputs(AppInstall, AppSetting):
    rows = [
        {"app_id": i.app_id, "enabled": i.enabled, "runtime": i.runtime, "version": i.version,
         "manifest": i.manifest, "manifest_fetched_at": i.manifest_fetched_at,
         "version_changed": i.version_changed}
        for i in AppInstall.objects.order_by("app_id")
    ]
    raw = {key: raw_setting(AppSetting, key) for key in SETTING_KEYS}
    return rows, raw


def compute_seed(rows, raw):
    got = v1.compute(rows, raw["quick"][0], raw["assistant_apps"][0])
    return {**got, "sha256": v1_sha256(), "sources": {k: src for k, (_v, src) in raw.items()}}


def forwards(apps, schema_editor):
    GuestShares = apps.get_model("hub_settings", "GuestShares")
    if GuestShares.objects.filter(pk=1).exists():
        return
    rows, raw = seed_inputs(apps.get_model("broker", "AppInstall"), apps.get_model("hub_settings", "AppSetting"))
    seed = compute_seed(rows, raw)
    GuestShares.objects.create(pk=1, apps=seed["apps"], revision=1, seeded_at=timezone.now(),
                               seed=seed, updated_by="migration")


class Migration(migrations.Migration):

    dependencies = [
        ("hub_settings", "0011_admin_role"),
        ("broker", "0007_guest_fields"),
    ]

    operations = [
        migrations.CreateModel(
            name="GuestShares",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("apps", models.JSONField(default=list)),
                ("revision", models.PositiveIntegerField(default=0)),
                ("seeded_at", models.DateTimeField(blank=True, null=True)),
                ("seed", models.JSONField(blank=True, null=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("updated_by", models.CharField(blank=True, max_length=150)),
            ],
        ),
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
