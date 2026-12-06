from django.db import migrations, models
from django.db.migrations.recorder import MigrationRecorder


def mark_legacy(apps, schema_editor):
    """The generations the provenance migration (0010) recorded were made by an older hub image: the
    rows it wrote before it was recorded as applied. Every later draw (``tokens.next_generation``) is
    issued after that and stays unmarked."""
    IssuedGeneration = apps.get_model("broker", "IssuedGeneration")
    applied = (MigrationRecorder(schema_editor.connection).migration_qs
               .filter(app="broker", name="0010_provenance_generations")
               .values_list("applied", flat=True).first())
    if applied is not None:
        IssuedGeneration.objects.filter(issued_at__lte=applied).update(legacy=True)


class Migration(migrations.Migration):
    """Which issued token generations an older hub image made (``legacy``): the only ones the hub may
    adopt for a build once (``broker.services._grandfather``). A database default, so the previous image
    can still insert rows on this schema (they are its own draws: unmarked)."""

    dependencies = [("broker", "0017_ha_image_log_since_waiver_path")]

    operations = [
        migrations.AddField(model_name="issuedgeneration", name="legacy",
                            field=models.BooleanField(db_default=False, default=False)),
        migrations.RunPython(mark_legacy, migrations.RunPython.noop),
    ]