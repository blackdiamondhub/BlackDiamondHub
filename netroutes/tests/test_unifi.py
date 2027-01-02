"""The console client (code-review check 4) against a real local TLS server: the pin is checked in the
handshake before the key is written, no proxy is used, redirects aren't followed, errors carry no body."""
import datetime
import hashlib
import os
import socket
import ssl
import tempfile
import threading
from unittest import mock

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from django.test import SimpleTestCase

from netroutes.unifi import Console, UnifiError, read_fingerprint

KEY = "uk-TLS-test-key-0123456789"


def self_signed():
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "unifi.test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=30)).sign(key, hashes.SHA256()))
    return cert, key


class Server:
    """One HTTPS listener on 127.0.0.1 that records every byte it receives and answers ``reply``."""

    def __init__(self, reply=b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n'
                             b'Connection: close\r\n\r\n[]'):
        cert, key = self_signed()
        self.der = cert.public_bytes(serialization.Encoding.DER)
        self.fingerprint = hashlib.sha256(self.der).hexdigest()
        d = tempfile.mkdtemp()
        cpath, kpath = os.path.join(d, "c.pem"), os.path.join(d, "k.pem")
        with open(cpath, "wb") as f:
            f.write(cert.public_bytes(serialization.Encoding.PEM))
        with open(kpath, "wb") as f:
            f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(cpath, kpath)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        self.reply = reply
        self.received = []
        self.handshakes = 0
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        self.sock.settimeout(5)
        while True:
            try:
                raw, _ = self.sock.accept()
            except OSError:
                return
            try:
                with self.ctx.wrap_socket(raw, server_side=True) as tls:
                    self.handshakes += 1
                    tls.settimeout(2)
                    data = b""
                    try:
                        while b"\r\n\r\n" not in data:
                            chunk = tls.recv(4096)
                            if not chunk:
                                break
                            data += chunk
                        # Drain the body too: closing with unread bytes sends an RST, which the client
                        # would see as a lost connection instead of this reply.
                        head, _, body = data.partition(b"\r\n\r\n")
                        length = next((int(line.split(b":", 1)[1]) for line in head.split(b"\r\n")[1:]
                                       if line.lower().startswith(b"content-length:")), 0)
                        while len(body) < length:
                            chunk = tls.recv(4096)
                            if not chunk:
                                break
                            body += chunk
                            data += chunk
                    except (OSError, ssl.SSLError):
                        pass
                    self.received.append(data)
                    if data and callable(self.reply):
                        self.reply(tls)
                    elif data:
                        tls.sendall(self.reply)
            except (OSError, ssl.SSLError):
                self.received.append(b"")

    def close(self):
        self.sock.close()
        self.thread.join(5)


