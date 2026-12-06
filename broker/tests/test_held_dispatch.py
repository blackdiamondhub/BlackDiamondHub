"""An image the hub hasn't admitted is never dispatched to, and its answers are never accepted, even when
the hub's cached view of the supervisor still shows the old one (review finding 1); and a CLI token
rotation goes through the managed lifecycle (finding 4).

Class tests: the supervisor swaps the connector's image on its own, and the hub's cached view hasn't
seen it. Every way a call reaches the connector (the first send, the send after a wake, the token
retry, the answer coming back) and every way a report reaches the hub is checked against the image
the supervisor runs now."""
import io
import json
from unittest.mock import patch

import requests
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from appliances import bindings, connector
from appliances.models import CurrentValue
from broker import remote, services, supervisor, tokens
from broker.models import AppInstall

from .base import auth, make_install, manifest
from .test_rebuilds import IMG_A, IMG_B, RebuildTestCase
from .test_supervisor import SUPERVISOR

TYPE = "water_heater/1"
SPEC = {"integration": "econet", "device_model": "x",
        "roles": {"t": {"domain": "sensor", "match": "t", "required": True, "help": ""}},
        "freshness": {}, "default_freshness": 900}


@override_settings(**SUPERVISOR)
class HeldImageTests(RebuildTestCase):
    databases = {"default", "history"}  # a connect takes the history fence strictly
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
    #
    # A call pinned to a build goes through the supervisor (``remote.signed_request``'s ``image``), which
    # forwards it only while that build runs, check and answer under the lock every swap takes (proved in
    # bdh-supervisor tests/test_dispatch.py). Here: the hub pins every send, at every boundary, and never
    # calls the app's address itself.

    def answer(self, spec=SPEC, status=200):
        self.sup.app = lambda app_id, body: (status, spec)

    def no_direct_calls(self):
        patcher = patch.object(requests, "request", side_effect=AssertionError("called the app directly"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_admitted_image_is_called_through_the_supervisor_pinned_to_it(self):
        self.no_direct_calls()
        self.answer()
        spec = connector.mapping(self.record, image=IMG_A)
        self.assertEqual(list(spec.roles), ["t"])
        (sent,) = self.sup.dispatched
        self.assertEqual((sent["image"], sent["method"], sent["path"]), (IMG_A, "GET", connector.MAPPING_PATH))
        self.assertIn("X-Bdh-Signature-V2".lower(), {k.lower() for k in sent["headers"]})

    def test_nothing_is_sent_to_a_swapped_image(self):
        self.no_direct_calls()
        self.answer()
        self.swap()
        with self.assertRaises(connector.ConnectorError):
            connector.mapping(self.record, image=IMG_A)
        with self.assertRaises(connector.ConnectorError):
            connector.mapping(self.record)  # unpinned: still only an admitted image
        self.assertEqual(self.sup.dispatched, [])

    def test_a_swap_between_the_hubs_check_and_the_send_reaches_nothing(self):
        """The boundary the hub can't close by itself: its own check has passed, then the build is
        swapped before the request leaves. The send still names IMG_A, so the supervisor refuses it."""
        self.no_direct_calls()
        self.answer()
        real = remote.signed_headers

        def swap_then_sign(*a, **k):
            self.swap()  # after check(), before the send
            return real(*a, **k)

        with patch.object(remote, "signed_headers", side_effect=swap_then_sign):
            with self.assertRaises(connector.ConnectorError):
                connector.mapping(self.record, image=IMG_A)
        self.assertEqual(self.sup.dispatched, [])
        self.assertTrue(any(r.url.path.endswith("/dispatch") for r in self.sup.requests), "it was refused, not skipped")

    def test_a_supervisor_that_cant_pin_gets_nothing_and_the_app_isnt_called_directly(self):
        self.no_direct_calls()
        self.answer()
        self.sup.dispatch_flag = 0
        supervisor.forget_capabilities()
        with self.assertRaises(connector.ConnectorError):
            connector.mapping(self.record, image=IMG_A)
        self.assertEqual(self.sup.dispatched, [])

    def test_a_swap_during_the_wake_stops_the_send_after_it(self):
        self.no_direct_calls()
        self.answer()
        self.sup.stopped.add("hello")
        woke = []

        def wake(install):
            woke.append(install.app_id)
            self.sup.stopped.discard("hello")
            self.swap()  # it came up on another build
            return True

        with patch.object(remote, "_wake", side_effect=wake):
            with self.assertRaises(connector.ConnectorError):
                connector.mapping(self.record, image=IMG_A)
        self.assertEqual(woke, ["hello"])
        self.assertEqual(self.sup.dispatched, [], "nothing sent after the wake")

    def test_after_a_wake_the_retry_is_pinned_again(self):
        self.no_direct_calls()
        self.answer()
        self.sup.stopped.add("hello")

        def wake(install):
            self.sup.stopped.discard("hello")
            return True

        with patch.object(remote, "_wake", side_effect=wake):
            connector.mapping(self.record, image=IMG_A)
        self.assertEqual([d["image"] for d in self.sup.dispatched], [IMG_A])

    def test_a_swap_before_the_token_retry_stops_the_retry(self):
        self.no_direct_calls()

        def app(app_id, body):
            self.swap()
            return 403, {"detail": "bad signature"}

        self.sup.app = app

        def send_signed(install, send):
            first = send("old")
            return send("new") if first.status_code == 403 else first

        with patch.object(remote, "send_signed", side_effect=send_signed):
            with self.assertRaises(connector.ConnectorError):
                connector.mapping(self.record, image=IMG_A)
        self.assertEqual(len(self.sup.dispatched), 1, "the retry was not sent")

    def test_an_answer_from_an_image_swapped_meanwhile_is_dropped(self):
        """The swap right after the answer, before the hub takes it: dropped."""
        self.no_direct_calls()
        self.answer()
        self.sup.after_answer = self.swap
        with self.assertRaises(connector.ConnectorError):
            connector.mapping(self.record, image=IMG_A)
        self.assertEqual(len(self.sup.dispatched), 1)

    def test_a_reading_decoded_before_a_swap_is_not_committed_after_it(self):
        """The response → commit boundary: the decode came back from IMG_A, then the build was swapped
        before the reading was stored. The rows still match (the hub's cached view too), so only the
        supervisor, asked at commit under the appliance lock, can tell; nothing is written."""
        from appliances import apply

        self.no_direct_calls()
        self.sup.app = lambda app_id, body: (200, {"values": {"hot_water_pct": 70}})
        held = bindings.ticket(self.heater)
        decoded = self.decode(held)
        self.swap()
        before = CurrentValue.objects.count()
        with self.assertRaises(apply.Stale):
            apply.apply(self.heater, decoded, "esphome", ticket=held)
        self.assertEqual(CurrentValue.objects.count(), before)
        # And with no swap the same reading is stored.
        self.sup.state["hello"]["image"] = IMG_A
        apply.apply(self.heater, self.decode(held), "esphome", ticket=held)
        self.assertEqual(CurrentValue.objects.get(appliance=self.heater, sensor="hot_water_pct").value, 70)

    def decode(self, held):
        body = connector._call(self.record, "POST", connector.DECODE_PATH, {"x": 1}, image=held.image)
        return connector.ap.Decoded.from_dict(body, type_id=TYPE)

    def test_a_status_write_after_a_swap_is_not_committed(self):
        from appliances import apply
        from appliances.models import Mapping

        held = bindings.ticket(self.heater)
        Mapping.objects.update_or_create(appliance=self.heater, defaults={"version": held.version})
        self.swap()
        with self.assertRaises(apply.Stale):
            apply.write_status(held, {"last_error": "x"}, False)
        self.assertFalse(Mapping.objects.filter(appliance=self.heater, last_error="x").exists())

    def test_a_connect_is_refused_when_the_build_was_swapped_after_its_spec_was_asked(self):
        from django.contrib.auth import get_user_model

        from appliances.models import Binding

        admin = get_user_model().objects.create_superuser("adm", "a@x", "pw")
        bindings.end(self.heater, Binding.UNINSTALL)
        token = bindings.preview_token(self.heater, self.record, SPEC)

        real_fence = bindings.history_fence

        def swap_then_fence(keys, **k):
            self.swap()  # after the spec came back and was rechecked, before the connection is stored
            return real_fence(keys, **k)

        with patch.object(bindings, "history_fence", side_effect=swap_then_fence), \
                self.assertRaises(bindings.BindError) as caught:
            bindings.bind("heater", "hello", by=admin, token=token, spec=SPEC)
        self.assertIn(str(caught.exception), {"stale", "not_a_connector"})  # whichever check sees it first
        self.assertIsNone(bindings.active(self.heater))
        # The same connect with no swap goes through.
        self.sup.state["hello"]["image"] = IMG_A
        bindings.bind("heater", "hello", by=admin, token=token, spec=SPEC)
        self.assertEqual(bindings.active(self.heater).image, IMG_A)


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
