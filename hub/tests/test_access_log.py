"""Daphne's access log never writes a query string (signed links stay out of the logs)."""
import io
import importlib

from daphne.access import AccessLogGenerator
from django.test import SimpleTestCase

from hub import access_log

CLIP = "/speech/clip/" + "a" * 64 + ".mp3?exp=1798334914&sig=" + "b" * 64


class AccessLogTests(SimpleTestCase):
    def setUp(self):
        # The hub's ASGI module installs it, as daphne imports it before serving.
        importlib.import_module("BlackDiamondHub.asgi")

    def lines(self, protocol, action, path):
        out = io.StringIO()
        details = {"client": "10.0.0.5:4000", "path": path, "method": "GET", "status": 206, "size": 10}
        AccessLogGenerator(out)(protocol, action, details)
        return out.getvalue()

    def test_every_logged_action_drops_the_query_string(self):
        for protocol, action in (("http", "complete"), ("websocket", "connecting"), ("websocket", "rejected"),
                                 ("websocket", "connected"), ("websocket", "disconnected")):
            with self.subTest(action=action):
                line = self.lines(protocol, action, CLIP)
                self.assertIn("/speech/clip/", line)
                self.assertNotIn("sig=", line)
                self.assertNotIn("b" * 64, line)
                self.assertNotIn("exp=", line)

    def test_plain_paths_are_unchanged(self):
        self.assertIn('"GET /settings/speech/"', self.lines("http", "complete", "/settings/speech/"))

    def test_install_is_idempotent(self):
        access_log.install()
        access_log.install()
        self.assertEqual(self.lines("http", "complete", "/a?sig=x").count("?…"), 1)