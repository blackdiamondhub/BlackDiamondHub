"""Signed render telemetry (wallscreens.render): key agreement, signatures, schema v1,
replay, freshness and rotation. Plan: C:\\Users\\stesli\\code\\_mi_display_gpu\\plan.md section 1."""
import base64
import copy
import io
import json
import threading
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from cryptography.hazmat.primitives.asymmetric import ec
from django.core.management import call_command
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
OWN = object()  # Kiosk.provision default: send the kiosk's own public key
KEY = bytes(range(32))

# Key agreement vectors. bdh-display's RenderKeyAgreementTest checks the same: change both together.
V_KIOSK_D = int("11" * 32, 16)
V_HUB_D = int("22" * 32, 16)
V_SCREEN = "0123456789abcdef"
V_KIOSK_PUB = ("040217e617f0b6443928278f96999e69a23a4f2c152bdf6d6cdf66e5b80282d4ed"
               "194a7debcb97712d2dda3ca85aa8765a56f45fc758599652f2897c65306e5794")
V_HUB_PUB = ("04d65a93977caa3d1b081852ff57a79e465f1660577304baead505dd3a48589cf3"
             "50185e895372df6221ea3a137557e473fddb6755f05bd507c3c533fce9c91285")
V_KEY = "ef154f6fdd1595b5820f783902a49066306e393db50373640b61b04f53a0f680"


def sample(**over):
    data = {"v": 1, "boot_id": BOOT, "seq": 1, "ts": int(timezone.now().timestamp()), "age_ms": 0,
            "uptime_s": 100, "screen_on": True, "visible": True, "frame_age_s": 3, "main_stall_s": 0,
            "fault_lines": 0, "fault_kinds": [], "fault_inherited": False, "log_ok": True, "log_lines": 12,
            "stall_kills": 0}
    data.update(over)
    return data


def b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def vault_on(test, *pairs):
    vault.set_provider(vault.StaticKeyProvider(*(pairs or [("k1", b"\x07" * 32)])))
    test.addCleanup(vault.set_provider, None)


class Kiosk:
    """A screen's kiosk app: agrees its key with the hub and posts signed samples."""

    def __init__(self, wall):
        self.wall = wall
        self.private = ec.generate_private_key(ec.SECP256R1())
        self.pub = render.public_bytes(self.private)
        self.key = None
        self.client = Client(REMOTE_ADDR=wall.ip)
        self.transcript = []  # (request body, response body) of the key exchange, as a LAN capture sees it

    def provision(self, pub=OWN):
        body = json.dumps({"pub": b64(self.pub) if pub is OWN else pub})
        resp = self.wall.webview().post(KEY_PATH, data=body, content_type="application/json")
        self.transcript.append((body.encode(), resp.content))
        if resp.status_code == 200 and pub is OWN:
            hub_pub = unb64(resp.json()["pub"])
            peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), hub_pub)
            self.key = render.derive(self.private, peer, self.wall.id, self.pub, hub_pub)
        return resp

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
    """The same vectors are in bdh-display's RenderSignerTest and RenderKeyAgreementTest."""

    def test_request_vector(self):
        self.assertEqual(
            render.request_mac(KEY, "POST", PATH, b'{"v":1}', BOOT, 7, 1796600000),
            "846b3f07f965bc31c736128cf97cacf4adebe3e316afd462db6aed078f628102")

    def test_response_vector(self):
        self.assertEqual(
            render.response_mac(KEY, BOOT, 7, b'{"restart_frozen": true}'),
            "c5efa708816ec8b7db30d79628c98069df3204e9f2f7e360b51a22c93b2cc29a")

    def test_key_agreement_vector_from_both_sides(self):
        kiosk = ec.derive_private_key(V_KIOSK_D, ec.SECP256R1())
        hub = ec.derive_private_key(V_HUB_D, ec.SECP256R1())
        kiosk_pub, hub_pub = render.public_bytes(kiosk), render.public_bytes(hub)
        self.assertEqual((kiosk_pub.hex(), hub_pub.hex()), (V_KIOSK_PUB, V_HUB_PUB))
        on_hub = render.derive(hub, kiosk.public_key(), V_SCREEN, kiosk_pub, hub_pub)
        on_kiosk = render.derive(kiosk, hub.public_key(), V_SCREEN, kiosk_pub, hub_pub)
        self.assertEqual((on_hub.hex(), on_kiosk.hex()), (V_KEY, V_KEY))
        # Bound to the screen and to both public keys, in order.
        self.assertNotEqual(render.derive(hub, kiosk.public_key(), "fedcba9876543210", kiosk_pub, hub_pub).hex(), V_KEY)
        self.assertNotEqual(render.derive(hub, kiosk.public_key(), V_SCREEN, hub_pub, kiosk_pub).hex(), V_KEY)


