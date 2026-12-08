from django.db import migrations, models

# M8a-1 (f), plan §2.4: the view revision and the live hints, kept by the database itself.
#
# Every table ``appliances.view`` reads has a row trigger that notes the appliance it touched (or "*" for a
# change that can alter who sees which appliances, "" for the hub's own incidents) in appliances_feedtouch,
# keyed by the transaction. A deferred constraint trigger folds them at commit: one ViewRev bump and one
# merged PendingChange row per install that may read appliances, then deletes them. So:
#   - every writer is covered, ``.update()``, raw SQL and the previous image included, with no call to forget;
#   - a rolled-back transaction or savepoint leaves nothing (its notes roll back with it);
#   - the one hot row (ViewRev) is locked last, at commit, by every writer alike, and PendingChange only
#     after it (or alone, by the flusher's clear; an uninstall leaves the gone install's row to its fold):
#     one lock order, no deadlock;
#   - a transaction notes each key once, however many rows of it change (a multi-sensor report);
#   - every write that can change who may see an appliance (its binding, its key, type, connector or removal,
#     its mapping's state, its connector install) takes that appliance's visibility fence exclusively, in the
#     same trigger: a live hint that names it holds the fence shared from the check to the send (r2 H1).
#     Readings never take it;
#   - who reads an appliance and that connector's authority are serialised by a per-connector fence, before
#     any appliance fence (r3 H1): a binding write (any path, bulk and raw included) holds its old and new
#     connectors' fences shared; a connector install's change holds its own exclusively, then fences the
#     appliances it reads. Connector fence, then appliance fence, everywhere.
#   - a change a tile's status line depends on (an appliance's verdict; an incident opening, closing, changing
#     severity, family, visibility or acknowledgement; Offline is an incident) is noted again as "!<key>"
#     ("!" for the hub's own): the fold keeps those apart, in PendingChange.status_keys, and the flusher
#     invalidates the recipients' tile status for the roles that can see the key (f2, plan §2.10).
# The notes are written in READ COMMITTED only: a write inside a REPEATABLE READ snapshot (view.snapshot is
# read-only) would make the commit-time bump a serialization failure, so it fails at once instead.

