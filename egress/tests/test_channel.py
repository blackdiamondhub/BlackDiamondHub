"""The gateway's own channel: who may send a report, and what the hub does with each kind of request."""
import json
from unittest import mock

from django.test import TestCase

from broker import contracts, gateway_ops, supervisor
from broker.models import AuditEntry
from broker.tests.base import auth as app_auth, make_install, reset_broker
from egress import auth
from egress.models import EgressHost, EgressState, GatewayReport

from .base import GW_ADDR, GW_TOKEN, envelope, gateway, info, row

OP = "gateway.egress_report"


class ChannelTestCase(TestCase):
    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        gateway_ops.bucket.tokens, gateway_ops.bucket.last = gateway_ops.bucket.burst, None

    def post(self, body, token=GW_TOKEN, addr=GW_ADDR, port="8099", op=OP, raw=None):
        data = raw if raw is not None else json.dumps(body)
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
        return self.client.post(f"/_broker/rpc/{op}", data, content_type="application/json", SERVER_PORT=port,
                                REMOTE_ADDR=addr, **headers)


class NotAppActivityTests(ChannelTestCase):
    """A gateway report, accepted or refused, is never an app's activity: it can't
    refresh any app's trust window (the hub's "it's running" belief) or its idle clock,
    even when the report names the app. Only the app's own broker calls do."""

    def setUp(self):
        super().setUp()
        from broker import lifecycle

        self.lifecycle = lifecycle
        lifecycle.reset()
        self.addCleanup(lifecycle.reset)
        self.app = make_install()
        p = mock.patch.object(lifecycle, "managed", return_value=True)
        p.start()
        self.addCleanup(p.stop)

    def marks(self):
        return (dict(self.lifecycle._running_until), dict(self.lifecycle._last_activity))

    def test_gateway_reports_never_refresh_an_app(self):
        rows = [row(app=self.app.app_id)]
        with gateway():
            self.assertEqual(self.post(envelope(rows)).status_code, 200)  # accepted
            self.assertEqual(self.post(envelope(rows), token="bdhgw1_" + "b" * 43).status_code, 403)
            self.assertEqual(self.post(envelope(rows), addr="10.213.0.2").status_code, 403)
            self.assertEqual(self.post(envelope(rows), token="").status_code, 401)
            self.assertEqual(self.post({}, op="gateway.nope").status_code, 404)
        self.assertEqual(self.marks(), ({}, {}))

    def test_negative_control_an_app_call_does(self):
        resp = self.client.post("/_broker/rpc/state.keys", json.dumps({"app": self.app.app_id}), SERVER_PORT="8099",
                                content_type="application/json",
                                HTTP_AUTHORIZATION=app_auth(self.app))
        self.assertNotEqual(resp.status_code, 403, resp.content)  # authenticated as the app
        self.assertIn(self.app.app_id, self.marks()[0])


class AuthTests(ChannelTestCase):
    def test_the_gateway_is_accepted(self):
        with gateway():
            resp = self.post(envelope([row()]))
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertTrue(body["ok"])
        self.assertEqual(set(body["result"]), {"ack"})  # the S2 contract: {"result": {"ack": seq, "pause"?}}
        self.assertEqual(EgressHost.objects.count(), 1)

    def test_no_token(self):
        with gateway():
            resp = self.post(envelope(), token="")
        self.assertEqual(resp.status_code, 401)
        self.assertTrue(AuditEntry.objects.filter(app_id="(gateway)", allowed=False).exists())

    def test_an_app_token_is_refused(self):
        app = make_install()
        with gateway():
            resp = self.client.post(f"/_broker/rpc/{OP}", json.dumps(envelope()), content_type="application/json",
                                    SERVER_PORT="8099", REMOTE_ADDR=GW_ADDR, HTTP_AUTHORIZATION=app_auth(app))
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(GatewayReport.objects.exists())

    def test_wrong_address(self):
        # The right token from anywhere but the gateway's own address (an app that stole it).
        with gateway():
            resp = self.post(envelope(), addr="10.213.0.2")
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(GatewayReport.objects.exists())

    def test_wrong_token(self):
        with gateway():
            resp = self.post(envelope(), token="bdhgw1_" + "b" * 43)
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(AuditEntry.objects.filter(app_id="(gateway)", detail="refused").exists())

    def test_supervisor_unreachable_is_retry_later(self):
        with gateway(error=supervisor.SupervisorUnavailable("down")):
            resp = self.post(envelope())
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp["Retry-After"], str(auth.RETRY_AFTER))

    def test_no_verifier_or_address(self):
        with gateway(answer=info(verifier="")):
            self.assertEqual(self.post(envelope()).status_code, 503)
        with gateway(answer=info(address="")):
            self.assertEqual(self.post(envelope()).status_code, 403)

    def test_only_on_the_broker_port(self):
        with gateway():
            self.assertEqual(self.post(envelope(), port="8000").status_code, 404)

    def test_the_gateway_token_reaches_no_app_op(self):
        make_install()
        with gateway():
            resp = self.client.post("/_broker/rpc/state.keys", json.dumps({"app": "cams"}),
                                    content_type="application/json", SERVER_PORT="8099", REMOTE_ADDR=GW_ADDR,
                                    HTTP_AUTHORIZATION=f"Bearer {GW_TOKEN}")
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(AuditEntry.objects.filter(app_id="(gateway)", op="state.keys").exists())

    def test_no_grant_can_name_a_gateway_op(self):
        self.assertFalse(contracts.grantable(OP))
        self.assertFalse(contracts.grantable("gateway.anything"))

    def test_unknown_gateway_op(self):
        with gateway():
            self.assertEqual(self.post(envelope(), op="gateway.other").status_code, 404)


