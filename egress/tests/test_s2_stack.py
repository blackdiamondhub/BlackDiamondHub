"""Every report a real gateway sent, replayed through the hub's broker op.

``data/s2_posts.json`` is the exact list of bodies bdh-supervisor's
integration run posted (its ``BDH_TEST_POSTS_DUMP``; the supervisor commit is
in ``data/s2_posts.source``). The bodies are only shifted in time, so the
hub's validation sees the shapes, field types, sentinels and spill/lost
forms the gateway really produces. A hub change that rejects or drops any
of them fails here, not on a hub.
"""
import json
from pathlib import Path

from django.test import TestCase

from broker import gateway_ops
from broker.models import AuditEntry
from broker.tests.base import reset_broker
from egress import schema
from egress.models import EgressHost, GatewayReport

from .base import GW_ADDR, GW_TOKEN, gateway

DATA = Path(__file__).resolve().parent / "data"
OP = "gateway.egress_report"


def shifted(bodies, now):
    """The bodies moved so the newest was sealed ``now``."""
    # Whole hours, so each row keeps its place in its hour bucket.
    delta = (now - max(b["sealed_at"] for b in bodies)) // 3600 * 3600
    out = []
    for b in bodies:
        b = json.loads(json.dumps(b))
        b["sealed_at"] += delta
        for r in b["rows"]:
            r["hour"] += delta // 3600
            r["first"] += delta
            r["last"] += delta
        for entry in b["lost"]:
            entry["from"] += delta
            entry["to"] += delta
        out.append(b)
    return out


class RealGatewayTests(TestCase):
    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        gateway_ops.bucket.tokens, gateway_ops.bucket.last = 10 ** 6, None
        gateway_ops.bucket.burst = 10 ** 6
        self.addCleanup(setattr, gateway_ops.bucket, "burst", gateway_ops.RATE[1])
        # The recorder also kept the app's own broker calls: only the gateway's reports here.
        self.bodies = [b for b in json.loads((DATA / "s2_posts.json").read_text()) if "rows" in b]

    def test_the_dump_is_there_and_covers_the_shapes(self):
        rows = [r for b in self.bodies for r in b["rows"]]
        self.assertGreaterEqual(len(self.bodies), 5)
        self.assertTrue(rows)
        outcomes = {r["outcome"] for r in rows}
        self.assertIn("ok", outcomes)
        self.assertTrue(outcomes - {"ok"}, "the dump should hold refusals too")
        self.assertTrue((DATA / "s2_posts.source").read_text().strip())

    def test_every_real_report_is_accepted_and_stored(self):
        import time

        now = int(time.time())
        bodies = shifted(self.bodies, now)
        rows = 0
        with gateway():
            for b in bodies:
                schema.envelope(b, now)  # every one valid as sent
                resp = self.client.post(f"/_broker/rpc/{OP}", json.dumps(b), content_type="application/json",
                                        SERVER_PORT="8099", REMOTE_ADDR=GW_ADDR,
                                        HTTP_AUTHORIZATION=f"Bearer {GW_TOKEN}")
                if resp.status_code == 409:  # the gateway resent a chunk: a no-op
                    continue
                self.assertEqual(resp.status_code, 200, (resp.content, b["seq"]))
                self.assertEqual(resp.json()["result"]["ack"], b["seq"])
                rows += len(b["rows"])
        self.assertEqual(GatewayReport.objects.count(), len({(b["boot"], b["seq"]) for b in bodies}))
        self.assertFalse(AuditEntry.objects.filter(allowed=False).exists())
        stored = sum(EgressHost.objects.values_list("conns", flat=True))
        sent = sum(r["conns"] for b in {(b["boot"], b["seq"]): b for b in bodies}.values() for r in b["rows"])
        self.assertEqual(stored, sent)  # nothing dropped, folded or counted as lost
        self.assertGreater(rows, 0)

MAX_ANSWER = 4096  # bdh-supervisor egress.MAX_ANSWER


def gateway_reads(resp):
    """What bdh-supervisor's ``egress.http_post`` takes from an answer: the
    ``result`` of a 200, read as exactly Content-Length bytes (no length, no
    result: the report is not acknowledged and gets resent)."""
    length = resp.get("Content-Length") or ""
    if resp.status_code != 200 or not (length.isascii() and length.isdigit()) or int(length) > MAX_ANSWER:
        return None
    answer = json.loads(resp.content[:int(length)])
    return answer.get("result") if isinstance(answer, dict) else None


class AnswerFramingTests(TestCase):
    """The broker port is served by Daphne, which sends a chunked body unless
    the response carries Content-Length. The builder rehearsal with the real
    S2 gateway caught every 200 going unacknowledged (accepted, resent, 409).
    Every answer of the gateway op must be sized, on every path."""

    def setUp(self):
        import time

        reset_broker()
        self.addCleanup(reset_broker)
        gateway_ops.bucket.tokens, gateway_ops.bucket.last = 10 ** 6, None
        gateway_ops.bucket.burst = 10 ** 6
        self.addCleanup(setattr, gateway_ops.bucket, "burst", gateway_ops.RATE[1])
        bodies = [b for b in json.loads((DATA / "s2_posts.json").read_text()) if "rows" in b]
        self.body = next(b for b in shifted(bodies, int(time.time())) if b["rows"])

    def post(self, body, op=OP, addr=GW_ADDR, token=GW_TOKEN, method="post"):
        raw = body if isinstance(body, (bytes, str)) else json.dumps(body)
        auth = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
        if method == "get":
            return self.client.get(f"/_broker/rpc/{op}", SERVER_PORT="8099", REMOTE_ADDR=addr, **auth)
        return self.client.post(f"/_broker/rpc/{op}", raw, content_type="application/json",
                                SERVER_PORT="8099", REMOTE_ADDR=addr, **auth)

    def assert_sized(self, resp):
        self.assertEqual(resp.get("Content-Length"), str(len(resp.content)), resp.status_code)

    def test_every_answer_carries_content_length(self):
        statuses = {}
        with gateway():
            first = self.post(self.body)
            statuses[first.status_code] = first
            self.assertEqual(gateway_reads(first), {"ack": self.body["seq"]})
            statuses[409] = self.post(self.body)  # the same chunk again
            statuses[401] = self.post(self.body, token="")
            statuses[403] = self.post(self.body, addr="10.213.0.9")
            statuses[404] = self.post(self.body, op="gateway.other_op")
            statuses[405] = self.post(self.body, method="get")
            statuses[413] = self.post(b"x" * (gateway_ops.MAX_BODY + 1))
            statuses[400] = self.post(b"not json")
            statuses[422] = self.post(dict(self.body, seq=-1))
            gateway_ops.bucket.tokens, gateway_ops.bucket.burst = 0, 0
            statuses[429] = self.post(dict(self.body, seq=self.body["seq"] + 1))
        for code, resp in statuses.items():
            self.assertEqual(resp.status_code, code, resp.content)
            self.assert_sized(resp)
        self.assertEqual(gateway_reads(statuses[409]), None)  # 409 is "delivered" by its status alone

    def test_negative_control_an_unsized_200_is_no_ack(self):
        from unittest import mock

        with gateway(), mock.patch.object(gateway_ops, "_sized", lambda resp: resp):
            resp = self.post(self.body)
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.get("Content-Length"))
        self.assertIsNone(gateway_reads(resp))  # what the rehearsal saw: stored, but never acknowledged
