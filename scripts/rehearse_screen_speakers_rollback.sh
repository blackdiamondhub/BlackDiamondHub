#!/bin/sh
# #597: rehearse a hub rollback past wall-screen speakers, on builder (Docker), before the release.
#
#   HUBIMG=<image with this tree's Python deps> [OLD=<older hub image> | OLD_REF=<older git ref>] \
#       scripts/rehearse_screen_speakers_rollback.sh
#
# This tree and an older hub run against ONE populated Postgres database (scripts/rehearse_screen_speakers_rollback.py,
# one `manage.py shell` process per phase):
#   1. this tree: migrate, populate (two wall screens, one switched off; Sonos, Alexa and HA rows; Announcements and
#      SmartHQ settings holding display: ids), then the list, an announce and the Settings -> Speech Test;
#   2. the older hub: migrate (it ignores the new table), no screens in the picker, announce(detail=True) -> failed,
#      a screen-only default call -> AnnounceError, [sonos, screen] -> [screen], settings untouched, enrol/remove;
#   3. this tree again: screens back, the switch kept, settings identical.
# OLD is an image (default: the hub image this branch is based on); OLD_REF instead runs that commit of this repo's
# tree in HUBIMG, and OLD_DIR an unpacked older tree (for a builder short of disk). Everything is removed at the end (KEEP=1 keeps it).
set -u
SFX=${SFX:-reh597}
OLD=${OLD:-ghcr.io/blackdiamondhub/blackdiamondhub/blackdiamondhub:sha-27f9169}
OLD_REF=${OLD_REF:-}
OLD_DIR=${OLD_DIR:-}
HUBIMG=${HUBIMG:?set HUBIMG to an image with the hub tree Python deps}
HERE=$(cd "$(dirname "$0")/.." && pwd)
W=$(mktemp -d)
mkdir -p "$W/new" "$W/share"
if git -C "$HERE" rev-parse --git-dir >/dev/null 2>&1; then git -C "$HERE" archive HEAD | tar x -C "$W/new"
else cp -a "$HERE/." "$W/new/"; fi
cp "$HERE/scripts/rehearse_screen_speakers_rollback.py" "$W/share/reh.py"
NET=net-$SFX PG=pg-$SFX NEW=new-$SFX OLDC=old-$SFX
docker network create "$NET" >/dev/null
docker run -d --name "$PG" --network "$NET" -e POSTGRES_PASSWORD=postgres postgres:13 >/dev/null
ENV="-e DB_NAME=reh -e DB_HOST=$PG -e DB_USER=postgres -e DB_PASSWORD=postgres -e DJANGO_SECRET_KEY=rehearsal-only -e ALLOWED_HOSTS=localhost,testserver"
docker run -d --name "$NEW" --network "$NET" $ENV -v "$W/new:/w" -v "$W/share:/share" -w /w --entrypoint sleep "$HUBIMG" infinity >/dev/null
if [ -n "$OLD_REF$OLD_DIR" ]; then
    mkdir -p "$W/old"
    if [ -n "$OLD_DIR" ]; then cp -a "$OLD_DIR/." "$W/old/"; else git -C "$HERE" archive "$OLD_REF" | tar x -C "$W/old"; fi
    docker run -d --name "$OLDC" --network "$NET" $ENV -v "$W/old:/w" -v "$W/share:/share" -w /w --entrypoint sleep "$HUBIMG" infinity >/dev/null
    OLDDIR=/w
else
    docker run -d --name "$OLDC" --network "$NET" $ENV -v "$W/share:/share" -w /app --entrypoint sleep "$OLD" infinity >/dev/null
    OLDDIR=/app
fi
for i in $(seq 1 30); do docker exec "$PG" pg_isready -q -U postgres -h localhost && break; sleep 1; done
sleep 2
docker exec "$PG" psql -q -U postgres -c "create database reh"
PY='if [ -x /app/.venv/bin/python ]; then /app/.venv/bin/python "$@"; else python "$@"; fi'
run() {  # run <container> <dir> <phase>
    docker exec -e REH_PHASE="$3" -w "$2" "$1" sh -c "$PY" sh manage.py shell -c "exec(open('/share/reh.py').read())" 2>&1 \
        | grep -v -e '^\s*$' -e UserWarning -e mw_instance
}
migrate() { docker exec -w "$2" "$1" sh -c "$PY" sh manage.py migrate --noinput 2>&1 | tail -n 2; }
STATUS=0
echo "== 1. this tree: migrate"; migrate "$NEW" /w
run "$NEW" /w populate || STATUS=1
run "$NEW" /w new || STATUS=1
echo "== 2. older hub (${OLD_REF:-${OLD_DIR:-$OLD}}): migrate"; migrate "$OLDC" "$OLDDIR"
run "$OLDC" "$OLDDIR" old || STATUS=1
echo "== 3. this tree again: migrate"; migrate "$NEW" /w
run "$NEW" /w new_again || STATUS=1
echo; [ "$STATUS" = 0 ] && echo "REHEARSAL PASSED" || echo "REHEARSAL FAILED"
if [ "${KEEP:-0}" != 1 ]; then
    docker exec "$NEW" sh -c 'rm -rf /share/*' >/dev/null 2>&1
    docker rm -f "$NEW" "$OLDC" "$PG" >/dev/null; docker network rm "$NET" >/dev/null
    docker run --rm -v "$W:/x" alpine rm -rf /x/new /x/old /x/share >/dev/null 2>&1; rm -rf "$W"
fi
exit $STATUS