class VerifierAgeTests(TestCase):
    """A rotated token stops working within MAX_AGE even when the supervisor can't be asked."""

    def test_cached_for_refresh_then_trusted_until_max_age(self):
        calls = []

        def fetch():
            calls.append(1)
            if len(calls) > 1:
                raise supervisor.SupervisorUnavailable("down")
            return info()

        auth.forget()
        self.addCleanup(auth.forget)
        with mock.patch.object(auth, "_fetch", side_effect=fetch):
            self.assertEqual(auth.check(GW_ADDR, GW_TOKEN, now=1000.0), auth.OK)
            self.assertEqual(auth.check(GW_ADDR, GW_TOKEN, now=1020.0), auth.OK)
            self.assertEqual(len(calls), 1)  # within REFRESH: no new fetch
            self.assertEqual(auth.check(GW_ADDR, GW_TOKEN, now=1059.0), auth.OK)  # fetch failed, still trusted
            self.assertEqual(auth.check(GW_ADDR, GW_TOKEN, now=1061.0), auth.UNAVAILABLE)

    def test_a_new_verifier_takes_over(self):
        auth.forget()
        self.addCleanup(auth.forget)
        answers = [info(), info(verifier="0" * 64)]
        with mock.patch.object(auth, "_fetch", side_effect=lambda: answers.pop(0)):
            self.assertEqual(auth.check(GW_ADDR, GW_TOKEN, now=0.0), auth.OK)
            self.assertEqual(auth.check(GW_ADDR, GW_TOKEN, now=31.0), auth.FORBIDDEN)


class RequestTests(ChannelTestCase):
    def test_get_is_refused(self):
        with gateway():
            resp = self.client.get(f"/_broker/rpc/{OP}", SERVER_PORT="8099", REMOTE_ADDR=GW_ADDR,
                                   HTTP_AUTHORIZATION=f"Bearer {GW_TOKEN}")
        self.assertEqual(resp.status_code, 405)

    def test_too_large(self):
        with gateway():
            resp = self.post(None, raw="x" * (gateway_ops.MAX_BODY + 1))
        self.assertEqual(resp.status_code, 413)

    def test_not_json(self):
        with gateway():
            self.assertEqual(self.post(None, raw="{nope").status_code, 400)

    def test_schema_error_names_the_field_never_the_value(self):
        bad = envelope([row(host="Bad Host.example")])
        with gateway():
            resp = self.post(bad)
        self.assertEqual(resp.status_code, 422)
        self.assertNotIn("Bad Host", resp.content.decode())
        entry = AuditEntry.objects.get(app_id="(gateway)")
        self.assertNotIn("Bad Host", entry.detail)
        self.assertFalse(GatewayReport.objects.exists())

    def test_duplicate_is_409_and_stores_nothing_twice(self):
        env = envelope([row()])
        with gateway():
            self.assertEqual(self.post(env).status_code, 200)
            resp = self.post(env)
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(EgressHost.objects.get().conns, 3)

    def test_rate_limited_with_retry_after(self):
        with gateway(), mock.patch.object(gateway_ops.bucket, "take", return_value=False):
            resp = self.post(envelope())
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(resp["Retry-After"], "2")

    def test_reports_off_pauses_the_gateway(self):
        EgressState.objects.update_or_create(pk=1, defaults={"reporting": False})
        env = envelope([row()])
        with gateway():
            resp = self.post(env)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["result"], {"ack": env["seq"], "pause": 3600})
        self.assertFalse(EgressHost.objects.exists())

    def test_ingest_failure_is_500_without_detail(self):
        with gateway(), mock.patch("broker.gateway_ops.ingest", side_effect=RuntimeError("api.example.net")):
            resp = self.post(envelope([row()]))
        self.assertEqual(resp.status_code, 500)
        self.assertNotIn("example", resp.content.decode())
