"""M3 PR2 end to end against the fake board (r1 M10): a consumer app's broker ``appliances.command`` with a
page ticket → the pipeline's final check → the in-hub transport → ``bdh_fake_esphome``'s ``econet_hpwh`` on
127.0.0.1 → the readback → ``observed``, the result push to the submitting install and ``command_status``.
A grant revoked after accept writes nothing to the board. Loopback only, as ``test_control_fake``."""
import json
import uuid
from unittest import mock

from django.test import Client, tag

from appliances.control import pipeline
from appliances.control.common import ACCEPTED, DISPATCHED, OBSERVED, REFUSED, SENT
from appliances.models import Command
from broker import events_bridge, services, tickets
from broker.tests.base import auth, reset_broker

from .base import mint_page, with_vid
from .test_consumer import CONTROL, consumer_install
from .test_control_fake import FakeBoardRig, until


@tag("fake_device")
class ConsumerFakeBoardTests(FakeBoardRig):
    def setUp(self):
        super().setUp()
        reset_broker()
        self.addCleanup(reset_broker)
        self.app = consumer_install(perms=(CONTROL,))
        c = Client()
        c.force_login(self.admin)
        self.sk = c.session.session_key
        self.pushed = []
        self.enterContext(mock.patch.object(events_bridge, "send_to_install",
                                            side_effect=lambda *a: self.pushed.append(a) or True))

    def op(self, name, payload):
        self.app.refresh_from_db()
        payload = with_vid(payload) if name == "command" else payload
        resp = Client().post(f"/_broker/rpc/appliances.{name}", json.dumps(payload),
                             content_type="application/json", SERVER_PORT="8099", HTTP_AUTHORIZATION=auth(self.app))
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["result"]

    def command(self, value="eco", request_id="r1"):
        self.app.refresh_from_db()
        ticket = mint_page(app_id="dash", install_pk=self.app.pk, generation=self.app.generation,
                                   session_key=self.sk, user_id=self.admin.pk, principal_class="admin",
                                   key=self.heater.key, control="mode", value=value, request_id=request_id)
        return self.op("command", {"key": self.heater.key, "control": "mode", "value": value,
                                   "request_id": request_id, "ticket": ticket})

    def test_an_apps_command_reaches_the_board_is_read_back_and_pushed(self):
        res = self.command()
        self.assertEqual(res["state"], ACCEPTED, res)
        attempt = pipeline.dispatch(uuid.UUID(res["command_id"]), self.transport)
        self.assertEqual(attempt.outcome, SENT)
        self.assertEqual(self.op("command_status", {"id": res["command_id"]})["state"], DISPATCHED)
        log = until("the board to log it", self.writes)
        self.assertEqual((len(log), log[0]["fields"].get("custom_preset")), (1, "Eco Mode"))
        self.release()
        cmd = until("observed", lambda: (c := Command.objects.get(pk=res["command_id"])).state == OBSERVED and c)
        self.assertEqual(cmd.value_observed, "eco")
        status = self.op("command_status", {"id": res["command_id"]})
        self.assertEqual((status["state"], status["value_observed"]), (OBSERVED, "eco"))
        states = [p[3]["state"] for p in self.pushed if p[:2] == (self.app.pk, self.app.generation)
                  and p[2].endswith(res["command_id"])]
        self.assertEqual(states[-1], OBSERVED)
        self.assertIn(DISPATCHED, states)
        self.assertEqual([c["outcome"] for c in self.writes()], ["applied"])

    def test_a_grant_revoked_after_accept_writes_nothing_to_the_board(self):
        res = self.command()
        self.assertEqual(res["state"], ACCEPTED, res)
        real = pipeline.final_check

        def revoke_then_check(*a, **kw):  # after the claim, before txn B: the final check must catch it
            services.set_permissions("dash", [])
            return real(*a, **kw)

        with mock.patch.object(pipeline, "final_check", side_effect=revoke_then_check):
            attempt = pipeline.dispatch(uuid.UUID(res["command_id"]), self.transport)
        self.assertEqual(attempt.outcome, "not_sent")
        cmd = Command.objects.get(pk=res["command_id"])
        self.assertEqual((cmd.state, cmd.reason), (REFUSED, "authority_changed"))
        self.assertEqual(self.writes(), [])
