"""Core speaks of two roles, "guest" and "admin" (bdh_sdk.plugins.ROLES).

The hub once had an "owner" mode (now admin) and a "dashboard" mode (now
guest with no stay in progress). Nothing in the hub's code, pages or docs may
use those names again, except to accept them from apps on SDKs before 0.57
(such lines mention 0.57 or LEGACY) and unrelated owners: of a shared blob, a
display stat, a database table or a socket directory.
"""
import re
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[2]
PACKAGES = ("hub", "broker", "hub_settings", "hub_mcp", "BlackDiamondHub", "templates", "display")
DOCS = ("README.md", "docs")
FORBIDDEN = re.compile(
    r"""["']owner["']|["']dashboard["']|\bOWNER(_ONLY|_KIND)?\b|\bDASHBOARD\b|is-owner|mode-owner|mode-dashboard"""
    r"""|\bowner(s|'s)?\b(?! of)|\bOwners?\b|dashboard[ -]mode|dashboard_control""")
# The broker's shared blobs belong to an "owner" app; unrelated to roles.
# Sonos groups rooms under their "owner" zone. Display stats have an owner app.
ALLOWED_FILES = {"broker/models.py", "broker/shares.py", "hub_settings/apps_views.py", "hub_settings/speakers/sonos.py",
                 "display/catalog.py", "display/stats.py"}
# Docs may still speak of owners that aren't people: a table's, a socket directory's, a function's.
TECHNICAL = re.compile(r"table[- ]owner|owner login|single owner|\| Owner \|", re.IGNORECASE)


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


def offending_doc_lines():
    for doc in DOCS:
        path = ROOT / doc
        for md in sorted(path.rglob("*.md")) if path.is_dir() else [path]:
            rel = md.relative_to(ROOT).as_posix()
            for number, line in enumerate(md.read_text(encoding="utf-8").splitlines(), 1):
                if FORBIDDEN.search(line) and not TECHNICAL.search(line):
                    yield f"{rel}:{number}: {line.strip()}"


class RoleNamesTests(SimpleTestCase):
    def test_no_owner_or_dashboard_modes_in_core(self):
        self.assertEqual(list(offending_lines()), [])

    def test_no_owner_or_dashboard_modes_in_docs(self):
        self.assertEqual(list(offending_doc_lines()), [])

    def test_the_scan_catches_them(self):
        for line in ('mode = "owner"', "if mode == DASHBOARD:", "the owner's phone", '<nav class="is-owner">',
                     "Owner sign in"):
            self.assertTrue(FORBIDDEN.search(line), line)
        for line in ("vault.get_secret(VAULT_OWNER, key)", "provides.stat_owners()", "the admin's phone"):
            self.assertFalse(FORBIDDEN.search(line), line)
        for line in ("the owner's photos", "an owner action", "Owner: Stefan."):
            self.assertTrue(FORBIDDEN.search(line) and not TECHNICAL.search(line), line)
        for line in ("# Optional: table-owner login", "| Socket dir | Owner | Caddy |", "the single owner;"):
            self.assertTrue(TECHNICAL.search(line), line)