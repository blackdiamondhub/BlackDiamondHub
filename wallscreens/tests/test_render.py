"""Signed render telemetry (wallscreens.render): the key, signatures, schema v1,
replay and freshness. Plan: C:\\Users\\stesli\\code\\_mi_display_gpu\\plan.md section 1."""
import base64
import json
import threading
from datetime import timedelta

from django.db import connection
from django.test import Client, TestCase, TransactionTestCase
from django.utils import timezone

from display.models import Heartbeat
from hub_settings import vault
from wallscreens import render
from wallscreens.models import RenderKey, RenderSample, RenderState

from .rig import Wall

BOOT = "00000000-0000-4000-8000-000000000001"
BOOT2 = "00000000-0000-4000-8000-000000000002"
PATH = "/wall-screens/device/render/"
KEY_PATH = "/wall-screens/device/render-key/"
KEY = bytes(range(32))


def sample(**over):
    data = {"v": 1, "boot_id": BOOT, "seq": 1, "ts": int(timezone.now().timestamp()), "age_ms": 0,
            "uptime_s": 100, "screen_on": True, "visible": True, "frame_age_s": 3, "main_stall_s": 0,
            "fault_lines": 0, "fault_kinds": [], "fault_inherited": False, "log_ok": True, "log_lines": 12,
            "stall_kills": 0}
    data.update(over)
    return data


def b64(key):
    return base64.urlsafe_b64encode(key).rstrip(b"=").decode()


def vault_on(test):
    vault.set_provider(vault.StaticKeyProvider(("k1", b"\x07" * 32)))
    test.addCleanup(vault.set_provider, None)


class Kiosk:
    """A screen's kiosk app: provisions its key and posts signed samples."""

    def __init__(self, wall, key=KEY):
        self.wall, self.key = wall, key
        self.client = Client(REMOTE_ADDR=wall.ip)

    def provision(self, key=None):
        return self.wall.webview().post(KEY_PATH, data=json.dumps({"key": b64(key or self.key)}),
                                        content_type="application/json")

    def post(self, data, *, key=None, body=None, path=PATH, sig=None, public_id=None, auth=None, **extra):
        body = body if body is not None else json.dumps(data, separators=(",", ":")).encode()
        if sig is None:
            sig = render.request_mac(key or self.key, "POST", path, body, data.get("boot_id"),
                                     data.get("seq"), data.get("ts"))
        if auth is None:
            auth = f"BDH-Render {public_id or self.wall.id}:{sig}"
        headers = {"HTTP_AUTHORIZATION": auth} if auth else {}
        return self.client.post(PATH, data=body, content_type="application/json", **headers, **extra)


class SignatureVectorTests(TestCase):
    """The same vectors are in bdh-display's RenderSignerTest: change both together."""

    def test_request_vector(self):
        self.assertEqual(
            render.request_mac(KEY, "POST", PATH, b'{"v":1}', BOOT, 7, 1796600000),
            "846b3f07f965bc31c736128cf97cacf4adebe3e316afd462db6aed078f628102")

    def test_response_vector(self):
        self.assertEqual(
            render.response_mac(KEY, BOOT, 7, b'{"restart_frozen": true}'),
            "c5efa708816ec8b7db30d79628c98069df3204e9f2f7e360b51a22c93b2cc29a")


class RenderKeyTests(TestCase):
    def setUp(self):
        vault_on(self)
        self.wall = Wall()
        self.kiosk = Kiosk(self.wall)

    def test_first_key_only_and_stored_encrypted(self):
        self.assertEqual(self.kiosk.provision().status_code, 200)
        row = RenderKey.objects.get(screen=self.wall.screen)
        self.assertNotIn(KEY.hex().encode(), bytes(row.ciphertext))
        self.assertNotIn(KEY, bytes(row.ciphertext))
        self.assertTrue(RenderState.objects.filter(screen=self.wall.screen).exists())
        again = self.kiosk.provision(key=b"\x01" * 32)
        self.assertEqual((again.status_code, again.json()["error"]), (409, "key_set"))
        self.assertEqual(render._key(self.wall.screen), KEY)

    def test_needs_the_screen_credential(self):
        r = Client().post(KEY_PATH, data=json.dumps({"key": b64(KEY)}), content_type="application/json")
        self.assertEqual(r.status_code, 401)
        r = Client(HTTP_AUTHORIZATION=f"BDH-Screen {self.wall.id}:{'x' * 43}").post(
            KEY_PATH, data=json.dumps({"key": b64(KEY)}), content_type="application/json")
        self.assertEqual(r.status_code, 401)
        self.assertFalse(RenderKey.objects.exists())

    def test_bad_keys(self):
        for bad in ("", "!!!", b64(b"\x01" * 16), b64(b"\x01" * 33), 12345, None):
            r = self.wall.webview().post(KEY_PATH, data=json.dumps({"key": bad}), content_type="application/json")
            self.assertEqual(r.status_code, 400, bad)
        self.assertFalse(RenderKey.objects.exists())

    def test_removing_the_screen_deletes_key_and_samples(self):
        self.kiosk.provision()
        self.assertEqual(self.kiosk.post(sample()).status_code, 200)
        self.wall.screen.delete()
        self.assertFalse(RenderKey.objects.exists())
        self.assertFalse(RenderSample.objects.exists())
        self.assertFalse(RenderState.objects.exists())


