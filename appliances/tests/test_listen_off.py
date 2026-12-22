"""Listen Off (#592, plan §0.5.10 item 1): one step at the binding/connector boundary. It ends the
binding and proposes the machine again under the same locks as ``bind()``, only while the binding is
still the one the page showed. A ``register()`` racing it waits on the install row and then sees the
proposal, never a binding."""
import threading
from unittest import mock

from django.db import connection
from django.test import Client, TransactionTestCase

from appliances import bindings, connector_ops
from appliances.connector_ops import ConnectError
from appliances.models import Appliance, ApplianceProposal, Binding
from broker.tests.base import auth

from .test_m5_registry import FEEDER, OpsBase, OpsMixin


class ListenOffTests(OpsBase):
    databases = {"default", "history"}

    def setUp(self):
        super().setUp()
        self.register()
        self.a = self.connect()

    def gen(self):
        return bindings.active(Appliance.objects.get(pk=self.a.pk)).pk

    def test_off_ends_the_binding_and_proposes_the_same_appliance(self):
        p = connector_ops.listen_off(self.install.pk, self.a.pk, self.gen(), self.admin)
        self.assertIsNone(bindings.active(Appliance.objects.get(pk=self.a.pk)))
        self.assertEqual((p.appliance_id, p.install_id, p.local_id), (self.a.pk, self.install.pk, "d1"))
        self.assertEqual(Binding.objects.get(appliance_id=self.a.pk).ended, "listen_off")
        self.assertEqual(self.register(), {"status": "proposed"})  # the connector reports it again: still off

    def test_off_then_on_at_once_keeps_the_key_and_makes_a_new_generation(self):
        old = self.gen()
        p = connector_ops.listen_off(self.install.pk, self.a.pk, old, self.admin)
        again = connector_ops.connect(p.pk, self.admin, stamp=connector_ops.connect_stamp(p, self.install))
        self.assertEqual((again.pk, again.key), (self.a.pk, self.a.key))
        self.assertNotEqual(self.gen(), old)
        self.assertEqual([r["binding_gen"] for r in self.ok("appliances.mine", {})["appliances"]], [self.gen()])

    def test_an_old_generation_changes_nothing(self):
        gen = self.gen()
        with self.assertRaises(ConnectError) as err:
            connector_ops.listen_off(self.install.pk, self.a.pk, gen + 1, self.admin)
        self.assertEqual(err.exception.code, "stale")
        self.assertEqual(self.gen(), gen)
        self.assertFalse(ApplianceProposal.objects.exists())

    def test_twice_is_stale_the_second_time(self):
        gen = self.gen()
        connector_ops.listen_off(self.install.pk, self.a.pk, gen, self.admin)
        with self.assertRaises(ConnectError):
            connector_ops.listen_off(self.install.pk, self.a.pk, gen, self.admin)
        self.assertEqual(ApplianceProposal.objects.count(), 1)

    def test_a_fence_that_cant_be_taken_changes_nothing(self):
        from appliance_history.store import FenceUnavailable

        gen = self.gen()
        with mock.patch.object(bindings, "history_fence", side_effect=FenceUnavailable("busy")), \
                self.assertRaises(ConnectError) as err:
            connector_ops.listen_off(self.install.pk, self.a.pk, gen, self.admin)
        self.assertEqual(err.exception.code, "busy")
        self.assertEqual(self.gen(), gen)


class ListenOffRaceTests(OpsMixin, TransactionTestCase):
    """PostgreSQL, real threads: the connector registers the machine while Off is inside its transaction."""

    databases = {"default", "history"}

    def setUp(self):
        super().setUp()
        self.register()
        self.a = self.connect()

    def test_a_register_racing_off_waits_and_then_sees_the_proposal(self):
        token, out = auth(self.install), {}
        real_end = bindings._end_locked

        def racer():
            try:
                resp = Client().post("/_broker/rpc/appliances.register",
                                     f'{{"local_id": "d1", "type": "{FEEDER}", "name": "Kitchen feeder"}}',
                                     content_type="application/json", SERVER_PORT="8099", HTTP_AUTHORIZATION=token)
                out["result"] = resp.json()["result"]
            except Exception as exc:  # noqa: BLE001 - asserted below
                out["result"] = exc
            finally:
                connection.close()

        t = threading.Thread(target=racer)

        def end_then_race(*args, **kwargs):
            real_end(*args, **kwargs)
            t.start()  # register now blocks on the install row this transaction holds
            t.join(timeout=1)
            out["blocked"] = t.is_alive()

        gen = bindings.active(self.a).pk
        with mock.patch.object(bindings, "_end_locked", end_then_race):
            connector_ops.listen_off(self.install.pk, self.a.pk, gen, self.admin)
        t.join(timeout=30)
        self.assertTrue(out["blocked"], "register didn't wait for Off's transaction")
        self.assertEqual(out["result"], {"status": "proposed"})
        self.assertIsNone(bindings.active(Appliance.objects.get(pk=self.a.pk)))
        p = ApplianceProposal.objects.get(local_id="d1")
        self.assertEqual((p.appliance_id, p.install_id), (self.a.pk, self.install.pk))
        self.assertEqual(Appliance.objects.count(), 1)

    def test_negative_control_a_register_before_off_still_says_connected(self):
        self.assertEqual(self.register(), {"status": "connected", "key": self.a.key})