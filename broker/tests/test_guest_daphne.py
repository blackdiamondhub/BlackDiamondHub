"""R-2 under a real Daphne (#469): an admin's open stream on a *shared* app
ends once they sign out or lose staff, even though a guest could open it
again. The in-process suites (``test_guest_gate.RevocationTests``) cover the
relay and push sockets; this proves the two HTTP streams end through Daphne's
own response path, where Django's ASGI handler could otherwise buffer a
synchronous iterator: the hub's ``_raw`` media and the app port's relay.

A forked child runs ``daphne.server.Server`` on the real ASGI application
(``BlackDiamondHub.asgi``) with a short recheck interval; a stalled upstream
sends one chunk and then nothing.
"""
import http.server
import multiprocessing
import os
import socket
import threading
import time
from unittest import mock, skipUnless

import requests
from urllib3.exceptions import ReadTimeoutError
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.db import connections
from django.test import TransactionTestCase, override_settings, tag
from django.utils import timezone

from broker.models import AppInstall
from broker.tests.base import TEST_IMAGE, manifest, reset_broker, supervisor_runs_installs
from hub import guest_access
from hub_settings.models import GuestShares

RECHECK = 0.2
BOUND = 3.0  # seconds from the change to the stream's end (RECHECK plus slack)


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Stall(http.server.BaseHTTPRequestHandler):
    """One chunk, then nothing until the test ends. A path with ``close`` in
    it answers with ``Connection: close`` and no length (read to EOF): the
    client's connection then has no socket of its own (round 3, item 2)."""
    protocol_version = "HTTP/1.1"
    stop = threading.Event()

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        if "close" in self.path:
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"first")
        else:
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"5\r\nfirst\r\n")
        self.wfile.flush()
        self.stop.wait(30)

    def log_message(self, *args):
        pass


def _serve(hub_port, app_port):
    connections.close_all()  # the parent's connections aren't ours
    from daphne.server import Server

    from BlackDiamondHub.asgi import application

    guest_access.RECHECK_EVERY = RECHECK
    Server(application=application, signal_handlers=False,
           endpoints=[f"tcp:port={hub_port}:interface=127.0.0.1",
                      f"tcp:port={app_port}:interface=127.0.0.1"]).run()


