"""Database ``ON DELETE`` rules on the binding foreign keys (``appliance_id`` CASCADE, ``install_id``
SET NULL), so the previous hub image, which doesn't know ``Binding``, can still delete an appliance or an
install. Then one active ``backfill`` binding for every appliance that existed before bindings (milestone 2).

Idempotent: an appliance that already has binding rows (active or ended) is left alone, so running it
again, or after the previous image created appliances, never brings an ended binding back.

Reverse: deletes the ``backfill`` bindings. It refuses while any appliance has no connector column (the
previous schema requires one). Reversing is for development only and is lossy: going back past 0004 drops
every binding, so the connector timeline is lost even when every appliance has a connector. A site
rollback never runs reverse migrations (plan §2.5).
"""
from django.db import migrations

# (table, column, referenced table, ON DELETE rule)
DB_RULES = (
    ("appliances_binding", "appliance_id", "appliances_appliance", "CASCADE"),
    ("appliances_binding", "install_id", "broker_appinstall", "SET NULL"),
)

BACKFILL = "backfill"


def _fk_name(cursor, table, column):
    cursor.execute(
        """
        SELECT con.conname FROM pg_constraint con
          JOIN pg_class rel ON rel.oid = con.conrelid
          JOIN pg_attribute att ON att.attrelid = rel.oid AND att.attnum = ANY (con.conkey)
         WHERE con.contype = 'f' AND rel.relname = %s AND att.attname = %s
        """,
        [table, column],
    )
    rows = cursor.fetchall()
    if len(rows) != 1:
        raise RuntimeError(f"expected one foreign key on {table}.{column}, found {len(rows)}")
    return rows[0][0]


def _set_rules(schema_editor, rules):
    if schema_editor.connection.vendor != "postgresql":
        return
    qn = schema_editor.quote_name
    with schema_editor.connection.cursor() as cursor:
        for table, column, ref, rule in rules:
            name = _fk_name(cursor, table, column)
            # Same name, still deferrable (as Django creates it); only the ON DELETE rule changes.
            cursor.execute(
                f"ALTER TABLE {qn(table)} DROP CONSTRAINT {qn(name)}, "
                f"ADD CONSTRAINT {qn(name)} FOREIGN KEY ({qn(column)}) REFERENCES {qn(ref)} (\"id\") "
                f"ON DELETE {rule} DEFERRABLE INITIALLY DEFERRED"
            )


def db_rules(apps, schema_editor):
    _set_rules(schema_editor, DB_RULES)


def no_db_rules(apps, schema_editor):
    _set_rules(schema_editor, [(t, c, r, "NO ACTION") for t, c, r, _ in DB_RULES])


def _sources(mapping):
    # Same rule as appliances.bindings.sources_of (copied: a migration doesn't import live code).
    if mapping is None or mapping.approved_at is None or mapping.version <= 0:
        return {"primary": "connector", "fallback": None, "commands": None}
    if (mapping.esphome_host or "").strip():
        return {"primary": "esphome", "fallback": "ha" if mapping.ha_device else None, "commands": None}
    return {"primary": "ha", "fallback": None, "commands": None}


def forward(apps, schema_editor):
    Appliance = apps.get_model("appliances", "Appliance")
    Binding = apps.get_model("appliances", "Binding")
    Mapping = apps.get_model("appliances", "Mapping")
    AppInstall = apps.get_model("broker", "AppInstall")
    for a in Appliance.objects.order_by("pk"):
        if a.legacy_install_id is None or Binding.objects.filter(appliance_id=a.pk).exists():
            continue
        install = AppInstall.objects.get(pk=a.legacy_install_id)
        m = Mapping.objects.filter(appliance_id=a.pk).first()
        Binding.objects.create(
            appliance_id=a.pk, install_id=install.pk, app_id=install.app_id, publisher="", image="",
            contract=a.type, sources=_sources(m), spec_digest="", since=a.created, approval=BACKFILL,
            approved_by_id=m.approved_by_id if m is not None else None)


def backward(apps, schema_editor):
    Appliance = apps.get_model("appliances", "Appliance")
    Binding = apps.get_model("appliances", "Binding")
    loose = list(Appliance.objects.filter(legacy_install__isnull=True).order_by("key")
                 .values_list("key", flat=True))
    if loose:
        raise RuntimeError("can't reverse: these appliances have no connector column (connect or remove them "
                           "first): " + ", ".join(loose))
    Binding.objects.filter(approval=BACKFILL).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("appliances", "0004_bindings"),
    ]

    operations = [
        migrations.RunPython(db_rules, no_db_rules),
        migrations.RunPython(forward, backward),
    ]
