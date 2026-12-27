#!/usr/bin/env bash
# #597: rehearse a hub rollback past wall-screen speakers, on builder (Docker), before the release.
#
#   HUBIMG=<image with this tree's Python deps> [OLD=<older hub image> | OLD_REF=<older git ref>] \
#       bash scripts/rehearse_screen_speakers_rollback.sh
#
# HUBIMG may be the OLD image itself when requirements.txt hasn't changed (this tree runs from /w with its venv).
# Exit status: 0 only if every migration and every phase passed. REH_INJECT=phase (a check fails on purpose in
# phase 1) or REH_INJECT=migrate (the rollback migration is pointed at a migration that doesn't exist) prove that
# a failure gives a nonzero exit.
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
set -uo pipefail   # a phase's or a migration's failure isn't hidden by the grep/tail it is piped through
SFX=${SFX:-reh597}
OLD=${OLD:-ghcr.io/blackdiamondhub/blackdiamondhub/blackdiamondhub:sha-27f9169e74b9548b178f352a7d8d371ba05cc1de}  # GHCR tags carry the full SHA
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
die() { echo "REHEARSAL FAILED: $*"; exit 2; }
docker network create "$NET" >/dev/null || die "network $NET"
docker run -d --name "$PG" --network "$NET" -e POSTGRES_PASSWORD=postgres postgres:13 >/dev/null || die "postgres"
ENV="-e DB_NAME=reh -e DB_HOST=$PG -e DB_USER=postgres -e DB_PASSWORD=postgres -e DJANGO_SECRET_KEY=rehearsal-only -e ALLOWED_HOSTS=localhost,testserver"
docker run -d --name "$NEW" --network "$NET" $ENV -v "$W/new:/w" -v "$W/share:/share" -w /w --entrypoint sleep "$HUBIMG" infinity >/dev/null \
    || die "new container"
if [ -n "$OLD_REF$OLD_DIR" ]; then
    mkdir -p "$W/old"
    if [ -n "$OLD_DIR" ]; then cp -a "$OLD_DIR/." "$W/old/"; else git -C "$HERE" archive "$OLD_REF" | tar x -C "$W/old"; fi
    docker run -d --name "$OLDC" --network "$NET" $ENV -v "$W/old:/w" -v "$W/share:/share" -w /w --entrypoint sleep "$HUBIMG" infinity >/dev/null \
        || die "old container"
    OLDDIR=/w
else
    docker run -d --name "$OLDC" --network "$NET" $ENV -v "$W/share:/share" -w /app --entrypoint sleep "$OLD" infinity >/dev/null \
        || die "old container ($OLD)"
    OLDDIR=/app
fi
for i in $(seq 1 30); do docker exec "$PG" pg_isready -q -U postgres -h localhost && break; sleep 1; done
sleep 2
docker exec "$PG" psql -q -U postgres -c "create database reh" || die "create database"
PY='if [ -x /app/.venv/bin/python ]; then /app/.venv/bin/python "$@"; else python "$@"; fi'
run() {  # run <container> <dir> <phase>; the shell's exit status (pipefail), not grep's
    docker exec -e REH_PHASE="$3" -e REH_INJECT="${REH_INJECT:-}" -w "$2" "$1" sh -c "$PY" sh manage.py shell \
        -c "exec(open('/share/reh.py').read())" 2>&1 | { grep -v -e '^\s*$' -e UserWarning -e mw_instance || true; }
}
migrate() {  # migrate <container> <dir> [rollback]
    local target=()
    if [ "${REH_INJECT:-}" = migrate ] && [ "${3:-}" = rollback ]; then
        echo "(injected: migrate wallscreens 9999_missing)"; target=(wallscreens 9999_missing)
    fi
    docker exec -w "$2" "$1" sh -c "$PY" sh manage.py migrate --noinput "${target[@]}" 2>&1 | tail -n 2
}
STATUS=0
step() {  # step <what> <command...>: a failure is reported and fails the run
    "${@:2}" || { echo "FAILED: $1 (exit $?)"; STATUS=1; }
}
echo "== 1. this tree: migrate"; step "migrate (this tree)" migrate "$NEW" /w
step "phase populate" run "$NEW" /w populate
step "phase new" run "$NEW" /w new
echo "== 2. older hub (${OLD_REF:-${OLD_DIR:-$OLD}}): migrate"; step "migrate (older hub)" migrate "$OLDC" "$OLDDIR" rollback
step "phase old" run "$OLDC" "$OLDDIR" old
echo "== 3. this tree again: migrate"; step "migrate (this tree again)" migrate "$NEW" /w
step "phase new_again" run "$NEW" /w new_again
echo; [ "$STATUS" = 0 ] && echo "REHEARSAL PASSED" || echo "REHEARSAL FAILED"
if [ "${KEEP:-0}" != 1 ]; then
    docker exec "$NEW" sh -c 'rm -rf /share/*' >/dev/null 2>&1
    docker rm -f "$NEW" "$OLDC" "$PG" >/dev/null; docker network rm "$NET" >/dev/null
    docker run --rm -v "$W:/x" alpine rm -rf /x/new /x/old /x/share >/dev/null 2>&1; rm -rf "$W"
fi
exit $STATUS
