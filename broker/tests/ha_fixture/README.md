# Isolated Home Assistant fixture

For `broker.tests.test_ha_fixture` (scoped HA writes against a real HA). Never
point these tests at a hub's Home Assistant.

On builder.mi:

    mkdir -p /tmp/hafix && cp broker/tests/ha_fixture/* /tmp/hafix/
    sh /tmp/hafix/ha.sh          # container "hatha" on network bdhnet; token in /tmp/hafix/token
    HA_FIXTURE_URL=http://hatha:8123 HA_FIXTURE_TOKEN=$(cat /tmp/hafix/token) \
      python manage.py test broker.tests.test_ha_fixture   # from a container on bdhnet
    docker rm -f hatha

The token is a long-lived access token (30 days, minted over HA's websocket
API), so a run of any length never 401s; the tests fail at once, naming the
fixture, if it expires within 6 hours. Rerun `ha.sh` for a fresh HA and token.
Without the two variables the tests are skipped.
