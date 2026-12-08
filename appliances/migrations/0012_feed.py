from django.db import migrations, models

# M8a-1 (f), plan §2.4: the view revision and the live hints, kept by the database itself.
#
# Every table ``appliances.view`` reads has a row trigger that notes the appliance it touched (or "*" for a
# change that can alter who sees which appliances, "" for the hub's own incidents) in appliances_feedtouch,
# keyed by the transaction. A deferred constraint trigger folds them at commit: one ViewRev bump and one
# merged PendingChange row per install that may read appliances, then deletes them. So:
#   - every writer is covered, ``.update()``, raw SQL and the previous image included, with no call to forget;
#   - a rolled-back transaction or savepoint leaves nothing (its notes roll back with it);
#   - the one hot row (ViewRev) is locked last, at commit, by every writer alike: no lock-order deadlock.
# The notes are written in READ COMMITTED only: a write inside a REPEATABLE READ snapshot (view.snapshot is
# read-only) would make the commit-time bump a serialization failure, so it fails at once instead.

FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION appliances_feed_note(k text) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    IF k IS NULL THEN
        RETURN;
    END IF;
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'appliances feed: a write to a table appliances.view reads, in a % transaction',
            current_setting('transaction_isolation');
    END IF;
    INSERT INTO appliances_feedtouch (tx, key) VALUES (txid_current(), k) ON CONFLICT DO NOTHING;
END $$;

CREATE OR REPLACE FUNCTION appliances_feed_appliance(pk bigint) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    IF pk IS NULL THEN
        PERFORM appliances_feed_note('');
    ELSE
        -- Gone already (a cascade): the appliance's own delete noted "*".
        PERFORM appliances_feed_note((SELECT key FROM appliances_appliance WHERE id = pk));
    END IF;
END $$;

CREATE OR REPLACE FUNCTION appliances_feed_keyed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        PERFORM appliances_feed_appliance(OLD.appliance_id);
    END IF;
    IF TG_OP <> 'DELETE' THEN
        PERFORM appliances_feed_appliance(NEW.appliance_id);
    END IF;
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION appliances_feed_delivery_of(pk bigint) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    a bigint;
BEGIN
    IF pk IS NULL THEN
        RETURN;
    END IF;
    SELECT appliance_id INTO a FROM appliances_incident WHERE id = pk;
    IF FOUND THEN
        PERFORM appliances_feed_appliance(a);
    END IF;
END $$;

CREATE OR REPLACE FUNCTION appliances_feed_delivery() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        PERFORM appliances_feed_delivery_of(OLD.incident_id);
    END IF;
    IF TG_OP <> 'DELETE' THEN
        PERFORM appliances_feed_delivery_of(NEW.incident_id);
    END IF;
    RETURN NULL;
END $$;

-- An appliance: its own key, unless what changed can change who sees it.
CREATE OR REPLACE FUNCTION appliances_feed_appliance_row() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND OLD.key = NEW.key AND OLD.type = NEW.type
            AND OLD.remove_requested_at IS NOT DISTINCT FROM NEW.remove_requested_at
            AND OLD.install_id IS NOT DISTINCT FROM NEW.install_id THEN
        PERFORM appliances_feed_note(NEW.key);
    ELSE
        PERFORM appliances_feed_note('*');
    END IF;
    RETURN NULL;
END $$;

-- A mapping: the source worker's bookkeeping is the appliance's own; anything else can change its
-- connector state, and with it who sees it.
CREATE OR REPLACE FUNCTION appliances_feed_mapping() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND (to_jsonb(OLD) - '{alive_at,role_seen,device_info,source,source_down_since}'::text[])
            = (to_jsonb(NEW) - '{alive_at,role_seen,device_info,source,source_down_since}'::text[]) THEN
        PERFORM appliances_feed_appliance(NEW.appliance_id);
    ELSE
        PERFORM appliances_feed_note('*');
    END IF;
    RETURN NULL;
END $$;

-- An install: its grants, token, publisher, image or enabled state. Only the save stamp: nothing.
CREATE OR REPLACE FUNCTION appliances_feed_install() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'UPDATE' OR (to_jsonb(OLD) - '{updated,manifest_fetched_at}'::text[])
            IS DISTINCT FROM (to_jsonb(NEW) - '{updated,manifest_fetched_at}'::text[]) THEN
        PERFORM appliances_feed_note('*');
    END IF;
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION appliances_feed_all() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM appliances_feed_note('*');
    RETURN NULL;
END $$;

