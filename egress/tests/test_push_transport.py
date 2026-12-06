"""The daily push over a real socket: only a send that certainly never left
is retried; one that may have been delivered is never sent again (R1)."""
import socket
import threading
from datetime import datetime, timezone as dt_timezone
from unittest import mock

import requests
from django.test import TestCase

from egress import notices, push
from egress.models import AMBIGUOUS, GATHERING, SENT, EgressNotice, EgressPushBatch
from hub_settings import phone, vault
from hub_settings.models import AppSetting

UTC = dt_timezone.utc
KEY = b"\x07" * 32


def at(hour, minute=0):
    return datetime(2026, 12, 3, hour, minute, tzinfo=UTC)


class Ntfy:
    """A one-port stand-in for ntfy. ``mode``: "ok" (200), "reject" (400) or
    "drop" (read the whole request, then close without answering)."""

    def __init__(self, mode):
        self.mode, self.requests = mode, 0
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(5)
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                head, _, body = data.partition(b"\r\n\r\n")
                length = 0
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":")[1])
                while len(body) < length:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    body += chunk
                self.requests += 1  # the message reached "ntfy"
                if self.mode == "ok" or (self.mode in ("307", "308") and self.requests > 1):
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
                elif self.mode == "reject":
                    conn.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                elif self.mode in ("307", "308") and self.requests == 1:
                    # Sends the client back here: a client that follows it POSTs the message again.
                    conn.sendall(f"HTTP/1.1 {self.mode} Moved\r\nLocation: http://127.0.0.1:{self.port}/again\r\n"
                                 "Content-Length: 0\r\nConnection: close\r\n\r\n".encode())
                # "drop": close having read it all

    def close(self):
        self.sock.close()


class TransportCase(TestCase):
    def setUp(self):
        vault.set_provider(vault.StaticKeyProvider(("k1", KEY)))
        self.addCleanup(vault.set_provider, None)
        vault.set_secret(phone.VAULT_OWNER, phone.TOPIC_KEY, "bdh-test-topic")
        for target, kw in (("hub.quiet_hours.site_tz", {"return_value": UTC}),
                           ("hub.quiet_hours.night_window", {"return_value": (22 * 60, 7 * 60)}),
                           ("egress.push._app_name", {"side_effect": lambda a: a.title()})):
            p = mock.patch(target, **kw)
            p.start()
            self.addCleanup(p.stop)

    def serve(self, mode):
        ntfy = Ntfy(mode)
        self.addCleanup(ntfy.close)
        self.point_at(f"http://127.0.0.1:{ntfy.port}")
        return ntfy

    def point_at(self, url):
        AppSetting.objects.update_or_create(app_id="hub", key=phone.SERVER_KEY, defaults={"value": url})

    def first_send(self):
        notices.raise_new_domain("weather", "example.net", pushable=True, now=at(12))
        return push.tick(at(12, 16))


class StageTests(TransportCase):
    def test_negative_control_delivered(self):
        ntfy = self.serve("ok")
        self.assertEqual(self.first_send(), "sent")
        self.assertEqual(ntfy.requests, 1)
        self.assertEqual(EgressPushBatch.objects.get().state, SENT)

    def test_dropped_after_the_request_was_read_is_never_resent(self):
        ntfy = self.serve("drop")
        self.assertEqual(self.first_send(), "ambiguous")
        for minute in (31, 46, 59):
            self.assertEqual(push.tick(at(12, minute)), "idle")
        self.assertEqual(ntfy.requests, 1)
        b = EgressPushBatch.objects.get()
        self.assertEqual((b.state, b.send_date.day), (AMBIGUOUS, 3))  # the date stays used

    def test_rejected_is_not_retried(self):
        ntfy = self.serve("reject")
        self.assertEqual(self.first_send(), "carried")
        self.assertEqual(push.tick(at(12, 31)), "idle")
        self.assertEqual(ntfy.requests, 1)
        self.assertIsNone(EgressNotice.objects.get().batch_id)

    def test_refused_is_retried_and_then_delivered(self):
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        closed.close()  # nothing listens: the connection is refused
        self.point_at(f"http://127.0.0.1:{port}")
        self.assertEqual(self.first_send(), "retry")
        ntfy = self.serve("ok")
        self.assertEqual(push.tick(at(12, 31)), "sent")
        self.assertEqual(ntfy.requests, 1)

    def test_name_not_resolved_is_retried(self):
        self.point_at("http://ntfy.invalid")
        with mock.patch("socket.getaddrinfo", side_effect=socket.gaierror(socket.EAI_NONAME, "no such name")):
            self.assertEqual(self.first_send(), "retry")
        self.assertEqual(EgressPushBatch.objects.get().detail, "ConnectionError")

    def test_stage_of_each_exception(self):
        cases = {
            requests.ConnectTimeout("connect"): "connect_timeout",
            requests.ReadTimeout("read"): "ambiguous",
            requests.ConnectionError(ConnectionResetError()): "ambiguous",
            requests.ConnectionError(BrokenPipeError()): "ambiguous",
            TimeoutError("late"): "ambiguous",
            RuntimeError("other"): "ambiguous",
        }
        for exc, stage in cases.items():
            with self.subTest(exc=type(exc).__name__):
                self.assertEqual(phone.failure_stage(exc), stage)
        # A read timeout wrapped around a refusal still means "it may have gone".
        mixed = requests.ReadTimeout("read")
        mixed.__context__ = ConnectionRefusedError()
        self.assertEqual(phone.failure_stage(mixed), "ambiguous")

    def test_a_redirect_is_ambiguous_and_posts_once(self):
        for mode in ("307", "308"):
            with self.subTest(mode=mode):
                EgressNotice.objects.all().delete()
                EgressPushBatch.objects.all().delete()
                ntfy = self.serve(mode)
                self.assertEqual(self.first_send(), "ambiguous")
                for minute in (31, 46, 59):
                    self.assertEqual(push.tick(at(12, minute)), "idle")  # never retried
                self.assertEqual(ntfy.requests, 1)  # exactly one POST reached the receiver
                b = EgressPushBatch.objects.get()
                self.assertEqual((b.state, b.detail), (AMBIGUOUS, f"HTTP {mode}"))

    def test_negative_control_following_a_redirect_posts_twice(self):
        real = requests.post
        ntfy = self.serve("307")
        with mock.patch("hub_settings.phone.requests.post",
                        side_effect=lambda *a, **k: real(*a, **{**k, "allow_redirects": True})):
            self.first_send()
        self.assertEqual(ntfy.requests, 2)

    def test_server_error_is_ambiguous(self):
        with mock.patch("hub_settings.phone.requests.post", return_value=mock.Mock(status_code=502)):
            self.assertEqual(self.first_send(), "ambiguous")
        self.assertFalse(EgressPushBatch.objects.filter(state=GATHERING).exists())
