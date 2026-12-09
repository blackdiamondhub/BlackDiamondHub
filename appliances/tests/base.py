"""Shared fixtures for the appliances tests."""
from datetime import timedelta

from django.utils import timezone

from broker.tests.base import make_install, manifest
from appliances import bindings
from appliances.models import Appliance, Mapping  # noqa: F401  (re-exported for the tests)

TYPE = "water_heater/1"

SPEC = {
    "integration": "econet",
    "device_model": "Rheem heat pump water heater",
    "roles": {
        "upper_temp": {"domain": "sensor", "match": "upper_tank_temperature", "required": True, "help": ""},
        "alarm": {"domain": "sensor", "match": "alarm_1", "required": False, "help": ""},
    },
    "freshness": {"upper_temp": 600},
    "default_freshness": 900,
}

GOOD_VALUES = {"online": True, "mode": "heat_pump", "hot_water_pct": 80, "upper_tank_temp": 51.0}


def limiter_on_clock(testcase, clock):
    """Run the broker's real rate limiter, at its production budgets, on ``clock()`` (seconds) for this test.

    Test-only seam. ``broker.ratelimit`` reads time only through its module's ``time.monotonic``; this swaps
    that module reference (not the global ``time.monotonic``) for a namespace whose only attribute is
    ``monotonic=clock``. A test that replays hours of reports on a fake clock must use it: otherwise the
    replay spends the limiter's real-clock budget in milliseconds, and passes or fails with CPU speed.
    """
    from types import SimpleNamespace
    from unittest import mock

    from broker import ratelimit

    patcher = mock.patch.object(ratelimit, "time", SimpleNamespace(monotonic=clock))
    patcher.start()
    testcase.addCleanup(patcher.stop)
    ratelimit.limiter.reset()  # buckets made on the real clock mean nothing on this one
    testcase.addCleanup(ratelimit.limiter.reset)


def connector_install(app_id="econet", grants=None):
    m = manifest(id=app_id, name="EcoNet", kind="connector", appliance_types=[TYPE], tiles=[], hooks=[],
                 settings=[], settings_pages=[], permissions=["appliances.report"])
    return make_install(app_id, grants=grants, manifest=m)


def appliance(install, key="heater", name="Water heater"):
    """An appliance read by ``install`` (an active ``added`` binding, as the Connectors page makes)."""
    return bindings.create_appliance(key, install, TYPE, name)


def mapping_stamp(key, spec=SPEC):
    """The mapping form's hidden `stamp` as the page would render it now, built from the connector's
    ``spec`` (a POST without it, or against another spec, is refused)."""
    from appliances.views import _mapping_stamp

    a = Appliance.objects.get(key=key)
    return _mapping_stamp(a, spec if bindings.active(a) is not None else None)


def approved_mapping(appliance, host="192.0.2.28", ha_instance="ha", **kw):
    fields = dict(
        version=1, esphome_host=host, ha_instance=ha_instance, ha_device="dev1",
        roles={"upper_temp": {"ha_entity": "sensor.econet_hpwh_upper_tank_temperature",
                              "esphome_object_id": "upper_tank_temperature"},
               "alarm": {"ha_entity": "sensor.econet_hpwh_alarm_1", "esphome_object_id": "alarm_1"}},
        spec=SPEC, approved_at=timezone.now() - timedelta(minutes=1), source="esphome",
        alive_at=timezone.now().timestamp(),
        role_seen={"upper_temp": {"at": timezone.now().timestamp(), "ok": True}},
    )
    fields.update(kw)
    return Mapping.objects.create(appliance=appliance, **fields)


def signal(code, family, severity, active=True, text=None, explains=(), howto=None):
    return {"code": code, "family": family, "severity": severity, "active": active,
            "text": text if text is not None else f"{code} reported", "guest_text": "", "howto": howto,
            "facts": {}, "explains": list(explains)}


def supervisor_runs_admitted(test, spec=SPEC, answer_mapping=True):
    """For a container connector in a test with no supervisor: the supervisor (``remote.live_image``)
    runs whatever build the hub admitted, and ``connector.mapping`` answers ``spec`` as a dispatch through
    it would, recording who answered (that build and the install's current token), so the commits that
    check it (connect, reconnect, a mapping save) see a real answer. Returns the mapping mock (None with
    `answer_mapping=False`, for tests of `connector.mapping` itself)."""
    from unittest import mock

    from bdh_sdk import appliances as ap

    from appliances import connector
    from broker import remote, tokens
    from broker.models import AppInstall

    def live(install, fresh=False):
        row = AppInstall.objects.filter(pk=getattr(install, "pk", install)).first()
        return (row.admitted_image or None) if row is not None else None

    def answer(install, image=connector.ANY):
        row = AppInstall.objects.get(pk=install.pk)
        if row.runtime == AppInstall.CONTAINER:
            connector._record((row.admitted_image, tokens.fingerprint(tokens.token_for(row))))
        return ap.MappingSpec.from_dict(spec)

    patcher = mock.patch.object(remote, "live_image", side_effect=live)
    patcher.start()
    test.addCleanup(patcher.stop)
    # A manifest this test stores as verified (`manifest_image`) was verified against the build that runs.
    patcher = mock.patch.object(remote, "running_image", side_effect=lambda install: (
        (AppInstall.objects.get(pk=install.pk).manifest_image or None) if install.is_container else ""))
    patcher.start()
    test.addCleanup(patcher.stop)
    if not answer_mapping:
        return None
    patcher = mock.patch("appliances.connector.mapping", side_effect=answer)
    asked = patcher.start()
    test.addCleanup(patcher.stop)
    return asked

def mint_page(**kw):
    """`broker.tickets.mint_page` as the hub's ticket view mints it: with the session's `vid` (M8 H1)."""
    from broker import tickets, visitor

    kw.setdefault("vid", visitor.vid(kw["session_key"]))
    return tickets.mint_page(**kw)


def vid_of(ticket):
    """The `vid` a page ticket was minted for, as the app's signed identity would carry it ("" if unreadable)."""
    from broker import tickets

    try:
        body, _ = tickets._open(ticket, tickets.PAGE, None)
    except tickets.BadTicket:
        return ""
    return body.get("vid") or ""


def with_vid(payload):
    """`payload` plus the `vid` of its ticket (SDK 0.67 sends it), unless it already says one."""
    if isinstance(payload.get("ticket"), str) and "vid" not in payload:
        return {**payload, "vid": vid_of(payload["ticket"])}
    return payload
