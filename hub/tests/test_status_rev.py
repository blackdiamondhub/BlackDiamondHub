"""Tile button revisions (#542): the in-memory counter in hub.status."""
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

from hub import status

ENTRYPOINT = Path(settings.BASE_DIR) / "docker" / "entrypoint.sh"


class SingleProcessGuardTests(SimpleTestCase):
    """hub.status keeps tile revisions in memory, which is right only while one
    process serves both the tile button endpoint and the homepage polls. If this
    fails, the entrypoint started serving the site from more than one process:
    move the counter somewhere shared (e.g. the cache or the database) first."""

    def test_the_site_is_served_by_one_daphne(self):
        lines = [ln.strip() for ln in ENTRYPOINT.read_text().splitlines()
                 if not ln.strip().startswith("#")]
        site = [ln for ln in lines if "BlackDiamondHub.asgi:application" in ln]
        self.assertEqual(len(site), 1, site)
        self.assertTrue(re.match(r"(BDH_PROCESS=web\s+)?exec daphne\b", site[0]), site[0])
        for ln in lines:
            for server in ("gunicorn", "uvicorn", "hypercorn", "--workers", "SO_REUSEPORT"):
                self.assertNotIn(server, ln)
        # The MCP daphne is separate and never serves the site's endpoints.
        others = [ln for ln in lines if re.search(r"^(\w+=\S+\s+)*(exec\s+)?daphne\s", ln)
                  and ln not in site]
        self.assertTrue(others, "expected the separate MCP daphne line")
        self.assertTrue(all("hub_mcp.asgi:application" in ln for ln in others), others)


class RevisionTests(SimpleTestCase):
    def test_bump_is_atomic_and_per_app(self):
        start = status.current_rev("rev-a")[1]
        seen = []

        def press():
            for _ in range(500):
                seen.append(status.bump("rev-a")[1])

        threads = [threading.Thread(target=press) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(seen), list(range(start + 1, start + 2001)))
        self.assertEqual(status.current_rev("rev-a"), (status.EPOCH, start + 2000))
        self.assertEqual(status.current_rev("rev-b-untouched"), (status.EPOCH, 0))

    def test_a_new_process_has_a_new_epoch(self):
        code = ("import django; django.setup(); from hub import status; "
                "print(status.EPOCH, status.current_rev('x')[1])")
        env = {**os.environ, "DJANGO_SETTINGS_MODULE": settings.SETTINGS_MODULE}
        runs = [subprocess.run([sys.executable, "-c", code], cwd=settings.BASE_DIR, env=env,
                               capture_output=True, text=True, check=True).stdout.split()[-2:]
                for _ in range(2)]
        epochs = {r[0] for r in runs} | {status.EPOCH}
        self.assertEqual(len(epochs), 3)
        for e in epochs:
            self.assertRegex(e, r"^[0-9a-f]{16}$")
        self.assertEqual([r[1] for r in runs], ["0", "0"])

    def test_wire_form(self):
        self.assertEqual(status.rev_value(("e1", 3)), {"epoch": "e1", "n": 3})
        self.assertIsNone(status.rev_value(None))
