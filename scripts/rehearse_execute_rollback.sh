#!/bin/sh
# M5 H2 §11: rehearse a hub rollback past the execute path, on builder (Docker), before a release.
#
#   HUBIMG=<image with this tree's Python deps> scripts/rehearse_execute_rollback.sh
#
# This tree (H2) and an older hub image (OLD, default 44fc97f) run against ONE Postgres database migrated by
# H2. Each phase is its own process (`manage.py shell`, scripts/rehearse_execute_rollback.py); a phase that
# "stops the hub" exits with the connector held, as a rollback would leave it. Cases:
#   1. no permit issued: an attempt parked before preflight -> quiesce -> old image (its preflight, two
#      sweeps, its dispatcher) -> H2 back, --off. Pass: 0 vendor writes, no new attempt, no replay.
#   2. a permit issued: the connector holds its permit before its write -> quiesce (TIMED_OUT) -> old image;
#      the connector is released, writes once and reports late -> H2 back, --off, the late report again.
#      Pass: exactly 1 vendor write, the command stays TIMED_OUT, no new attempt, no replay.
#   3. negative control, no quiesce: the old image's preflight grants a permit (the rehearsal can fail).
#
# Everything it makes carries the suffix SFX and is removed at the end (KEEP=1 keeps it).
set -u
SFX=${SFX:-reh}
OLD=${OLD:-ghcr.io/blackdiamondhub/blackdiamondhub/blackdiamondhub:sha-44fc97f35f479af869d9d6d21bd42200b6d97575}
HUBIMG=${HUBIMG:?set HUBIMG to an image with the hub tree Python deps}
HERE=$(cd "$(dirname "$0")/.." && pwd)
W=$(mktemp -d)
mkdir -p "$W/new" "$W/share"
git -C "$HERE" archive HEAD | tar x -C "$W/new"
cp "$HERE/scripts/rehearse_execute_rollback.py" "$W/share/reh.py"
NET=net-$SFX PG=pg-$SFX NEW=new-$SFX OLDC=old-$SFX
docker network create "$NET" >/dev/null
docker run -d --name "$PG" --network "$NET" -e POSTGRES_PASSWORD=postgres postgres:13 >/dev/null
ENV="-e DB_NAME=reh -e DB_HOST=$PG -e DB_USER=postgres -e DB_PASSWORD=postgres -e DJANGO_SECRET_KEY=rehearsal-only -e ALLOWED_HOSTS=localhost,testserver"
docker run -d --name "$NEW" --network "$NET" $ENV -v "$W/new:/w" -v "$W/share:/share" -w /w "$HUBIMG" sleep infinity >/dev/null
docker run -d --name "$OLDC" --network "$NET" $ENV -v "$W/share:/share" -w /app --entrypoint sleep "$OLD" infinity >/dev/null
for i in $(seq 1 30); do docker exec "$PG" pg_isready -q -U postgres -h localhost && break; sleep 1; done
sleep 2
docker exec "$PG" psql -q -U postgres -c "create database reh"
echo "== migrate (H2)"; docker exec "$NEW" python manage.py migrate --noinput 2>&1 | tail -2
new() { echo; echo "== H2: $1"; docker exec -e REH_PHASE="$1" "$NEW" python manage.py shell -c "exec(open('/share/reh.py').read())" 2>&1 | grep -v -e '^\s*$' -e UserWarning -e mw_instance; }
old() { echo; echo "== old image: $1"; docker exec -e REH_PHASE="$1" "$OLDC" sh -c ". /app/.venv/bin/activate && python manage.py shell -c \"exec(open('/share/reh.py').read())\"" 2>&1 | grep -v -e '^\s*$' -e UserWarning -e mw_instance; }
# Case 1: no permit issued
new new_park_A; new new_quiesce; old old_A; new new_back_A
# Case 2: a permit already issued
new new_permit_B; new new_quiesce; old old_B; new new_back_B
# Case 3: negative control, no quiesce
new new_park_C; old old_neg_C
echo; echo "== vendor writes:"; cat "$W/share/vendor_writes.log" 2>/dev/null
echo "(total $(cat "$W/share/vendor_writes.log" 2>/dev/null | wc -l); expected 2: B's one write under its H2 permit, C's negative-control write)"
if [ "${KEEP:-0}" != 1 ]; then
    docker exec "$NEW" sh -c 'rm -rf /w/* /share/*' >/dev/null 2>&1
    docker rm -f "$NEW" "$OLDC" "$PG" >/dev/null; docker network rm "$NET" >/dev/null; rm -rf "$W"
fi
