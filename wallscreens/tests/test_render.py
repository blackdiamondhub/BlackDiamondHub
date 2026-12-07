"""Signed render telemetry (wallscreens.render): key agreement, signatures, schema v1,
replay, freshness and rotation. Plan: C:\\Users\\stesli\\code\\_mi_display_gpu\\plan.md section 1."""
import base64
import copy
import io
import json
import threading
from datetime import datetime, timedelta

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
    data = {"v": 1, "boot_id": BOOT, "seq": 1, "ts": int(timezone.now().timestamp()), "hub_nonce": None,
            "age_ms": 0,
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
        self.hub_pub = None
        self.client = Client(REMOTE_ADDR=wall.ip)
        self.transcript = []  # (request body, response body) of the key exchange, as a LAN capture sees it

    def provision(self, pub=OWN, lose_reply=False):
        """``lose_reply``: the hub commits, but the reply never reaches the kiosk."""
        body = json.dumps({"pub": b64(self.pub) if pub is OWN else pub})
        resp = self.wall.webview().post(KEY_PATH, data=body, content_type="application/json")
        self.transcript.append((body.encode(), resp.content))
        if resp.status_code == 200 and pub is OWN and not lose_reply:
            hub_pub = unb64(resp.json()["pub"])
            peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), hub_pub)
            self.key = render.derive(self.private, peer, self.wall.id, self.pub, hub_pub)
            self.hub_pub = hub_pub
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

    def test_a_lost_reply_is_retried_to_the_same_key(self):
        """The hub commits the key, the reply is lost, the kiosk retries with the same public key:
        it gets the same hub public key (200) and derives the same key. Another key still gets 409."""
        first = self.kiosk.provision(lose_reply=True)
        self.assertEqual(first.status_code, 200)
        self.assertIsNone(self.kiosk.key)
        stored = render._key(self.wall.screen)
        retry = self.kiosk.provision()
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.json()["pub"], first.json()["pub"])
        self.assertEqual(self.kiosk.key, stored)
        self.assertEqual(render._key(self.wall.screen), stored)
        self.assertEqual(RenderKey.objects.count(), 1)
        # A third time is still the same answer, and the key works for a signed sample.
        self.assertEqual(self.kiosk.provision().json()["pub"], first.json()["pub"])
        self.assertEqual(self.kiosk.post(sample()).status_code, 200)
        # Any other kiosk key, including a fresh pair on the same wall, gets 409 and changes nothing.
        other = Kiosk(self.wall)
        self.assertEqual((other.provision().status_code, other.key), (409, None))
        self.assertEqual(render._key(self.wall.screen), stored)
        row = RenderKey.objects.get()
        self.assertEqual((row.kiosk_pub, row.hub_pub), (b64(self.kiosk.pub), first.json()["pub"]))

    def test_the_retry_answer_is_the_stored_exchange_not_a_new_one(self):
        """Derive on the hub side with a fixed private key and check the retry returns its public key."""
        hub = ec.derive_private_key(V_HUB_D, ec.SECP256R1())
        pub = render.agree_key(self.wall.screen, b64(self.kiosk.pub), private=hub)
        self.assertEqual(unb64(pub).hex(), V_HUB_PUB)
        # A different private key on the retry must not be used: the stored answer wins.
        again = render.agree_key(self.wall.screen, b64(self.kiosk.pub),
                                 private=ec.generate_private_key(ec.SECP256R1()))
        self.assertEqual(again, pub)
        with self.assertRaises(render.Refused) as no:
            render.agree_key(self.wall.screen, b64(Kiosk(self.wall).pub))
        self.assertEqual((no.exception.status, no.exception.reason), (409, "key_set"))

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
        # The first sample has no hub nonce yet: stored, dated at receipt, not eligible.
        data = sample(age_ms=4000, fault_lines=2, fault_kinds=["gsl_proto"])
        resp = self.kiosk.post(data)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(set(resp.json()), {"restart_frozen", "hub_nonce"})
        self.assertIs(resp.json()["restart_frozen"], False)  # off by default
        self.assertRegex(resp.json()["hub_nonce"], r"^[A-Za-z0-9_-]{22}$")
        self.assertEqual(resp["X-BDH-Sig"], render.response_mac(self.kiosk.key, BOOT, 1, resp.content))
        self.assertIn("no-store", resp["Cache-Control"])
        row = RenderSample.objects.get()
        self.assertEqual(row.data, data)
        self.assertFalse(row.eligible)
        self.assertEqual(row.observed_at, row.received_at - timedelta(milliseconds=4000))
        # The next one echoes the nonce: eligible, dated from when the hub issued it.
        issued = row.received_at
        resp2 = self.kiosk.post(sample(seq=2, age_ms=4000, hub_nonce=resp.json()["hub_nonce"]))
        self.assertEqual(resp2.status_code, 200)
        self.assertNotEqual(resp2.json()["hub_nonce"], resp.json()["hub_nonce"])
        row = RenderSample.objects.get(seq=2)
        self.assertTrue(row.eligible)
        self.assertEqual(row.observed_at, issued - timedelta(milliseconds=4000))
        self.assertEqual(self.rejects(), (0, ""))

    def test_reply_carries_the_setting(self):
        from unittest import mock

        with mock.patch("display.options.value", return_value=True):
            resp = self.kiosk.post(sample())
        self.assertIs(resp.json()["restart_frozen"], True)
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
            {"hub_nonce": ""},
            {"hub_nonce": 1},
            {"hub_nonce": True},
            {"hub_nonce": "a" * 21},
            {"hub_nonce": "a" * 22 + "\n"},
            {"hub_nonce": "a" * 21 + "="},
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
        """Freshness comes from the hub nonce, never the device clock: a sample that is old on
        arrival can't count toward an action however the device clock is set."""
        start = timezone.now().replace(microsecond=0)

        def at(seconds):
            return start + timedelta(seconds=seconds)

        # Held 110 s in transit with an honest clock: outside the replay window, refused.
        with self.assertRaises(render.Refused) as no:
            render.accept(self._request(sample(seq=1, ts=int(start.timestamp()), fault_lines=3,
                                               fault_kinds=["gsl_proto"])), now=at(110))
        self.assertEqual(no.exception.reason, "clock")

        # The reviewer's case. The hub issues a nonce at T; the kiosk clock is 25 s ahead; it sends at
        # T+30 a fault measured 60 s earlier (age 60 s); the send is held 35 s, so it arrives at T+65.
        # Its ts (T+55 by its clock) is within the window. It is 95 s old on arrival: not eligible,
        # and dated no later than the truth (T-30).
        t = 1000
        nonce = self._issue(at(t))
        render.accept(self._request(sample(seq=10, ts=int(at(t + 30 + 25).timestamp()), age_ms=60_000,
                                           hub_nonce=nonce, fault_lines=3, fault_kinds=["gsl_proto"])),
                      now=at(t + 65))
        row = RenderSample.objects.get(seq=10)
        self.assertFalse(row.eligible)
        self.assertLessEqual(row.observed_at, at(t - 30))
        self.assertEqual(row.observed_at, at(t - 60))

        # Mutation control: the same skewed clock and the same nonce chain, but sent promptly with a
        # fresh measurement (age 5 s, 2 s in transit), is eligible. So the case above fails on its age.
        t = 2000
        nonce = self._issue(at(t))
        render.accept(self._request(sample(seq=12, ts=int(at(t + 30 + 25).timestamp()), age_ms=5_000,
                                           hub_nonce=nonce, fault_lines=3, fault_kinds=["gsl_proto"])),
                      now=at(t + 32))
        row = RenderSample.objects.get(seq=12)
        self.assertTrue(row.eligible)
        self.assertEqual(row.observed_at, at(t - 5))

        # Without a nonce the same prompt sample is not eligible (the first after boot or provisioning).
        t = 3000
        self._issue(at(t))
        render.accept(self._request(sample(seq=14, ts=int(at(t + 30).timestamp()), age_ms=5_000)),
                      now=at(t + 32))
        self.assertFalse(RenderSample.objects.get(seq=14).eligible)

    def test_nonce_rules(self):
        start = timezone.now().replace(microsecond=0)

        def at(seconds):
            return start + timedelta(seconds=seconds)

        def send(seq, when, nonce, age_ms=0):
            render.accept(self._request(sample(seq=seq, ts=int(at(when).timestamp()), age_ms=age_ms,
                                               hub_nonce=nonce)), now=at(when))
            return RenderSample.objects.get(seq=seq)

        # Unknown nonce (well formed, never issued, or issued to another screen): not eligible.
        nonce = self._issue(at(0))
        self.assertFalse(send(2, 10, "A" * 22).eligible)
        other = Wall(name="Hall")
        other_kiosk = Kiosk(other)
        other_kiosk.provision()
        foreign = other_kiosk.post(sample()).json()["hub_nonce"]
        self.assertFalse(send(3, 11, foreign).eligible)
        # The age limit: 90 s from issue to receipt counts, 91 s doesn't (with age 0). So any nonce
        # older than the ruling's 120 s can't count either.
        nonce = self._issue(at(100), seq=4)
        self.assertTrue(send(5, 190, nonce).eligible)
        nonce = self._issue(at(200), seq=6)
        self.assertFalse(send(7, 291, nonce).eligible)
        nonce = self._issue(at(300), seq=8)
        self.assertFalse(send(9, 300 + 121, nonce).eligible)
        # age_ms counts toward the same limit: 60 s after issue plus 31 s of age is too old.
        nonce = self._issue(at(500), seq=10)
        self.assertFalse(send(11, 560, nonce, age_ms=31_000).eligible)
        # The last few nonces stay valid (a lost reply), dated from their own, earlier, issue time.
        old = self._issue(at(700), seq=12)
        self._issue(at(710), seq=13)
        row = send(14, 720, old)
        self.assertTrue(row.eligible)
        self.assertEqual(row.observed_at, at(700))
        # Older than the last NONCE_KEEP is forgotten.
        stale = self._issue(at(800), seq=15)
        for i in range(render.NONCE_KEEP):
            self._issue(at(801 + i), seq=16 + i)
        self.assertFalse(send(30, 810, stale).eligible)

    def _issue(self, when, seq=None):
        """Accept a plain sample at ``when`` and return the hub nonce issued with it."""
        state = RenderState.objects.get(screen=self.wall.screen)
        seq = seq or state.last_seq + 1
        render.accept(self._request(sample(seq=seq, ts=int(when.timestamp()))), now=when)
        state.refresh_from_db()
        nonce, issued = state.nonces[-1]
        self.assertEqual(datetime.fromisoformat(issued), when)
        return nonce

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