-- The site's units and time zone.
CREATE OR REPLACE FUNCTION appliances_feed_setting() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (TG_OP <> 'INSERT' AND OLD.app_id = 'hub' AND OLD.key IN ('units', 'location'))
            OR (TG_OP <> 'DELETE' AND NEW.app_id = 'hub' AND NEW.key IN ('units', 'location')) THEN
        PERFORM appliances_feed_note('*');
    END IF;
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION appliances_feed_wants(req jsonb, granted jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $$
    SELECT EXISTS (
        SELECT 1 FROM jsonb_array_elements_text(
            (CASE WHEN jsonb_typeof(req) = 'array' THEN req ELSE '[]'::jsonb END)
            || (CASE WHEN jsonb_typeof(granted) = 'array' THEN granted ELSE '[]'::jsonb END)) p
        WHERE p LIKE 'appliances.%')
$$;

-- At commit: this transaction's notes, folded. Fired once per note; the first does the work.
CREATE OR REPLACE FUNCTION appliances_feed_commit() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    n integer;
    every boolean;
    ks jsonb;
    r bigint;
BEGIN
    WITH gone AS (DELETE FROM appliances_feedtouch WHERE tx = txid_current() RETURNING key)
    SELECT count(*), coalesce(bool_or(key = '*'), false),
           coalesce(jsonb_agg(DISTINCT key) FILTER (WHERE key <> '*'), '[]'::jsonb)
      INTO n, every, ks FROM gone;
    IF n = 0 THEN
        RETURN NULL;
    END IF;
    INSERT INTO appliances_viewrev AS v (id, rev) VALUES (1, 1)
        ON CONFLICT (id) DO UPDATE SET rev = v.rev + 1 RETURNING v.rev INTO r;
    -- Installs that may read appliances, or asked to (a revoked one learns "*" too).
    INSERT INTO appliances_pendingchange AS p (install_id, keys, all_keys, rev, updated_at)
        SELECT i.id, CASE WHEN every THEN '[]'::jsonb ELSE ks END, every, r, now()
          FROM broker_appinstall i
         WHERE i.enabled AND appliances_feed_wants(i.requested_permissions, i.granted_permissions)
         ORDER BY i.id
        ON CONFLICT (install_id) DO UPDATE SET
            all_keys = p.all_keys OR EXCLUDED.all_keys,
            keys = CASE WHEN p.all_keys OR EXCLUDED.all_keys THEN '[]'::jsonb
                        ELSE (SELECT coalesce(jsonb_agg(DISTINCT e), '[]'::jsonb)
                                FROM jsonb_array_elements_text(p.keys || EXCLUDED.keys) e) END,
            rev = EXCLUDED.rev,
            updated_at = now();
    RETURN NULL;
END $$;
"""

#: (table, trigger function): every table appliances.view reads for what it shows (appliances.feed.WATCHED).
TRIGGERS = [
    ("appliances_appliance", "appliances_feed_appliance_row"),
    ("appliances_currentvalue", "appliances_feed_keyed"),
    ("appliances_activesignal", "appliances_feed_keyed"),
    ("appliances_incident", "appliances_feed_keyed"),
    ("appliances_delivery", "appliances_feed_delivery"),
    ("appliances_controlapproval", "appliances_feed_keyed"),
    ("appliances_command", "appliances_feed_keyed"),
    ("appliances_intent", "appliances_feed_keyed"),
    ("appliances_controloverride", "appliances_feed_keyed"),
    ("appliances_mapping", "appliances_feed_mapping"),
    ("appliances_binding", "appliances_feed_all"),
    ("broker_appinstall", "appliances_feed_install"),
    ("hub_settings_guestshares", "appliances_feed_all"),
    ("hub_settings_appsetting", "appliances_feed_setting"),
]


def _install(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return  # the hub runs on Postgres; elsewhere the rev and the hints stay still
    sql = [FUNCTIONS]
    for table, fn in TRIGGERS:
        sql.append(f"DROP TRIGGER IF EXISTS appliances_feed ON {table};"
                   f"CREATE TRIGGER appliances_feed AFTER INSERT OR UPDATE OR DELETE ON {table} "
                   f"FOR EACH ROW EXECUTE FUNCTION {fn}();")
    sql.append("DROP TRIGGER IF EXISTS appliances_feed_commit ON appliances_feedtouch;"
               "CREATE CONSTRAINT TRIGGER appliances_feed_commit AFTER INSERT ON appliances_feedtouch "
               "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION appliances_feed_commit();")
    with schema_editor.connection.cursor() as cur:
        for stmt in sql:
            cur.execute(stmt)


def _remove(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cur:
        for table, _fn in TRIGGERS:
            cur.execute(f"DROP TRIGGER IF EXISTS appliances_feed ON {table}")
        cur.execute("DROP TRIGGER IF EXISTS appliances_feed_commit ON appliances_feedtouch")
        for fn in ("appliances_feed_commit()", "appliances_feed_wants(jsonb, jsonb)", "appliances_feed_setting()",
                   "appliances_feed_all()", "appliances_feed_install()", "appliances_feed_mapping()",
                   "appliances_feed_appliance_row()", "appliances_feed_delivery()",
                   "appliances_feed_delivery_of(bigint)", "appliances_feed_keyed()",
                   "appliances_feed_appliance(bigint)", "appliances_feed_note(text)"):
            cur.execute(f"DROP FUNCTION IF EXISTS {fn}")


class Migration(migrations.Migration):
    """M8a-1 (f): FeedTouch and the triggers that keep ViewRev and PendingChange. Rollback-safe: the previous
    image's writes fire them too (its PendingChange rows wait, one per install, for this image's flusher), and
    the new table has no DB FK."""

    dependencies = [
        ("appliances", "0011_app_view"),
        ("broker", "0021_wake_state"),
        ("hub_settings", "0013_guestshares_appliance_connectors"),
    ]

    operations = [
        migrations.CreateModel(
            name="FeedTouch",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("tx", models.BigIntegerField()),
                ("key", models.CharField(max_length=64)),
            ],
            options={"constraints": [models.UniqueConstraint(fields=("tx", "key"), name="feed_touch_once")]},
        ),
        migrations.RunPython(_install, _remove),
    ]