FUNCTIONS = r"""
-- The connector fence of install ``pk`` (r3 H1; class 0x0B10, ``appliances.feed.CONNECTOR_CLASS``): shared
-- by every write of a binding to or from it, exclusive by a change of the install itself. So a binding can't
-- join or leave a connector while that connector's authority (its publisher, its state) is changing.
CREATE OR REPLACE FUNCTION appliances_connector_fence(pk bigint, exclusive boolean) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF pk IS NULL THEN
        RETURN;
    END IF;
    IF exclusive THEN
        PERFORM pg_advisory_xact_lock(2832, (pk % 2147483647)::integer);
    ELSE
        PERFORM pg_advisory_xact_lock_shared(2832, (pk % 2147483647)::integer);
    END IF;
END $$;

-- The visibility fence of appliance ``pk`` (r2 H1; class 0x0B0F, ``appliances.feed.VISIBILITY_CLASS``):
-- exclusive here, to the end of the writer's transaction; shared (and only tried, never waited on) by
-- ``appliances.feed.deliver`` while it names the appliance. Two pks that share a lock id only wait more.
-- Its connector's fence first, shared (r3 H1: connector, then appliance).
CREATE OR REPLACE FUNCTION appliances_visibility_fence(pk bigint) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    c bigint;
BEGIN
    IF pk IS NOT NULL THEN
        FOR c IN SELECT DISTINCT install_id FROM appliances_binding
                  WHERE appliance_id = pk AND until IS NULL AND install_id IS NOT NULL ORDER BY 1 LOOP
            PERFORM appliances_connector_fence(c, false);
        END LOOP;
        PERFORM pg_advisory_xact_lock(2831, (pk % 2147483647)::integer);
    END IF;
END $$;

-- A binding (connect, rebind, unbind, a publisher change): who may see the appliance. Its old and new
-- connectors' fences first, shared, in id order (r3 H1), whatever wrote it (bulk and raw writes too).
CREATE OR REPLACE FUNCTION appliances_feed_binding() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    a bigint := CASE WHEN TG_OP = 'INSERT' THEN NULL ELSE OLD.install_id END;
    b bigint := CASE WHEN TG_OP = 'DELETE' THEN NULL ELSE NEW.install_id END;
BEGIN
    PERFORM appliances_connector_fence(least(a, b), false);
    PERFORM appliances_connector_fence(greatest(a, b), false);
    IF TG_OP <> 'INSERT' THEN
        PERFORM appliances_visibility_fence(OLD.appliance_id);
    END IF;
    IF TG_OP <> 'DELETE' THEN
        PERFORM appliances_visibility_fence(NEW.appliance_id);
    END IF;
    PERFORM appliances_feed_note('*');
    RETURN NULL;
END $$;

-- What this transaction has noted already ("|k|" for a key, "|#pk|" for an appliance looked up), so a
-- report that writes a dozen sensors of one appliance notes it once (r1 L6). A transaction-local setting:
-- a rolled-back savepoint takes its marks back with its notes, and the fold clears them with the notes.
CREATE OR REPLACE FUNCTION appliances_feed_seen(mark text) RETURNS boolean LANGUAGE plpgsql AS $$
DECLARE
    seen text := coalesce(nullif(current_setting('appliances.feed_seen', true), ''), '|');
BEGIN
    IF position('|' || mark || '|' in seen) > 0 THEN
        RETURN true;
    END IF;
    PERFORM set_config('appliances.feed_seen', seen || mark || '|', true);
    RETURN false;
END $$;

CREATE OR REPLACE FUNCTION appliances_feed_note(k text) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    IF k IS NULL THEN
        RETURN;
    END IF;
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'appliances feed: a write to a table appliances.view reads, in a % transaction',
            current_setting('transaction_isolation');
    END IF;
    IF appliances_feed_seen(k) THEN
        RETURN;
    END IF;
    INSERT INTO appliances_feedtouch (tx, key) VALUES (txid_current(), k) ON CONFLICT DO NOTHING;
END $$;

CREATE OR REPLACE FUNCTION appliances_feed_appliance(pk bigint) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    IF pk IS NULL THEN
        PERFORM appliances_feed_note('');
    ELSIF NOT appliances_feed_seen('#' || pk) THEN
        -- Gone already (a cascade): the appliance's own delete noted "*".
        PERFORM appliances_feed_note((SELECT key FROM appliances_appliance WHERE id = pk));
    END IF;
END $$;

-- A change a status line depends on (f2, plan §2.10): "!<key>", "!" for the hub's own incidents. Once per
-- appliance per transaction, like its key.
CREATE OR REPLACE FUNCTION appliances_feed_status(pk bigint) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    k text;
BEGIN
    IF pk IS NULL THEN
        PERFORM appliances_feed_note('!');
    ELSIF NOT appliances_feed_seen('!#' || pk) THEN
        SELECT key INTO k FROM appliances_appliance WHERE id = pk;
        -- Gone already (a cascade): the appliance's own delete noted "*", which invalidates every role.
        IF k IS NOT NULL THEN
            PERFORM appliances_feed_note('!' || k);
        END IF;
    END IF;
END $$;

-- An incident: its appliance's key, and a status note when what a status line says can change.
CREATE OR REPLACE FUNCTION appliances_feed_incident() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        PERFORM appliances_feed_appliance(OLD.appliance_id);
    END IF;
    IF TG_OP <> 'DELETE' THEN
        PERFORM appliances_feed_appliance(NEW.appliance_id);
    END IF;
    IF TG_OP <> 'UPDATE' OR OLD.state IS DISTINCT FROM NEW.state OR OLD.severity IS DISTINCT FROM NEW.severity
            OR OLD.family IS DISTINCT FROM NEW.family OR OLD.appliance_id IS DISTINCT FROM NEW.appliance_id
            OR OLD.hidden IS DISTINCT FROM NEW.hidden
            OR OLD.acknowledged_at IS DISTINCT FROM NEW.acknowledged_at THEN
        IF TG_OP <> 'INSERT' THEN
            PERFORM appliances_feed_status(OLD.appliance_id);
        END IF;
        IF TG_OP <> 'DELETE' THEN
            PERFORM appliances_feed_status(NEW.appliance_id);
        END IF;
    END IF;
    RETURN NULL;
END $$;

-- A command's attempt (the caps the view shows): its command's appliance.
CREATE OR REPLACE FUNCTION appliances_feed_command_of(c uuid) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    a bigint;
BEGIN
    IF c IS NULL THEN
        RETURN;
    END IF;
    SELECT appliance_id INTO a FROM appliances_command WHERE command_id = c;
    IF FOUND THEN
        PERFORM appliances_feed_appliance(a);
    END IF;
END $$;

CREATE OR REPLACE FUNCTION appliances_feed_attempt() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        PERFORM appliances_feed_command_of(OLD.command_id);
    END IF;
    IF TG_OP <> 'DELETE' THEN
        PERFORM appliances_feed_command_of(NEW.command_id);
    END IF;
    RETURN NULL;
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
        IF OLD.verdict IS DISTINCT FROM NEW.verdict THEN
            PERFORM appliances_feed_status(NEW.id);
        END IF;
    ELSE
        IF TG_OP <> 'INSERT' THEN
            PERFORM appliances_visibility_fence(OLD.id);
        END IF;
        IF TG_OP <> 'DELETE' THEN
            PERFORM appliances_visibility_fence(NEW.id);
        END IF;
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
        IF TG_OP <> 'INSERT' THEN
            PERFORM appliances_visibility_fence(OLD.appliance_id);
        END IF;
        IF TG_OP <> 'DELETE' THEN
            PERFORM appliances_visibility_fence(NEW.appliance_id);
        END IF;
        PERFORM appliances_feed_note('*');
    END IF;
    RETURN NULL;
END $$;

-- An install: its grants, token, publisher, image or enabled state. Only the save stamp: nothing. An
-- install that could read appliances before the change is told too ("@<pk>"), even when it can't now: a
-- manifest that drops its last appliance permission still gets its "*" (r1 M5). A connector install's change
-- (its publisher, its state) fences the appliances it reads (r2 H1), in pk order.
CREATE OR REPLACE FUNCTION appliances_feed_install() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    a bigint;
BEGIN
    IF TG_OP <> 'UPDATE' OR (to_jsonb(OLD) - '{updated,manifest_fetched_at}'::text[])
            IS DISTINCT FROM (to_jsonb(NEW) - '{updated,manifest_fetched_at}'::text[]) THEN
        IF TG_OP <> 'INSERT' THEN
            -- Exclusive first: no binding joins or leaves it until this commits; then the ones it has now.
            PERFORM appliances_connector_fence(OLD.id, true);
            FOR a IN SELECT DISTINCT appliance_id FROM appliances_binding
                      WHERE install_id = OLD.id AND until IS NULL ORDER BY 1 LOOP
                PERFORM appliances_visibility_fence(a);
            END LOOP;
        END IF;
        PERFORM appliances_feed_note('*');
        IF TG_OP = 'UPDATE' AND OLD.enabled
                AND appliances_feed_wants(OLD.requested_permissions, OLD.granted_permissions) THEN
            PERFORM appliances_feed_note('@' || OLD.id);
        END IF;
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

-- Whether an install may read appliances (or asked to): a consumer grant, never a connector's report
-- (f2 ruling: a report-only connector gets no hints).
CREATE OR REPLACE FUNCTION appliances_feed_wants(req jsonb, granted jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $$
    SELECT EXISTS (
        SELECT 1 FROM jsonb_array_elements_text(
            (CASE WHEN jsonb_typeof(req) = 'array' THEN req ELSE '[]'::jsonb END)
            || (CASE WHEN jsonb_typeof(granted) = 'array' THEN granted ELSE '[]'::jsonb END)) p
        WHERE p ~ '^appliances\.(read|history|control)(:|$)')
$$;

-- At commit: this transaction's notes, folded. Fired once per note; the first does the work.
CREATE OR REPLACE FUNCTION appliances_feed_commit() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    n integer;
    every boolean;
    ks jsonb;
    st jsonb;
    was bigint[];
    r bigint;
BEGIN
    WITH gone AS (DELETE FROM appliances_feedtouch WHERE tx = txid_current() RETURNING key)
    SELECT count(*), coalesce(bool_or(key = '*'), false),
           coalesce(jsonb_agg(DISTINCT key) FILTER (WHERE key <> '*' AND key NOT LIKE '@%'
                                                      AND key NOT LIKE '!%'), '[]'::jsonb),
           coalesce(jsonb_agg(DISTINCT substr(key, 2)) FILTER (WHERE key LIKE '!%'), '[]'::jsonb),
           coalesce(array_agg(substr(key, 2)::bigint) FILTER (WHERE key LIKE '@%'), '{}'::bigint[])
      INTO n, every, ks, st, was FROM gone;
    PERFORM set_config('appliances.feed_seen', '', true);
    IF n = 0 THEN
        RETURN NULL;
    END IF;
    -- ViewRev first, then PendingChange: the one order every writer of PendingChange keeps (r1 M2).
    INSERT INTO appliances_viewrev AS v (id, rev) VALUES (1, 1)
        ON CONFLICT (id) DO UPDATE SET rev = v.rev + 1 RETURNING v.rev INTO r;
    -- Gone installs' rows (an uninstall doesn't cascade to them: it would lock them before ViewRev).
    DELETE FROM appliances_pendingchange p
     WHERE NOT EXISTS (SELECT 1 FROM broker_appinstall i WHERE i.id = p.install_id);
    -- Installs that may read appliances, or asked to (a revoked one learns "*" too), and any that could
    -- before this transaction.
    INSERT INTO appliances_pendingchange AS p (install_id, keys, all_keys, status_keys, rev, updated_at)
        SELECT i.id, CASE WHEN every THEN '[]'::jsonb ELSE ks END, every, st, r, now()
          FROM broker_appinstall i
         WHERE (i.enabled AND appliances_feed_wants(i.requested_permissions, i.granted_permissions))
            OR i.id = ANY (was)
         ORDER BY i.id
        ON CONFLICT (install_id) DO UPDATE SET
            all_keys = p.all_keys OR EXCLUDED.all_keys,
            keys = CASE WHEN p.all_keys OR EXCLUDED.all_keys THEN '[]'::jsonb
                        ELSE (SELECT coalesce(jsonb_agg(DISTINCT e), '[]'::jsonb)
                                FROM jsonb_array_elements_text(p.keys || EXCLUDED.keys) e) END,
            status_keys = (SELECT coalesce(jsonb_agg(DISTINCT e), '[]'::jsonb)
                             FROM jsonb_array_elements_text(p.status_keys || EXCLUDED.status_keys) e),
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
    ("appliances_incident", "appliances_feed_incident"),
    ("appliances_delivery", "appliances_feed_delivery"),
    ("appliances_controlapproval", "appliances_feed_keyed"),
    ("appliances_command", "appliances_feed_keyed"),
    ("appliances_commandattempt", "appliances_feed_attempt"),
    ("appliances_intent", "appliances_feed_keyed"),
    ("appliances_controloverride", "appliances_feed_keyed"),
    ("appliances_mapping", "appliances_feed_mapping"),
    ("appliances_binding", "appliances_feed_binding"),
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
                   "appliances_feed_delivery_of(bigint)", "appliances_feed_attempt()",
                   "appliances_feed_command_of(uuid)", "appliances_feed_keyed()", "appliances_feed_incident()",
                   "appliances_feed_status(bigint)",
                   "appliances_feed_appliance(bigint)", "appliances_feed_note(text)",
                   "appliances_feed_seen(text)", "appliances_feed_binding()",
                   "appliances_visibility_fence(bigint)", "appliances_connector_fence(bigint, boolean)"):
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
        # f2 (plan §2.10): what a tile's status line depends on, kept apart from the hint's keys.
        migrations.AddField(model_name="pendingchange", name="status_keys",
                            field=models.JSONField(default=list, db_default=[])),
        migrations.RunPython(_install, _remove),
    ]