class RenderKeyTests(TestCase):
    def setUp(self):
        vault_on(self)
        self.wall = Wall()
        self.kiosk = Kiosk(self.wall)

    def test_agreed_once_and_stored_encrypted(self):
        resp = self.kiosk.provision()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(set(resp.json()), {"ok", "pub"})
        self.assertIn("no-store", resp["Cache-Control"])
        self.assertEqual(render._key(self.wall.screen), self.kiosk.key)
        row = RenderKey.objects.get(screen=self.wall.screen)
        self.assertNotIn(self.kiosk.key.hex().encode(), bytes(row.ciphertext))
        self.assertNotIn(self.kiosk.key, bytes(row.ciphertext))
        self.assertTrue(RenderState.objects.filter(screen=self.wall.screen).exists())
        again = Kiosk(self.wall).provision()
        self.assertEqual((again.status_code, again.json()["error"]), (409, "key_set"))
        self.assertEqual(render._key(self.wall.screen), self.kiosk.key)

    def test_a_passive_capture_cannot_reproduce_the_key(self):
        self.kiosk.provision()
        key = self.kiosk.key
        (request, reply), = self.kiosk.transcript
        captured = request + reply
        for form in (key, key.hex().encode(), b64(key).encode(), base64.b64encode(key)):
            self.assertNotIn(form, captured)
        kiosk_pub, hub_pub = unb64(json.loads(request)["pub"]), unb64(json.loads(reply)["pub"])
        self.assertEqual(set(json.loads(request)), {"pub"})
        self.assertEqual(set(json.loads(reply)), {"ok", "pub"})
        # Everything in the capture is public: an eavesdropper with its own key pair, or treating the
        # public values as key material, gets a different key. Only the two private keys reproduce it.
        eve = ec.generate_private_key(ec.SECP256R1())
        for peer in (kiosk_pub, hub_pub):
            point = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), peer)
            self.assertNotEqual(render.derive(eve, point, self.wall.id, kiosk_pub, hub_pub), key)
        self.assertNotIn(key, {kiosk_pub[:32], kiosk_pub[33:], hub_pub[:32], hub_pub[33:]})

    def test_needs_the_screen_credential(self):
        body = json.dumps({"pub": b64(self.kiosk.pub)})
        self.assertEqual(Client().post(KEY_PATH, data=body, content_type="application/json").status_code, 401)
        r = Client(HTTP_AUTHORIZATION=f"BDH-Screen {self.wall.id}:{'x' * 43}").post(
            KEY_PATH, data=body, content_type="application/json")
        self.assertEqual(r.status_code, 401)
        self.assertFalse(RenderKey.objects.exists())

    def test_bad_public_keys(self):
        good = bytearray(self.kiosk.pub)
        off_curve = bytes(good[:-1]) + bytes([good[-1] ^ 1])
        compressed = bytes([2 + (good[-1] & 1)]) + bytes(good[1:33])
        for bad in ("", "!!!", b64(bytes(32)), b64(off_curve), b64(compressed), b64(b"\x04" + bytes(64)),
                    12345, None, b64(self.kiosk.pub) + "\n"):
            with self.subTest(bad=bad):
                self.assertEqual(self.kiosk.provision(pub=bad).status_code, 400)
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
        self.assertEqual(resp["X-BDH-Sig"], render.response_mac(self.kiosk.key, BOOT, 1, resp.content))
        self.assertIn("no-store", resp["Cache-Control"])
        row = RenderSample.objects.get()
        self.assertEqual(row.data, data)
        self.assertTrue(row.eligible)
        sent = datetime.fromtimestamp(data["ts"], dt_timezone.utc)
        self.assertEqual(row.observed_at, min(row.received_at, sent) - timedelta(milliseconds=4000))
        self.assertEqual(self.rejects(), (0, ""))

    def test_reply_carries_the_setting(self):
        from unittest import mock

        with mock.patch("display.options.value", return_value=False):
            resp = self.kiosk.post(sample())
        self.assertEqual(resp.json(), {"restart_frozen": False})
        self.assertEqual(resp["X-BDH-Sig"], render.response_mac(self.kiosk.key, BOOT, 1, resp.content))

    def test_missing_or_bad_signature_is_refused_with_no_fallback(self):
        data = sample()
        good = render.request_mac(self.kiosk.key, "POST", PATH,
                                  json.dumps(data, separators=(",", ":")).encode(), BOOT, 1, data["ts"])
        cases = [
            ({"auth": ""}, "no_auth"),
            ({"auth": f"BDH-Screen {self.wall.id}:{self.wall.secret}"}, "no_auth"),  # the bearer credential
            ({"auth": f"BDH-Render {self.wall.id}:{good}\n"}, "no_auth"),
            ({"auth": f"BDH-Render {self.wall.id}\n:{good}"}, "no_auth"),
            ({"sig": "0" * 64}, "bad_sig"),
            ({"key": b"\x02" * 32}, "bad_sig"),
            ({"path": "/wall-screens/device/check-in/"}, "bad_sig"),
            ({"public_id": "ffffffffffffffff"}, "no_auth"),
        ]
        for kw, reason in cases:
            with self.subTest(kw=kw):
                self.refused(self.kiosk.post(data, **kw), 401, reason)
        body = json.dumps(data).encode()
        sig = render.request_mac(self.kiosk.key, "POST", PATH, body, BOOT, 1, data["ts"])
        tampered = json.dumps({**data, "fault_lines": 5}).encode()
        self.refused(self.kiosk.post(data, body=tampered, sig=sig), 401, "bad_sig")
        self.assertFalse(RenderSample.objects.exists())
        self.assertEqual(self.rejects()[1], "bad_sig")

    def test_screen_without_a_key_is_refused(self):
        other = Wall(name="Hall")
        self.refused(Kiosk(other).post(sample(), key=KEY), 401, "no_key")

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

    def test_signed_malformed_samples_get_400_not_500(self):
        """Correctly signed, so they reach the full schema check: unhashable kinds and a boot id with a
        trailing newline must be refused cleanly."""
        for i, over in enumerate([
            {"fault_kinds": [{"a": 1}]},
            {"fault_kinds": [["egl_swap"]]},
            {"fault_kinds": ["egl_swap", {"a": 1}]},
            {"boot_id": BOOT + "\n"},
            {"boot_id": "ABCDEF00-0000-4000-8000-000000000001"},  # upper case: BOOT itself has no letters
        ]):
            with self.subTest(over=over):
                resp = self.kiosk.post(sample(seq=1 + i, **over))
                self.refused(resp, 400, "schema")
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

    def test_clock_window_is_30_seconds(self):
        now = int(timezone.now().timestamp())
        self.refused(self.kiosk.post(sample(seq=1, ts=now - 32)), 409, "clock")
        self.refused(self.kiosk.post(sample(seq=2, ts=now + 32)), 409, "clock")
        self.refused(self.kiosk.post(sample(seq=3, ts=now - 110)), 409, "clock")
        self.assertEqual(self.kiosk.post(sample(seq=4, ts=now + 25)).status_code, 200)

    def test_a_delayed_fault_never_counts(self):
        """A fault measured 110 s before the hub got it can't look fresh or count toward an action."""
        start = timezone.now().replace(microsecond=0)
        held = int(start.timestamp())

        def at(seconds):
            return start + timedelta(seconds=seconds)

        # Sent right away but held 110 s in transit: outside the clock window, refused.
        with self.assertRaises(render.Refused) as no:
            render.accept(self._request(sample(seq=1, ts=held, fault_lines=3, fault_kinds=["gsl_proto"])),
                          now=at(110))
        self.assertEqual(no.exception.reason, "clock")
        # Measured 60 s before sending and held 29 s (89 s old in all): stored, dated by its real age,
        # and not eligible. Held 50 s plus 60 s of age (110 s) is refused by the clock again.
        render.accept(self._request(sample(seq=2, ts=held, age_ms=60_000, fault_lines=3,
                                           fault_kinds=["gsl_proto"])), now=at(29))
        row = RenderSample.objects.get(seq=2)
        self.assertFalse(row.eligible)
        self.assertEqual(row.observed_at, datetime.fromtimestamp(held, dt_timezone.utc) - timedelta(seconds=60))
        self.assertGreaterEqual((at(29) - row.observed_at).total_seconds(), 89)
        with self.assertRaises(render.Refused):
            render.accept(self._request(sample(seq=3, ts=held, age_ms=60_000)), now=at(50))
        # A device clock running ahead can't make a sample look newer than its receipt.
        render.accept(self._request(sample(seq=4, ts=held + 25)), now=at(1))
        row = RenderSample.objects.get(seq=4)
        self.assertTrue(row.eligible)
        self.assertEqual(row.observed_at, at(1))
        # Exactly at the transit limit still counts; one second over doesn't.
        render.accept(self._request(sample(seq=5, ts=held + 2)), now=at(2 + render.MAX_TRANSIT_S))
        render.accept(self._request(sample(seq=6, ts=held + 3)), now=at(4 + render.MAX_TRANSIT_S))
        self.assertEqual(dict(RenderSample.objects.filter(seq__in=[5, 6]).values_list("seq", "eligible")),
                         {5: True, 6: False})

    def _request(self, data):
        from django.test import RequestFactory

        body = json.dumps(data, separators=(",", ":")).encode()
        sig = render.request_mac(self.kiosk.key, "POST", PATH, body, data["boot_id"], data["seq"], data["ts"])
        return RequestFactory().post(PATH, data=body, content_type="application/json",
                                     HTTP_AUTHORIZATION=f"BDH-Render {self.wall.id}:{sig}")

    def test_keeps_the_newest(self):
        for seq in range(1, render.KEEP + 6):
            self.assertEqual(self.kiosk.post(sample(seq=seq)).status_code, 200)
        seqs = sorted(RenderSample.objects.values_list("seq", flat=True))
        self.assertEqual(len(seqs), render.KEEP)
        self.assertEqual(seqs[-1], render.KEEP + 5)

    def test_latest_is_the_accepted_state_not_the_newest_time(self):
        """A new boot whose receipt time is earlier than the old boot's last sample (hub clock stepped
        back) is still the newest: latest() follows the state, not received_at."""
        start = timezone.now()
        ts = int(start.timestamp())
        render.accept(self._request(sample(seq=9, ts=ts, screen_on=True)), now=start + timedelta(seconds=20))
        render.accept(self._request(sample(boot_id=BOOT2, seq=1, ts=ts, screen_on=False)), now=start)
        newest = render.latest()[self.wall.screen.pk]
        self.assertEqual((newest.boot_id, newest.seq, newest.data["screen_on"]), (BOOT2, 1, False))
        self.assertEqual(render.latest(screen_ids=[self.wall.screen.pk + 1000]), {})

    def test_get_is_refused(self):
        self.assertEqual(self.kiosk.client.get(PATH).status_code, 405)


