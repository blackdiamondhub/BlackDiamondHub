import json
import subprocess
import sys
import tempfile
from pathlib import Path

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[2]


class HubSmokeCommandTests(SimpleTestCase):
    def test_unknown_app_is_an_error(self):
        with self.assertRaisesMessage(CommandError, "not installed: nope"):
            call_command("hub_smoke", apps=["nope"])

    def test_smoke_passes_for_an_app(self):
        # Runs in its own process: the command creates its own test database.
        result = subprocess.run(
            [sys.executable, "manage.py", "hub_smoke", "--app", "settings",
             "--settings=hub.tests.smoke_settings"],
            cwd=ROOT, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("settings: GET /settings/location/ -> 200", result.stdout)
        self.assertIn("hub smoke OK", result.stdout)

    def test_a_tile_spelling_the_catalog_name_differently_fails(self):
        # #483: a catalog rename ("Petkit" -> "PetKit") must not leave the app's tile in the old casing.
        # smoke_settings gives the settings plugin one tile, "Location".
        for name, ok in (("LOCATION", False), ("Location", True), ("Lodge settings", True)):
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
                json.dump({"apps": {"settings": {"name": name}}}, f)
            self.addCleanup(Path(f.name).unlink)
            result = subprocess.run(
                [sys.executable, "manage.py", "hub_smoke", "--app", "settings", "--catalog", f.name,
                 "--settings=hub.tests.smoke_settings"],
                cwd=ROOT, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
            if not ok:
                self.assertIn(f"spells the catalog name {name!r} differently", result.stderr)
