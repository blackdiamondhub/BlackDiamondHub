import django.db.models.deletion
from django.db import migrations, models


def _digest(image):
    return str(image or "").rsplit("@", 1)[-1]


def record_admitted(apps, schema_editor):
    """Each container install's admitted build now is on record as admitted (its publisher, and the
    generation it runs when that one was minted for it). Builds admitted before this record existed and
    not admitted now have none: a rollback to one is admitted only through the catalog."""
    AppInstall = apps.get_model("broker", "AppInstall")
    IssuedGeneration = apps.get_model("broker", "IssuedGeneration")
    AdmittedBuild = apps.get_model("broker", "AdmittedBuild")
    rows = []
    for row in AppInstall.objects.filter(runtime="container").exclude(admitted_image=""):
        want = _digest(row.admitted_image)
        gen = None
        for g in (row.generation, row.previous_generation if row.settings_pending else None):
            minted = (IssuedGeneration.objects.filter(app_id=row.app_id, generation=g)
                      .values_list("image", flat=True).first()) if g else None
            if minted and want.startswith("sha256:") and _digest(minted) == want:
                gen = g
                break
        rows.append(AdmittedBuild(install_id=row.pk, app_id=row.app_id, image=row.admitted_image,
                                  publisher=row.publisher or "", generation=gen))
    AdmittedBuild.objects.bulk_create(rows)


class Migration(migrations.Migration):
    """Proof of admission per install (apps-and-connectors design §12, milestone 2): a rollback restores
    a build's publisher and token generation only from a record that it was admitted. A new table with
    no database constraint to AppInstall, so the previous hub image runs unchanged on this schema."""

    dependencies = [
        ("broker", "0010_provenance_generations"),
    ]

    operations = [
        migrations.CreateModel(
            name="AdmittedBuild",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("app_id", models.CharField(max_length=64)),
                ("image", models.CharField(max_length=300)),
                ("publisher", models.CharField(blank=True, default="", max_length=100)),
                ("generation", models.PositiveIntegerField(blank=True, null=True)),
                ("admitted_at", models.DateTimeField(auto_now_add=True)),
                ("install", models.ForeignKey(db_constraint=False, on_delete=django.db.models.deletion.CASCADE,
                                              related_name="admitted_builds", to="broker.appinstall")),
            ],
            options={
                "indexes": [models.Index(fields=["install", "-id"], name="admitted_build_newest")],
            },
        ),
        migrations.RunPython(record_admitted, migrations.RunPython.noop),
    ]