class RenderSampleTests(TestCase):
    def setUp(self):
        vault_on(self)
        self.wall = Wall()
        self.kiosk = Kiosk(self.wall)
        self.assertEqual(self.kiosk.provision().status_code, 200)

    def refused(self, resp, status, reason):
        self.assertEqual((resp.status_code, resp.json().get("error")), (status, reason))

    def rejects(self):
        self.wall.screen.refresh_from_db()
        return self.wall.screen.render_rejects, self.wall.screen.render_reject_reason

    def test_signed_sample_is_stored_and_the_reply_is_signed(self):
        data = sample(age_ms=4000, fault_lines=2, fault_kinds=["gsl_proto"])
        resp = self.kiosk.post(data)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"restart_frozen": True})
        self.assertEqual(resp["X-BDH-Sig"], render.response_mac(KEY, BOOT, 1, resp.content))
        self.assertIn("no-store", resp["Cache-Control"])
        row = RenderSample.objects.get()
        self.assertEqual(row.data, data)
        self.assertEqual(row.received_at - row.observed_at, timedelta(milliseconds=4000))
        self.assertEqual(self.rejects(), (0, ""))

    def test_reply_carries_the_setting(self):
        from unittest import mock

        with mock.patch("display.options.value", return_value=False):
            resp = self.kiosk.post(sample())
        self.assertEqual(resp.json(), {"restart_frozen": False})
        self.assertEqual(resp["X-BDH-Sig"], render.response_mac(KEY, BOOT, 1, resp.content))

    def test_missing_or_bad_signature_is_refused_with_no_fallback(self):
        data = sample()
        cases = [
            ({"auth": ""}, "no_auth"),
            ({"auth": f"BDH-Screen {self.wall.id}:{self.wall.secret}"}, "no_auth"),  # the bearer credential
            ({"sig": "0" * 64}, "bad_sig"),
            ({"key": b"\x02" * 32}, "bad_sig"),
            ({"path": "/wall-screens/device/check-in/"}, "bad_sig"),
            ({"public_id": "ffffffffffffffff"}, "no_auth"),
        ]
        for kw, reason in cases:
            with self.subTest(kw=kw):
                self.refused(self.kiosk.post(data, **kw), 401, reason)
        body = json.dumps(data).encode()
        sig = render.request_mac(KEY, "POST", PATH, body, BOOT, 1, data["ts"])
        tampered = json.dumps({**data, "fault_lines": 5}).encode()
        self.refused(self.kiosk.post(data, body=tampered, sig=sig), 401, "bad_sig")
        self.assertFalse(RenderSample.objects.exists())
        self.assertEqual(self.rejects()[1], "bad_sig")

    def test_screen_without_a_key_is_refused(self):
        other = Wall(name="Hall")
        self.refused(Kiosk(other).post(sample()), 401, "no_key")

    def test_schema_is_exact(self):
        bad = [
            {"extra": 1},
            {"v": 2},
            {"v": True},
            {"seq": True},
            {"seq": 0},
            {"seq": 1.0},
            {"screen_on": 1},
            {"visible": "true"},
            {"fault_inherited": None},
            {"log_ok": 0},
            {"frame_age_s": -1},
            {"frame_age_s": False},
            {"fault_lines": 1001},
            {"fault_kinds": ["egl_swap", "egl_swap"]},
            {"fault_kinds": ["chromium"]},
            {"fault_kinds": "egl_swap"},
            {"age_ms": 60001},
            {"boot_id": "not-a-uuid"},
        ]
        for i, over in enumerate(bad):
            with self.subTest(over=over):
                data = sample(seq=1 + i)
                data.update(over)
                self.assertEqual(self.kiosk.post(data).status_code, 400)
        missing = sample(seq=100)
        del missing["log_lines"]
        self.assertEqual(self.kiosk.post(missing).status_code, 400)
        self.assertFalse(RenderSample.objects.exists())

    def test_oversize_body(self):
        data = sample()
        self.refused(self.kiosk.post(data, body=b" " * 1025 + json.dumps(data).encode()), 413, "too_big")

    def test_replay_and_order(self):
        self.assertEqual(self.kiosk.post(sample(seq=5)).status_code, 200)
        self.refused(self.kiosk.post(sample(seq=5)), 409, "replay")
        self.refused(self.kiosk.post(sample(seq=4)), 409, "replay")
        self.assertEqual(self.kiosk.post(sample(seq=6)).status_code, 200)
        self.assertEqual(list(RenderSample.objects.values_list("seq", flat=True).order_by("seq")), [5, 6])

    def test_new_boot_retires_the_old_one(self):
        self.assertEqual(self.kiosk.post(sample(seq=50)).status_code, 200)
        self.assertEqual(self.kiosk.post(sample(boot_id=BOOT2, seq=1)).status_code, 200)  # seq restarts
        self.refused(self.kiosk.post(sample(seq=51)), 409, "retired_boot")  # a late report from the old boot
        self.assertEqual(self.kiosk.post(sample(boot_id=BOOT2, seq=2)).status_code, 200)
        state = RenderState.objects.get(screen=self.wall.screen)
        self.assertEqual((state.boot_id, state.last_seq, state.retired), (BOOT2, 2, [BOOT]))

    def test_clock_skew(self):
        now = int(timezone.now().timestamp())
        self.refused(self.kiosk.post(sample(ts=now - 200)), 409, "clock")
        self.refused(self.kiosk.post(sample(ts=now + 200)), 409, "clock")
        self.assertEqual(self.kiosk.post(sample(ts=now - 60)).status_code, 200)

    def test_keeps_the_newest(self):
        for seq in range(1, render.KEEP + 6):
            self.assertEqual(self.kiosk.post(sample(seq=seq)).status_code, 200)
        seqs = sorted(RenderSample.objects.values_list("seq", flat=True))
        self.assertEqual(len(seqs), render.KEEP)
        self.assertEqual(seqs[-1], render.KEEP + 5)

    def test_get_is_refused(self):
        self.assertEqual(self.kiosk.client.get(PATH).status_code, 405)


