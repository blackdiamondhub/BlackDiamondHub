#!/bin/sh
# An isolated Home Assistant for the hub's HA scope tests (network bdhnet,
# name hatha, nothing published). Prints nothing on success; the token is
# in /tmp/hafix/token.
set -e
docker rm -f hatha >/dev/null 2>&1 || true
docker run --rm -v /tmp:/t alpine rm -rf /t/hafix/config /t/hafix/media
mkdir -p /tmp/hafix/config/www/bdh/apps/hello /tmp/hafix/media
cp /tmp/hafix/configuration.yaml /tmp/hafix/config/
printf 'png' > /tmp/hafix/config/www/bdh/apps/hello/x.png
docker network create bdhnet >/dev/null 2>&1 || true
docker run -d --name hatha --network bdhnet -v /tmp/hafix/config:/config -v /tmp/hafix/media:/media \
  ghcr.io/home-assistant/home-assistant:stable >/dev/null
# A long-lived token (30 days), minted inside the fixture's own container.
docker exec -i hatha python - http://127.0.0.1:8123 < /tmp/hafix/onboard.py > /tmp/hafix/token
# demo entities come up a little after onboarding
sleep 20
docker exec hatha python -c "import homeassistant.const as c; print('HA', c.__version__)"