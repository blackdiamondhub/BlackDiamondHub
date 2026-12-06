from django.db import migrations

# Rows that hang off an install. Django cascades in Python, so the database
# FKs have no ON DELETE; an older hub image (after a downgrade) knows nothing
# of these tables and its uninstall would then fail on them. Cascade in the
# database too.
HA_CHILD_TABLES = ("broker_hatargetpick", "broker_hapickstate", "broker_hasceneapproval",
                   "broker_hadeclinedgrant")


def cascade_in_db(apps, schema_editor):
    conn = schema_editor.connection
    if conn.vendor != "postgresql":
        return
    with conn.cursor() as c:
        c.execute("""
            SELECT con.conname, rel.relname, pg_get_constraintdef(con.oid)
            FROM pg_constraint con
            JOIN pg_class rel ON rel.oid = con.conrelid
            JOIN pg_class ref ON ref.oid = con.confrelid
            WHERE con.contype = 'f' AND ref.relname = 'broker_appinstall' AND rel.relname = ANY(%s)
        """, [list(HA_CHILD_TABLES)])
        rows = c.fetchall()
        if len(rows) != len(HA_CHILD_TABLES):
            raise RuntimeError(f"expected {len(HA_CHILD_TABLES)} install FKs, found {len(rows)}")
        for name, table, _ in rows:
            c.execute(f'ALTER TABLE "{table}" DROP CONSTRAINT "{name}"')
            c.execute(f'ALTER TABLE "{table}" ADD CONSTRAINT "{name}" FOREIGN KEY ("install_id") '
                      'REFERENCES "broker_appinstall" ("id") ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED')


class Migration(migrations.Migration):
    # Separate from 0010: Django adds that migration's foreign keys only as it
    # finishes.

    dependencies = [
        ('broker', '0011_drop_ha_ws'),
    ]

    operations = [
        migrations.RunPython(cascade_in_db, migrations.RunPython.noop),
    ]