class ConsoleTests(SimpleTestCase):
    def setUp(self):
        self.server = Server()
        self.addCleanup(self.server.close)

    def console(self, fingerprint=None, **kw):
        return Console("127.0.0.1", fingerprint or self.server.fingerprint, KEY, port=self.server.port, **kw)

    def test_read_fingerprint_sends_nothing(self):
        self.assertEqual(read_fingerprint("127.0.0.1", self.server.port), self.server.fingerprint)
        self.server.close()
        self.assertEqual(self.server.received, [b""])

    def test_the_pinned_certificate_gets_the_request_and_the_key(self):
        with self.console() as con:
            self.assertEqual(con.traffic_routes(), [])
        self.server.close()
        self.assertEqual(len(self.server.received), 1)
        self.assertIn(b"GET /proxy/network/v2/api/site/default/trafficroutes ", self.server.received[0])
        self.assertIn(("X-API-KEY: " + KEY).encode(), self.server.received[0])

    def test_another_certificate_never_sees_the_key(self):
        with self.console(fingerprint="00" * 32) as con:
            with self.assertRaises(UnifiError) as got:
                con.traffic_routes()
        self.server.close()
        self.assertEqual(got.exception.code, "tls_pin_mismatch")
        self.assertFalse(got.exception.maybe_sent)
        self.assertEqual(self.server.handshakes, 1)
        self.assertNotIn(KEY.encode(), b"".join(self.server.received))
        self.assertEqual(b"".join(self.server.received), b"")
        self.assertNotIn(KEY, str(got.exception))

    def test_no_proxy_even_when_the_environment_names_one(self):
        env = {"HTTPS_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9", "ALL_PROXY": "http://x:1"}
        with mock.patch.dict(os.environ, env):
            with self.console() as con:
                self.assertEqual(con.traffic_routes(), [])

    def test_a_redirect_is_not_followed(self):
        # The redirect names a second listener that would accept the connection: it must get nothing at all.
        target = Server()
        self.addCleanup(target.close)
        self.server.close()
        self.server = Server(reply=b"HTTP/1.1 302 Found\r\nLocation: https://127.0.0.1:%d/steal\r\n"
                                  b"Content-Length: 0\r\nConnection: close\r\n\r\n" % target.port)
        with self.console() as con:
            with self.assertRaises(UnifiError) as got:
                con.put_traffic_route({"_id": "abc", "enabled": False})
        self.server.close()
        target.close()
        self.assertEqual(got.exception.code, "unifi_http_302")
        self.assertEqual(len(self.server.received), 1)
        self.assertEqual((target.handshakes, target.received), (0, []))  # zero bytes, not even a handshake

    def test_no_time_left_sends_nothing(self):
        import time

        with self.console(deadline=time.monotonic() + 0.1) as con:
            with self.assertRaises(UnifiError) as got:
                con.put_traffic_route({"_id": "abc", "enabled": False})
        self.server.close()
        self.assertEqual(got.exception.code, "unifi_timeout")
        self.assertFalse(got.exception.maybe_sent)  # not started, so the toggle is refused, not "unconfirmed"
        self.assertEqual((self.server.handshakes, self.server.received), (0, []))

    def test_the_deadline_cuts_each_requests_wait(self):
        import time

        self.server.close()
        quiet = socket.socket()
        quiet.bind(("127.0.0.1", 0))
        quiet.listen(1)
        self.addCleanup(quiet.close)
        con = Console("127.0.0.1", "00" * 32, KEY, port=quiet.getsockname()[1], deadline=time.monotonic() + 1.0)
        began = time.monotonic()
        with self.assertRaises(UnifiError):
            con.traffic_routes()
        self.assertLess(time.monotonic() - began, 2.5)  # not the 3 s connect + 8 s read defaults

    def drip(self, tls):
        # Headers at once, then the body one byte every 0.3 s: each read succeeds within any per-read
        # timeout, so only a bound on the whole exchange stops it (CR3-3).
        import time

        tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n"
                    b"Connection: close\r\n\r\n")
        try:
            for _ in range(100):
                tls.sendall(b" ")
                time.sleep(0.3)
        except (OSError, ssl.SSLError):
            pass

    def test_a_slow_drip_reply_is_cut_at_the_deadline(self):
        import time

        self.server.close()
        self.server = Server(reply=self.drip)
        with self.console(deadline=time.monotonic() + 1.0, connect_timeout=3, read_timeout=8) as con:
            began = time.monotonic()
            with self.assertRaises(UnifiError) as got:
                con.traffic_routes()
            took = time.monotonic() - began
        self.assertEqual(got.exception.code, "unifi_timeout")
        self.assertLess(took, 1.6)

    def test_a_slow_drip_after_a_write_may_have_landed(self):
        import time

        self.server.close()
        self.server = Server(reply=self.drip)
        with self.console(deadline=time.monotonic() + 1.0) as con:
            began = time.monotonic()
            with self.assertRaises(UnifiError) as got:
                con.put_traffic_route({"_id": "abc", "enabled": False})
            took = time.monotonic() - began
        self.assertEqual(got.exception.code, "unifi_timeout")
        self.assertTrue(got.exception.maybe_sent)  # the request went out: unconfirmed, never retried
        self.assertLess(took, 1.6)

    def test_a_write_abandoned_mid_handshake_is_never_sent_later(self):
        """Round 3 item 3: the TLS handshake stalls past the deadline, then completes after the caller gave
        up (and, in the toggle, after the site lock is released). The worker must not send the PUT then.
        The socket shutdown is disabled and urllib3's per-phase timeouts are long, so only the fence stops
        it; the reply says nothing was sent (a refusal, not ``unconfirmed``)."""
        import time

        import urllib3

        from netroutes import unifi

        self.server.close()
        go = threading.Event()
        got_bytes = []
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.addCleanup(listener.close)
        ctx = self.server.ctx

        def serve():
            listener.settimeout(5)
            raw, _ = listener.accept()
            go.wait(10)  # the client's ClientHello waits here, unanswered
            try:
                with ctx.wrap_socket(raw, server_side=True) as tls:
                    tls.settimeout(2)
                    data = b""
                    try:
                        while True:
                            chunk = tls.recv(4096)
                            if not chunk:
                                break
                            data += chunk
                    except (OSError, ssl.SSLError):
                        pass
                    got_bytes.append(data)
            except (OSError, ssl.SSLError):
                got_bytes.append(b"")

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        long = urllib3.Timeout(connect=10, read=10)
        with mock.patch.object(unifi, "_shutdown", lambda conn: None), \
                mock.patch.object(Console, "_timeout", lambda self, bound: long):
            con = Console("127.0.0.1", self.server.fingerprint, KEY, port=listener.getsockname()[1],
                          deadline=time.monotonic() + 1.0)
            began = time.monotonic()
            with self.assertRaises(UnifiError) as got:
                con.put_traffic_route({"_id": "abc", "enabled": True})
            took = time.monotonic() - began
            go.set()  # the handshake now completes: the abandoned worker reaches the fence
            t.join(8)
        self.assertEqual(got.exception.code, "unifi_timeout")
        self.assertFalse(got.exception.maybe_sent)
        self.assertLess(took, 1.6)
        self.assertEqual(got_bytes, [b""])  # handshake done, then not one request byte (no PUT, no key)

    def test_the_fence_lets_a_started_write_through_and_reports_it(self):
        from netroutes.unifi import _Gate

        gate = _Gate()
        with gate.lock:
            gate.sending = True  # what _GatedConnection.request sets before writing
        self.assertTrue(gate.cancel())
        self.assertTrue(_Gate().cancel() is False)

    def test_a_write_whose_handshake_times_out_sent_nothing(self):
        """Round 4 item 3, before the send boundary: a TLS peer that accepts and never answers the handshake.
        urllib3's own socket timeout ends it well inside the deadline, in the worker, so only the fence can
        say nothing was sent: a refusal, not ``unconfirmed``, and no request bytes reached the peer."""
        import time

        self.server.close()
        quiet = socket.socket()
        quiet.bind(("127.0.0.1", 0))
        quiet.listen(1)
        self.addCleanup(quiet.close)
        got = []

        def serve():
            quiet.settimeout(5)
            raw, _ = quiet.accept()
            raw.settimeout(3)
            data = b""
            try:
                while True:
                    chunk = raw.recv(4096)
                    if not chunk:
                        break
                    data += chunk
            except OSError:
                pass
            got.append(data)
            raw.close()

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        con = Console("127.0.0.1", self.server.fingerprint, KEY, port=quiet.getsockname()[1],
                      connect_timeout=0.5, read_timeout=0.5, deadline=time.monotonic() + 6.0)
        began = time.monotonic()
        with self.assertRaises(UnifiError) as err:
            con.put_traffic_route({"_id": "abc", "enabled": True})
        took = time.monotonic() - began
        con.close()
        t.join(5)
        self.assertLess(took, 3.0)  # the worker's own timeout, not the 6 s deadline
        self.assertFalse(err.exception.maybe_sent, err.exception.code)
        self.assertNotEqual(err.exception.code, "unifi_lost")
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0].startswith(b"\x16"))  # only the ClientHello (a TLS handshake record)
        self.assertNotIn(b"PUT", got[0])
        self.assertNotIn(KEY.encode(), got[0])

    def test_a_tls_error_in_the_reply_to_a_put_may_have_landed(self):
        """Round 4 item 3, after the send boundary: the console received the whole PUT, then its reply is
        a broken TLS record (plaintext written under the TLS session). That is an SSLError like a failed
        handshake, but the write may have been applied: ``unifi_lost``, ``maybe_sent``, so Controls shows
        it unconfirmed, never refused."""
        import os as _os

        def broken(tls):
            raw = socket.socket(fileno=_os.dup(tls.fileno()))
            try:
                raw.sendall(b"HTTP/1.1 200 OK\r\n" * 8)  # not a TLS record
            finally:
                raw.close()

        self.server.close()
        self.server = Server(reply=broken)
        with self.console() as con:
            with self.assertRaises(UnifiError) as err:
                con.put_traffic_route({"_id": "abc", "enabled": True})
        self.server.close()
        self.assertEqual(len(self.server.received), 1)
        self.assertIn(b"PUT /proxy/network/v2/api/site/default/trafficroutes/abc ", self.server.received[0])
        self.assertTrue(err.exception.maybe_sent, err.exception.code)
        self.assertEqual(err.exception.code, "unifi_lost")

    def test_a_tls_error_in_the_reply_to_a_get_is_just_unreachable(self):
        import os as _os

        def broken(tls):
            raw = socket.socket(fileno=_os.dup(tls.fileno()))
            try:
                raw.sendall(b"HTTP/1.1 200 OK\r\n" * 8)
            finally:
                raw.close()

        self.server.close()
        self.server = Server(reply=broken)
        with self.console() as con:
            with self.assertRaises(UnifiError) as err:
                con.traffic_routes()
        self.assertFalse(err.exception.maybe_sent)

    def test_clients_come_from_stat_sta_with_the_tv_flag(self):
        import json

        from .fixtures import DEFAULT_NET, OFFICE, OUTLET, STAT_STA, VLAN_NET

        self.server.close()
        body = json.dumps(STAT_STA).encode()
        self.server = Server(reply=b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n"
                                   b"Connection: close\r\n\r\n%s" % (len(body), body))
        with self.console() as con:
            got = con.clients()
        self.server.close()
        self.assertIn(b"GET /proxy/network/api/s/default/stat/sta ", self.server.received[0])
        self.assertEqual([c["mac"] for c in got], [OFFICE, "4c:57:39:07:43:a7", "80:4a:f2:8b:25:16", OUTLET])
        self.assertEqual(got[0], {"name": "Office TV", "mac": OFFICE, "ip": "192.168.10.124", "type": "WIRED",
                                  "uplink": "Office TV Switch", "network_id": DEFAULT_NET, "tv": True})
        self.assertEqual([c["tv"] for c in got], [True, True, False, False])
        self.assertEqual((got[1]["network_id"], got[3]["type"]), (VLAN_NET, "WIRELESS"))

    def test_errors_carry_a_code_not_the_body(self):
        self.server.close()
        body = b'{"meta":{"msg":"secret-detail"}}'
        self.server = Server(reply=b"HTTP/1.1 500 Oops\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s"
                                   % (len(body), body))
        with self.console() as con:
            with self.assertRaises(UnifiError) as got:
                con.put_traffic_route({"_id": "abc"})
        self.assertEqual(got.exception.code, "unifi_http_500")
        self.assertTrue(got.exception.maybe_sent)  # a 5xx on a write may have been applied
        self.assertNotIn("secret-detail", str(got.exception))

    def test_a_silent_console_times_out_bounded(self):
        self.server.close()
        quiet = socket.socket()
        quiet.bind(("127.0.0.1", 0))
        quiet.listen(1)
        self.addCleanup(quiet.close)
        con = Console("127.0.0.1", "00" * 32, KEY, port=quiet.getsockname()[1], connect_timeout=0.5,
                      read_timeout=0.5)
        with self.assertRaises(UnifiError) as got:
            con.traffic_routes()
        self.assertIn(got.exception.code, ("unifi_unreachable", "unifi_tls", "unifi_timeout"))

    def test_only_a_host_name_or_address_and_a_fingerprint(self):
        for host in ("http://x", "a b", "1.2.3.4/x", "", None):
            with self.assertRaises(UnifiError):
                Console(host, "00" * 32, KEY)
        with self.assertRaises(UnifiError):
            Console("127.0.0.1", "nope", KEY)
        with self.assertRaises(UnifiError):
            Console("127.0.0.1", "00" * 32, "")
