"""An image the hub hasn't admitted is never dispatched to, and its answers are never accepted, even when
the hub's cached view of the supervisor still shows the old one (review finding 1); and a CLI token
rotation goes through the managed lifecycle (finding 4).

Class tests: the supervisor swaps the connector's image on its own, and the hub's cached view hasn't
seen it. Every way a call reaches the connector (the first send, the send after a wake, the token
retry, the answer coming back) and every way a report reaches the hub is checked against the image
the supervisor runs now."""
import io
import json
from unittest.mock import Mock, patch

import requests
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from appliances import bindings, connector
from appliances.models import CurrentValue
from broker import remote, services, tokens
from broker.models import AppInstall

from .base import auth, make_install, manifest
from .test_rebuilds import IMG_A, IMG_B, RebuildTestCase
from .test_supervisor import SUPERVISOR

TYPE = "water_heater/1"
SPEC = {"integration": "econet", "device_model": "x",
        "roles": {"t": {"domain": "sensor", "match": "t", "required": True, "help": ""}},
        "freshness": {}, "default_freshness": 900}


def ok_response():
    r = Mock(status_code=200)
    r.json.return_value = SPEC
    return r


@override_settings(**SUPERVISOR)
class HeldImageTests(RebuildTestCase):
    def setUp(self):
        super().setUp()
        m = manifest(id="hello", version="1.0.0", kind="connector", appliance_types=[TYPE], tiles=[], hooks=[],
                     settings=[], settings_pages=[], permissions=["appliances.report"])
        self.record = make_install("hello", runtime=AppInstall.CONTAINER, version="1.0.0", approved_network="none",
                                   manifest=m, requested=["appliances.report"], grants=["appliances.report"])
        AppInstall.objects.filter(pk=self.record.pk).update(publisher="x", admitted_image=IMG_A, manifest_image=IMG_A)
        self.record.refresh_from_db()
        self.sup.seed("hello", version="1.0.0", slot=self.record.slot, image=IMG_A)
        self.heater = bindings.create_appliance("heater", self.record, TYPE, "Water heater")
        for name, value in (("_upstream", "http://app"), ("_ready", None)):
            patcher = patch.object(remote, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # The hub's cached view keeps saying IMG_A whatever the supervisor runs now.
        real = remote.live_image

        def cached_stays_old(install, fresh=False):
            return real(install, fresh=True) if fresh else IMG_A

        patcher = patch.object(remote, "live_image", side_effect=cached_stays_old)
        patcher.start()
        self.addCleanup(patcher.stop)

    def swap(self):
        self.sup.state["hello"]["image"] = IMG_B

    # -- reports (inbound) -------------------------------------------------------------------------------

    def report(self):
        return self.client.post("/_broker/rpc/appliances.report",
                                json.dumps({"key": "heater", "values": {"hot_water_pct": 80}}),
                                content_type="application/json", SERVER_PORT="8099",
                                HTTP_AUTHORIZATION=auth(self.record))

    def test_a_report_from_a_swapped_image_is_refused_though_the_cached_view_is_old(self):
        self.assertEqual(self.report().status_code, 200)
        before = CurrentValue.objects.count()
        self.swap()
        self.assertEqual(self.report().status_code, 404)
        self.assertEqual(CurrentValue.objects.count(), before)
        self.assertIsNotNone(bindings.active(self.heater), "the connection itself stays (as ruled)")

    def test_the_ticket_carries_the_admitted_image(self):
        self.assertEqual(bindings.ticket(self.heater).image, IMG_A)
        self.assertIsNotNone(bindings.capture(self.record, "heater"))
        self.swap()
        self.assertIsNone(bindings.capture(self.record, "heater"))

    # -- calls to the connector (outbound) ---------------------------------------------------------------

    def test_nothing_is_sent_to_a_swapped_image(self):
        self.swap()
        with patch.object(requests, "request") as sent:
            with self.assertRaises(connector.ConnectorError):
                connector.mapping(self.record, image=IMG_A)
            with self.assertRaises(connector.ConnectorError):
                connector.mapping(self.record)  # unpinned: still only an admitted image
        sent.assert_not_called()

    def test_a_swap_during_the_wake_stops_the_send_after_it(self):
        calls = []

        def request(*a, **k):
            calls.append(a)
            raise requests.ConnectionError("asleep")

        def wake(install):
            self.swap()  # it came up on another image
            return True

        with patch.object(requests, "request", side_effect=request), patch.object(remote, "_wake", side_effect=wake):
            with self.assertRaises(connector.ConnectorError):
                connector.mapping(self.record, image=IMG_A)
        self.assertEqual(len(calls), 1, "nothing sent after the wake")

    def test_a_swap_before_the_token_retry_stops_the_retry(self):
        calls = []

        def request(*a, **k):
            calls.append(a)
            self.swap()
            return Mock(status_code=401)

        def send_signed(install, send):
            first = send("old")
            return send("new") if first.status_code == 401 else first

        with patch.object(requests, "request", side_effect=request), \
                patch.object(remote, "send_signed", side_effect=send_signed):
            with self.assertRaises(connector.ConnectorError):
                connector.mapping(self.record, image=IMG_A)
        self.assertEqual(len(calls), 1, "the retry was not sent")

    def test_an_answer_from_an_image_swapped_meanwhile_is_dropped(self):
        response = ok_response()

        def request(*a, **k):
            self.swap()
            return response

        with patch.object(requests, "request", side_effect=request), \
                patch.object(remote, "send_signed", side_effect=lambda install, send: send("t")):
            with self.assertRaises(connector.ConnectorError):
                connector.mapping(self.record, image=IMG_A)
        response.close.assert_called_once()

    def test_the_admitted_image_is_still_called(self):
        with patch.object(requests, "request", return_value=ok_response()) as sent, \
                patch.object(remote, "send_signed", side_effect=lambda install, send: send("t")):
            spec = connector.mapping(self.record, image=IMG_A)
        self.assertEqual(list(spec.roles), ["t"])
        sent.assert_called_once()


@override_settings(**SUPERVISOR)
class CliRotationTests(RebuildTestCase):
    """``broker_app --rotate`` on a supervisor-managed app goes through the same service as Manage
    (lease, supervisor settings); the container's token is what is asserted, not only the row."""

    def setUp(self):
        super().setUp()
        self.record = make_install("hello", runtime=AppInstall.CONTAINER, version="1.0.0", approved_network="none",
                                   manifest=manifest(id="hello", version="1.0.0"))
        self.sup.seed("hello", version="1.0.0", slot=self.record.slot)
        self.sup.apps["hello"]["token"] = tokens.token_for(self.record)

    def test_the_container_gets_the_new_token(self):
        old = tokens.token_for(self.record)
        out = io.StringIO()
        call_command("broker_app", "hello", "--rotate", stdout=out)
        row = AppInstall.objects.get(pk=self.record.pk)
        self.assertNotEqual(tokens.token_for(row), old)
        self.assertEqual(self.sup.apps["hello"]["token"], tokens.token_for(row))
        self.assertIn(f"BDH_APP_TOKEN={tokens.token_for(row)}", out.getvalue())
        self.assertTrue(row.settings_pending)  # until the app is seen using it; the old one still works
        self.assertEqual(row.previous_generation, self.record.generation)

    def test_refused_and_unchanged_when_the_supervisor_cant_be_asked(self):
        old = tokens.token_for(self.record)
        self.sup.healthz_down = True
        with self.assertRaises(CommandError) as raised:
            call_command("broker_app", "hello", "--rotate", stdout=io.StringIO())
        self.assertIn("Manage", str(raised.exception))
        row = AppInstall.objects.get(pk=self.record.pk)
        self.assertEqual((row.generation, row.settings_pending), (self.record.generation, False))
        self.assertEqual(self.sup.apps["hello"]["token"], old)

    def test_refused_while_a_change_is_pending(self):
        AppInstall.objects.filter(pk=self.record.pk).update(settings_pending=True)
        token = self.sup.apps["hello"]["token"]
        with self.assertRaises(CommandError):
            call_command("broker_app", "hello", "--rotate", stdout=io.StringIO())
        self.assertEqual(AppInstall.objects.get(pk=self.record.pk).generation, self.record.generation)
        self.assertEqual(self.sup.apps["hello"]["token"], token)

    def test_refused_while_another_operation_holds_the_app(self):
        from broker import leases

        token = self.sup.apps["hello"]["token"]
        lease = leases.acquire("hello", "update")  # another process's operation
        try:
            with self.assertRaises(CommandError):
                call_command("broker_app", "hello", "--rotate", stdout=io.StringIO())
        finally:
            lease.release()
        self.assertEqual(AppInstall.objects.get(pk=self.record.pk).generation, self.record.generation)
        self.assertEqual(self.sup.apps["hello"]["token"], token)
