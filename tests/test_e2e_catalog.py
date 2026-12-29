"""The stack-e2e catalog lists an app's versions newest first in PEP 440 order (#608).

tests/e2e/catalog.py once split versions on dots and int()-ed each part, so a
beta such as 0.1.0b1 raised ValueError and an app whose only release was a
beta could not run stack-e2e. These run catalog.py's real main() on betas,
finals and mixed lists, so any non-PEP 440 sort fails here, in unit-tests.
"""
import importlib.util
import json
import tempfile
from pathlib import Path
from unittest import TestCase

CATALOG_PY = Path(__file__).resolve().parent / "e2e" / "catalog.py"


def _load():
    spec = importlib.util.spec_from_file_location("e2e_catalog", CATALOG_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class StackE2ECatalogOrderTests(TestCase):
    catalog = _load()

    def build(self, versions, app_id="door_watch"):
        """Run catalog.main with one fake app build per version; return the listed versions."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            args = []
            for i, version in enumerate(versions):
                app_json = tmp / f"bdh-app-{i}.json"
                app_json.write_text(json.dumps({
                    "id": app_id, "version": version,
                    "manifest": {"api_version": 2, "permissions": [], "network": "none"},
                }))
                wheel = tmp / f"{app_id}-{version}-py3-none-any.whl"
                wheel.write_bytes(version.encode())
                args += [str(app_json), f"img:{version}", str(wheel), "Door Alerts"]
            out = tmp / "catalog.json"
            self.catalog.main(str(out), "http://127.0.0.1/", "base:1", *args)
            return [v["version"] for v in json.loads(out.read_text())["apps"][app_id]["versions"]]

    def test_beta_only(self):
        self.assertEqual(self.build(["0.1.0b1"]), ["0.1.0b1"])

    def test_betas(self):
        self.assertEqual(self.build(["0.1.0b1", "0.1.0b10", "0.1.0b2"]), ["0.1.0b10", "0.1.0b2", "0.1.0b1"])

    def test_finals(self):
        self.assertEqual(self.build(["0.9.0", "0.10.0", "0.2.1", "1.0"]), ["1.0", "0.10.0", "0.9.0", "0.2.1"])

    def test_mixed(self):
        # 0.1.0b1 < 0.1.0b2 < 0.1.0 < 0.1.1b1, given in a shuffled order.
        self.assertEqual(self.build(["0.1.0", "0.1.1b1", "0.1.0b1", "0.1.0b2"]),
                         ["0.1.1b1", "0.1.0", "0.1.0b2", "0.1.0b1"])

    def test_release_candidates_and_dev(self):
        self.assertEqual(self.build(["1.0.0", "1.0.0rc1", "1.0.0a1", "1.0.0.dev1", "1.0.0b1", "1.0.0.post1"]),
                         ["1.0.0.post1", "1.0.0", "1.0.0rc1", "1.0.0b1", "1.0.0a1", "1.0.0.dev1"])