@skipUnless(hasattr(os, "fork"), "needs fork")
@tag("daphne")
class DaphneRevocationTests(TransactionTestCase):
    def setUp(self):
        self.hub_port, self.app_port, up_port = _free_port(), _free_port(), _free_port()
        self.upstream = http.server.ThreadingHTTPServer(("127.0.0.1", up_port), _Stall)
        _Stall.stop.clear()
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        self.upstream_url = f"http://127.0.0.1:{up_port}"
        self.addCleanup(self.upstream.server_close)
        self.addCleanup(self.upstream.shutdown)
        self.addCleanup(_Stall.stop.set)

        hosts = ["127.0.0.1"]
        settings = override_settings(ALLOWED_HOSTS=hosts, APP_PORT_BASE=self.app_port, APP_PORTS=1)
        settings.enable()
        self.addCleanup(settings.disable)
        AppInstall.objects.create(
            app_id="cams", port=self.app_port, upstream=f"http://127.0.0.1:{up_port}",
            runtime=AppInstall.CONTAINER, version="1.2.0", manifest_fetched_at=timezone.now(),
            manifest=manifest(id="cams"), manifest_image=TEST_IMAGE, requested_permissions=[], granted_permissions=[])
        GuestShares.objects.update_or_create(pk=1, defaults={"apps": ["cams"], "revision": 1})
        reset_broker()
        supervisor_runs_installs(self)  # before the fork: the child serves with it
        guest_access.invalidate()
        self.staff = User.objects.create_user("stefan", password="x", is_staff=True)

        connections.close_all()
        ctx = multiprocessing.get_context("fork")
        with mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            self.child = ctx.Process(target=_serve, args=(self.hub_port, self.app_port), daemon=True)
            self.child.start()
        self.addCleanup(self._stop)
        self._wait_up(self.hub_port)
        self._wait_up(self.app_port)

    def _stop(self):
        self.child.terminate()
        self.child.join(5)
        connections.close_all()

    def _wait_up(self, port):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    return
            time.sleep(0.1)
        self.fail(f"daphne didn't listen on {port}")

    def _session(self):
        self.client.force_login(User.objects.get(pk=self.staff.pk))
        return self.client.cookies["sessionid"].value

    def _changes(self):
        return {
            "logout": lambda key: Session.objects.filter(session_key=key).delete(),
            "demotion": lambda key: User.objects.filter(pk=self.staff.pk).update(is_staff=False),
        }

    def _stream_ends(self, url, port, change):
        """Open ``url`` as staff, read the first chunk, apply ``change``; the
        seconds until the stream ended (fails if it doesn't within ``BOUND``)."""
        User.objects.filter(pk=self.staff.pk).update(is_staff=True)
        key = self._session()
        resp = requests.get(url, stream=True, timeout=(3, BOUND + 2),
                            headers={"Host": f"127.0.0.1:{port}"}, cookies={"sessionid": key})
        try:
            self.assertEqual(resp.status_code, 200, resp.text if not resp.ok else "")
            self.assertEqual(resp.raw.read(5), b"first")
            # Read to the end in a thread, and probe the hub while that EOF is
            # still pending: a close stuck on the event loop would freeze it then.
            got = {}

            def read_rest():
                try:
                    got["rest"] = resp.raw.read(1024)
                except ReadTimeoutError:
                    got["timeout"] = True
                got["at"] = time.monotonic()

            reader = threading.Thread(target=read_rest, daemon=True)
            change(key)
            started = time.monotonic()
            reader.start()
            probes_pending = 0
            while reader.is_alive() or time.monotonic() - got.get("at", started) < 0.3:
                pending = reader.is_alive()
                t0 = time.monotonic()
                requests.get(f"http://127.0.0.1:{self.hub_port}/healthz", timeout=2,
                             headers={"Host": f"127.0.0.1:{self.hub_port}"})
                self.assertLess(time.monotonic() - t0, 1.0, "the hub stalled while a stream was ending")
                probes_pending += pending
                if time.monotonic() - started > BOUND + 3:
                    break
                time.sleep(0.05)
            reader.join(1)
            self.assertNotIn("timeout", got, "the stream was still open")
            self.assertGreater(probes_pending, 0, "no probe ran while the EOF was pending")
            took = got["at"] - started
            self.assertEqual(got.get("rest"), b"")
            self.assertLess(took, BOUND)
            return took
        finally:
            resp.close()

    def test_r2_shared_raw_media_ends_on_logout_and_demotion_under_daphne(self):
        url = f"http://127.0.0.1:{self.hub_port}/apps/cams/_raw/live/peak.mjpg"
        for name, change in self._changes().items():
            with self.subTest(name):
                self._stream_ends(url, self.hub_port, change)

    def test_r2_raw_connection_close_upstream_ends_without_stalling_the_hub(self):
        """Round 3, item 2: the app answers ``Connection: close`` (no socket
        on the connection object), the read is stalled mid-body when access
        goes; EOF comes within the bound and ``/healthz`` answers while it's pending."""
        url = f"http://127.0.0.1:{self.hub_port}/apps/cams/_raw/live/close.mjpg"
        for name, change in self._changes().items():
            with self.subTest(name):
                self._stream_ends(url, self.hub_port, change)

    def test_r2_sockets_found_for_a_connection_close_reply(self):
        """The unit half of item 2: ``_sockets`` finds the body's socket when
        ``raw.connection.sock`` is None."""
        from broker.views import _shutdown, _sockets

        resp = requests.get(f"{self.upstream_url}/live/close.mjpg", stream=True, timeout=(3, 5))
        try:
            self.assertIsNone(getattr(resp.raw.connection, "sock", None))
            self.assertEqual(len(_sockets(resp)), 1)
            self.assertEqual(resp.raw.read(5), b"first")
            self.assertTrue(_shutdown(resp))
            self.assertEqual(resp.raw.read(1024), b"")
        finally:
            resp.close()

    def test_r2_shared_app_port_stream_ends_on_logout_and_demotion_under_daphne(self):
        url = f"http://127.0.0.1:{self.app_port}/cams/live.mjpg"
        for name, change in self._changes().items():
            with self.subTest(name):
                self._stream_ends(url, self.app_port, change)

    def test_guest_stream_is_kept_while_shared(self):
        # The control: nothing changes, so the stream stays open past the bound.
        url = f"http://127.0.0.1:{self.hub_port}/apps/cams/_raw/live/peak.mjpg"
        resp = requests.get(url, stream=True, timeout=(3, BOUND), headers={"Host": f"127.0.0.1:{self.hub_port}"})
        try:
            self.assertEqual(resp.raw.read(5), b"first")
            with self.assertRaises(ReadTimeoutError):
                resp.raw.read(1024)
        finally:
            resp.close()
