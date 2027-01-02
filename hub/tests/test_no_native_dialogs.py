"""No native alert/confirm/prompt in the hub's own templates and JS (#475).

The wall screen is a kiosk WebView: a native dialog freezes it with a
browser-styled box, and inside an app iframe it is silently ignored. Use
``data-bdh-confirm`` / ``bdh.confirm`` / ``bdh.toast`` (hub/static/hub/ui.js).

The scan is the one app CI runs (``bdh_sdk.lint.native_dialogs``), so the hub
and the apps follow the same rule. Add ``bdh-lint: allow-dialog`` to a line to
skip it (don't).
"""

import tempfile
from pathlib import Path

from bdh_sdk import lint
from django.test import SimpleTestCase

REPO = Path(__file__).resolve().parents[2]
# Every first-party dir that ships templates or static JS. New Django apps
# must be added here; test_every_app_dir_is_scanned fails until they are.
ROOTS = ("templates", "static", "hub", "hub_settings", "broker", "display",
         "appliances", "appliance_history", "hub_mcp", "wallscreens", "egress", "netroutes", "BlackDiamondHub")
NOT_SHIPPED = {"media", "docs", "tests", "tools", "deploy", "docker", "sites", "staticfiles",
               "node_modules", "venv", ".venv", "build", "dist"}


def _scanned(root):
    return [p for p in root.rglob("*")
            if p.is_file() and p.suffix.lower() in lint.SUFFIXES and not p.name.endswith(".min.js")
            and not (set(p.relative_to(root).parts[:-1]) & lint.SKIP_PARTS)]


class NativeDialogBanTests(SimpleTestCase):
    def test_no_native_dialogs(self):
        found = []
        for name in ROOTS:
            root = REPO / name
            if root.is_dir():
                found += [(f"{name}/{rel}", n, what, line) for rel, n, what, line in lint.native_dialogs(root)]
        self.assertEqual(
            found, [],
            "Native dialogs freeze the wall screen. Use data-bdh-confirm, bdh.confirm or "
            "bdh.toast(message, 'error') instead:\n"
            + "\n".join(f"  {rel}:{n}: {what}(): {line[:120]}" for rel, n, what, line in found))

    def test_scan_covers_the_hub(self):
        files = [p for name in ROOTS if (REPO / name).is_dir() for p in _scanned(REPO / name)]
        rels = {p.relative_to(REPO).as_posix() for p in files}
        # A guard against the scan silently finding nothing (wrong root, renamed dirs).
        self.assertGreaterEqual(len(files), 40, sorted(rels))
        for must in ("templates/base.html", "hub/static/hub/ui.js", "hub/static/hub/home_edit.js",
                     "appliances/templates/appliances/connectors.html",
                     "hub_settings/templates/hub_settings/speech.html",
                     "display/static/display/library.js", "broker/static/broker/embed-host.js"):
            self.assertIn(must, rels)

    def test_every_app_dir_is_scanned(self):
        """A new top-level dir with templates or JS must be in ROOTS (or be NOT_SHIPPED)."""
        missing = []
        for d in sorted(p for p in REPO.iterdir() if p.is_dir() and not p.name.startswith(".")):
            if d.name in ROOTS or d.name in NOT_SHIPPED:
                continue
            if _scanned(d):
                missing.append(d.name)
        self.assertEqual(missing, [], "add these to ROOTS in hub/tests/test_no_native_dialogs.py")

    def test_checker_catches_each_form(self):
        """The checker this test relies on still finds what it should, and skips bdh.* calls."""
        bad = [
            'onclick="return confirm(\'Delete?\')"',
            "alert('x');",
            "window.prompt('Name?');",
            "if (!window.confirm(msg)) return;",
        ]
        good = [
            "bdh.confirm('Delete?').then(go);",
            "BDHUi.toast('Saved');",
            "// alert('old');",
            "x.alert('fine');",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "bad.js").write_text("\n".join(bad) + "\n", encoding="utf-8")
            Path(tmp, "good.html").write_text("<script>\n" + "\n".join(good) + "\n</script>\n", encoding="utf-8")
            found = lint.native_dialogs(tmp)
        self.assertEqual([(rel, n) for rel, n, _w, _l in found],
                         [("bad.js", 1), ("bad.js", 2), ("bad.js", 3), ("bad.js", 4)])