class RotationTests(TestCase):
    """Rotating the vault key re-encrypts render keys too, so the old key can be removed."""

    OLD, NEW = ("k1", b"\x07" * 32), ("k2", b"\x09" * 32)

    def test_render_key_survives_rotation_and_removing_the_old_key(self):
        vault_on(self, self.OLD)
        wall = Wall()
        kiosk = Kiosk(wall)
        kiosk.provision()
        vault.set_secret("cams", "pw", "s3cret")
        vault.set_provider(vault.StaticKeyProvider(self.OLD, self.NEW))
        call_command("rotate_secrets_key", stdout=io.StringIO())
        self.assertEqual(RenderKey.objects.get().key_id, "k2")
        vault.set_provider(vault.StaticKeyProvider(self.NEW))  # the old key line removed
        self.assertEqual(kiosk.post(sample()).status_code, 200)
        self.assertEqual(vault.get_secret("cams", "pw"), "s3cret")

    def test_rotation_reaches_every_model_that_stores_ciphertext(self):
        """The class: any model with vault ciphertext must be found by rotate(), with its binding."""
        from django.apps import apps

        found = set(m._meta.label for m in vault.encrypted_models())
        # Vault ciphertext is a key_id + ciphertext pair (vault.encrypt's output). A bare "nonce" is
        # not enough: egress.EgressAction.nonce is a random undo-revision token, not ciphertext.
        expected = {m._meta.label for m in apps.get_models()
                    if {"key_id", "ciphertext"} & {f.name for f in m._meta.get_fields()}}
        self.assertEqual(found, expected)
        self.assertIn("wallscreens.RenderKey", found)
        self.assertIn("hub_settings.AppSecret", found)

    def test_a_model_with_ciphertext_but_no_binding_fails_loudly(self):
        from types import SimpleNamespace
        from unittest import mock

        from django.apps import apps

        class Stray:  # stands in for a model; a real one would stay in the app registry
            class _meta:
                label = "wallscreens.Stray"

                @staticmethod
                def get_fields():
                    return [SimpleNamespace(name=n) for n in ("id", "key_id", "nonce", "ciphertext")]

        real = apps.get_models
        with mock.patch.object(apps, "get_models", lambda *a, **k: list(real(*a, **k)) + [Stray]):
            with self.assertRaises(vault.SecretStoreError):
                vault.encrypted_models()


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


