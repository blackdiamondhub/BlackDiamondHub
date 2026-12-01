"""Core speaks of two roles, "guest" and "admin" (bdh_sdk.plugins.ROLES).

The hub once had an "owner" mode (now admin) and a "dashboard" mode (now
guest with no stay in progress). Nothing in the hub's code or pages may use
those names again, except to accept them from apps on SDKs before 0.57
(such lines mention 0.57 or LEGACY) and the unrelated "owner" of a shared blob.
"""
import re
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[2]
PACKAGES = ("hub", "broker", "hub_settings", "hub_mcp", "BlackDiamondHub", "templates")
FORBIDDEN = re.compile(
    r"""["']owner["']|["']dashboard["']|\bOWNER(_ONLY|_KIND)?\b|\bDASHBOARD\b|is-owner|mode-owner|mode-dashboard"""
    r"""|\bowner(s|'s)?\b(?! of)|\bOwners?\b|dashboard[ -]mode|dashboard_control""")
# The broker's shared blobs belong to an "owner" app; unrelated to roles.
# Sonos groups rooms under their "owner" zone.
ALLOWED_FILES = {"broker/models.py", "broker/shares.py", "hub_settings/apps_views.py", "hub_settings/speakers/sonos.py"}


def offending_lines():
    for package in PACKAGES:
        for path in sorted((ROOT / package).rglob("*")):
            rel = path.relative_to(ROOT).as_posix()
            if path.suffix not in (".py", ".html", ".js", ".css") or rel in ALLOWED_FILES:
                continue
            if "/tests/" in f"/{rel}" or path.name.startswith("test") or "/migrations/" in rel:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if FORBIDDEN.search(line) and "0.57" not in line and "LEGACY" not in line:
                    yield f"{rel}:{number}: {line.strip()}"


class RoleNamesTests(SimpleTestCase):
    def test_no_owner_or_dashboard_modes_in_core(self):
        self.assertEqual(list(offending_lines()), [])

    def test_the_scan_catches_them(self):
        for line in ('mode = "owner"', "if mode == DASHBOARD:", "the owner's phone", '<nav class="is-owner">',
                     "Owner sign in"):
            self.assertTrue(FORBIDDEN.search(line), line)
        for line in ("vault.get_secret(VAULT_OWNER, key)", "provides.stat_owners()", "the admin's phone"):
            self.assertFalse(FORBIDDEN.search(line), line)