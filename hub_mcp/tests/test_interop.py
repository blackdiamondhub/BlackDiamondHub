"""T10: the official ``mcp`` Python client against a real daphne-mcp.

Needs a virtualenv with requirements-interop.txt; ``BDH_MCP_INTEROP_PYTHON``
names its python (CI sets it). Skipped without it.
"""
import json
import os
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path

from django.conf import settings
from django.db import connection
from django.test import TransactionTestCase, tag

from hub_mcp import config, protocol, tokens

CLIENT = Path(__file__).with_name("interop_client.py")
ROOT = Path(settings.BASE_DIR)


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@tag("interop")
@unittest.skipUnless(os.environ.get("BDH_MCP_INTEROP_PYTHON"), "BDH_MCP_INTEROP_PYTHON not set")
class InteropTests(TransactionTestCase):
    def setUp(self):
        config.set_enabled(True)
        self.port = _free_port()
        env = dict(os.environ, DB_NAME=connection.settings_dict["NAME"], MCP_ALLOWED_NETS="127.0.0.1/32",
                   DJANGO_SETTINGS_MODULE="hub_mcp.tests.interop_settings", BDH_PROCESS="", PYTHONUNBUFFERED="1")
        self.server = subprocess.Popen(
            [sys.executable, "-m", "daphne", "-b", "127.0.0.1", "-p", str(self.port), "hub_mcp.asgi:application"],
            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.addCleanup(self.stop)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if self.server.poll() is not None:
                self.fail(f"daphne-mcp exited: {self.server.stdout.read().decode(errors='replace')}")
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
                return
            except OSError:
                time.sleep(0.25)
        self.fail("daphne-mcp didn't start")

    def stop(self):
        self.server.terminate()
        try:
            self.server.wait(10)
        except subprocess.TimeoutExpired:
            self.server.kill()
            self.server.wait()
        self.server.stdout.close()

    def test_official_client_initializes_lists_and_calls(self):
        _client, token = tokens.mint("interop", tokens.PRESETS["read"][1])
        run = subprocess.run([os.environ["BDH_MCP_INTEROP_PYTHON"], str(CLIENT),
                              f"http://127.0.0.1:{self.port}/mcp", token],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stderr[-4000:])
        out = json.loads(run.stdout.strip().splitlines()[-1])
        self.assertIn(out["protocol_version"], protocol.SUPPORTED)
        self.assertEqual(out["server"], protocol.SERVER_NAME)
        self.assertEqual(out["tools"], sorted(["hub_status", "apps_list", "app_get", "catalog_versions",
                                               "audit_list", "app_logs", "connection_report"]))
        self.assertFalse(out["is_error"])
        self.assertIn("hub", out["status"])
        self.assertNotIn(token, run.stdout + run.stderr)