class ConcurrentTests(TransactionTestCase):
    """Accepting under the state lock: duplicates store once, and the newest is what the state says."""

    def setUp(self):
        vault_on(self)
        self.wall = Wall()
        self.kiosk = Kiosk(self.wall)
        self.kiosk.provision()

    def race(self, *datas):
        codes, barrier = {}, threading.Barrier(len(datas))

        def go(i, data):
            try:
                kiosk = copy.copy(self.kiosk)
                kiosk.client = Client(REMOTE_ADDR=self.wall.ip)  # one client per thread
                barrier.wait()
                codes[i] = kiosk.post(data).status_code
            finally:
                connection.close()

        threads = [threading.Thread(target=go, args=(i, d)) for i, d in enumerate(datas)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return [codes[i] for i in range(len(datas))]

    def test_one_of_two_concurrent_duplicates(self):
        self.assertEqual(sorted(self.race(sample(seq=3), sample(seq=3))), [200, 409])
        self.assertEqual(RenderSample.objects.filter(screen=self.wall.screen, seq=3).count(), 1)

    def test_opposing_states_at_once_latest_matches_the_accepted_state(self):
        for round_ in range(6):
            base = 10 * (round_ + 1)
            on, off = sample(seq=base, screen_on=True), sample(seq=base + 1, screen_on=False)
            pair = (on, off) if round_ % 2 else (off, on)
            self.race(*pair)
            state = RenderState.objects.get(screen=self.wall.screen)
            newest = render.latest()[self.wall.screen.pk]
            self.assertEqual((newest.boot_id, newest.seq), (state.boot_id, state.last_seq))
            self.assertEqual(newest.data["screen_on"], newest.seq == base)