class HeartbeatIsolationTests(TestCase):
    """The page heartbeat can neither supply nor erase a signed sample."""

    def setUp(self):
        vault_on(self)
        self.wall = Wall(ip="192.168.1.99")
        self.kiosk = Kiosk(self.wall)
        self.kiosk.provision()
        self.assertEqual(self.kiosk.post(sample()).status_code, 200)

    def test_heartbeat_with_render_data_touches_no_render_rows(self):
        before = list(RenderSample.objects.values_list("pk", "seq"))
        page = Client(REMOTE_ADDR="192.168.1.99")
        page.post("/display/api/heartbeat/", {"path": "/", "render": json.dumps(sample(seq=99, fault_lines=9))})
        page.post("/display/api/heartbeat/", {"path": "/", "render": ""})
        self.assertTrue(Heartbeat.objects.filter(ip="192.168.1.99").exists())
        self.assertEqual(list(RenderSample.objects.values_list("pk", "seq")), before)
        state = RenderState.objects.get(screen=self.wall.screen)
        self.assertEqual(state.last_seq, 1)

    def test_legacy_heartbeats_api_is_unchanged(self):
        Heartbeat.objects.create(ip="192.168.1.50", last_seen=timezone.now())
        from django.contrib.auth import get_user_model

        staff = get_user_model().objects.create_user("s", password="pw", is_staff=True)
        c = Client()
        c.force_login(staff)
        clients = c.get("/display/api/heartbeats/").json()["clients"]
        for row in clients:
            self.assertNotIn("render", row)
            self.assertNotIn("screen", row)


class ConcurrentReplayTests(TransactionTestCase):
    """Two copies of one sample at once: exactly one is stored."""

    def setUp(self):
        vault_on(self)
        self.wall = Wall()
        Kiosk(self.wall).provision()

    def test_one_of_two_concurrent_duplicates(self):
        data = sample(seq=3)
        codes = []
        barrier = threading.Barrier(2)

        def go():
            try:
                barrier.wait()
                codes.append(Kiosk(self.wall).post(data).status_code)
            finally:
                connection.close()

        threads = [threading.Thread(target=go) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(codes), [200, 409])
        self.assertEqual(RenderSample.objects.filter(screen=self.wall.screen, seq=3).count(), 1)
