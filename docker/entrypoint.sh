#!/bin/bash
# Container start: back up the database if migrations are pending, migrate,
# then serve the ASGI app with Daphne.
#
# DB_USER/DB_PASSWORD is the login the running site uses. If
# DB_MIGRATE_USER/DB_MIGRATE_PASSWORD is set, the backup and migrations run as
# that login instead (the table owner), and it is removed from the environment
# before Daphne starts, so the site can only read and write rows.
set -uo pipefail

cd /app
source /app/.venv/bin/activate

BACKUP_DIR="${BACKUP_DIR:-/backups}"
BACKUP_KEEP="${BACKUP_KEEP:-10}"
MIGRATE_USER="${DB_MIGRATE_USER:-${DB_USER:-postgres}}"
MIGRATE_PASSWORD="${DB_MIGRATE_PASSWORD:-${DB_PASSWORD:-}}"
unset DB_MIGRATE_USER DB_MIGRATE_PASSWORD

log() { echo "[entrypoint] $*"; }
as_migrator() { DB_USER="$MIGRATE_USER" DB_PASSWORD="$MIGRATE_PASSWORD" "$@"; }

# Wait for the database (the container may start before Postgres is reachable).
for attempt in $(seq 1 30); do
    if python manage.py shell -c "from django.db import connection; connection.ensure_connection()" >/dev/null 2>&1; then
        break
    fi
    log "database not reachable yet (attempt $attempt/30)"
    sleep 2
done

if as_migrator python manage.py migrate --check >/dev/null 2>&1; then
    log "no pending migrations"
else
    log "pending migrations; backing up database first"
    mkdir -p "$BACKUP_DIR"
    backup="$BACKUP_DIR/${DB_NAME:-db}-$(date +%Y%m%d-%H%M%S).sql.gz"
    if PGPASSWORD="$MIGRATE_PASSWORD" pg_dump -h "${DB_HOST:-localhost}" -U "$MIGRATE_USER" "${DB_NAME:-postgres}" | gzip > "$backup"; then
        log "backup written to $backup"
        ls -1t "$BACKUP_DIR"/*.sql.gz 2>/dev/null | tail -n +"$((BACKUP_KEEP + 1))" | xargs -r rm -f
    else
        log "ERROR: database backup failed; not migrating"
        rm -f "$backup"
        exit 1
    fi
    as_migrator python manage.py migrate --noinput || { log "ERROR: migrate failed"; exit 1; }
fi

# The appliance history database (HISTORY_DB_*, its own role) is optional: the hub runs
# without it, so a failed history migrate only logs and the hub still starts.
if [ -n "${HISTORY_DB_NAME:-}" ]; then
    python manage.py migrate --database history --noinput || log "WARNING: history database migrate failed"
fi

unset MIGRATE_USER MIGRATE_PASSWORD
# One daphne, several listeners (broker/proxy.py routes by port):
#   PORT (8000)        the hub, on every interface
#   BROKER_PORT (8099) the broker RPC for app containers; bind it to the docker
#                      bridge (BROKER_BIND=172.17.0.1), never to the LAN
#   APP_PORT_BASE..+APP_PORTS-1 (9100..9147) each container app's UI, proxied
endpoints=(-e "tcp:port=${PORT:-8000}:interface=0.0.0.0")
endpoints+=(-e "tcp:port=${BROKER_PORT:-8099}:interface=${BROKER_BIND:-127.0.0.1}")
app_base="${APP_PORT_BASE:-9100}"
for ((i = 0; i < ${APP_PORTS:-48}; i++)); do
    endpoints+=(-e "tcp:port=$((app_base + i)):interface=0.0.0.0")
done
# Nightly app updates (the command itself only acts during the 03:00 hour).
if [ -n "${BDH_SUPERVISOR_SOCKET:-}" ]; then
    # Once the broker is listening, install site.toml apps that are missing.
    ( sleep 60; BDH_PROCESS=siteinstall python manage.py app_siteinstall || true ) &
    # The first pass soon after start also tells the supervisor each app's
    # auto-update setting (#505); later passes keep it in step.
    ( sleep 75; while true; do BDH_PROCESS=autoupdate python manage.py app_autoupdate --nightly || true; sleep 1800; done ) &
    # Apps' manifests are checked against the image they run
    # (hub/guest_access.py): shortly after start (also starting, once, shared
    # apps never verified), then every 15 minutes. Each pass also starts one
    # stopped on-demand app that is waiting (only if idle, never one an admin
    # stopped), so an app rebuilt while asleep doesn't stay held, its home
    # shortcuts hidden, until someone opens it.
    ( sleep 90; BDH_PROCESS=guestverify python manage.py guest_verify --wake-legacy --wake-idle || true
      while sleep 900; do BDH_PROCESS=guestverify python manage.py guest_verify --wake-idle || true; done ) &
fi
# Announce the hub over mDNS so displays can find it (BDH_MDNS=off to stop).
( until python manage.py mdns_advertise; do sleep 30; done ) &
# Daily: delete expired sessions (CSRF tokens live in sessions, so every
# anonymous visitor gets a row).
( while sleep 86400; do python manage.py clearsessions || true; done ) &
# Hourly: old app-share revisions and blobs nothing uses any more.
( while sleep 3600; do python manage.py shares_gc >/dev/null || true; done ) &
# Daily: spoken clips (Settings → Speech) unused for 90 days.
( while sleep 86400; do python manage.py speech_prune >/dev/null || true; done ) &
# MCP (hub_mcp): its own daphne, without --proxy-headers so the peer address is
# real. A crash or a taken port only stops this loop's daphne, never the hub.
# MCP_PORT=0 turns it off; Settings → MCP access also has an on/off switch.
if [ "${MCP_PORT:-8097}" != "0" ]; then
    ( delay=5
      while true; do
          BDH_PROCESS=mcp daphne -e "tcp:port=${MCP_PORT:-8097}:interface=0.0.0.0" hub_mcp.asgi:application
          log "daphne-mcp exited ($?); restarting in ${delay}s"
          sleep "$delay"
          delay=$(( delay < 300 ? delay * 2 : 300 ))
      done ) &
fi
# BDH_PROCESS names each process's log file (hub_mcp/logfiles.py); set per
# command, never exported, so children don't share a file.
# No --proxy-headers: nothing proxies the hub, so the peer address is real and
# an X-Forwarded-For from a client can't pose as another screen (hub.screens).
BDH_PROCESS=web exec daphne "${endpoints[@]}" BlackDiamondHub.asgi:application
