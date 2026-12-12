"""Every Font Awesome icon the hub names exists in the Font Awesome the hub loads.

The hub loads Font Awesome 6.0.0-beta3 from static/vendor/ (templates/base.html). Names added to Font
Awesome after that (fa-mobile-screen, fa-display, fa-house-signal, fa-shield-halved)
draw nothing at all: the Settings menu's Phone notifications entry had a blank icon.

hub/tests/data/fontawesome-<version>-classes.txt lists every .fa-* class that version's
all.min.css defines. To move base.html to another version, regenerate it:

    css = Path('static/vendor/fontawesome-<version>/css/all.min.css').read_text()
    sorted(set(re.findall(r'\\.fa-([a-z0-9-]+)(?=[:,{ .\\[)>~+])', css)))
"""
import re
from pathlib import Path

from django.conf import settings
from django.test import TestCase

from hub_settings import apps_views, views

ROOT = Path(settings.BASE_DIR)
DATA = Path(__file__).with_name("data")
LOADED = re.compile(r"fontawesome-([\w.-]+)/css/all(?:\.min)?\.css")
# A class token: fa-name, not part of a longer word and not a prefix built in code ('fa-' + x).
TOKEN = re.compile(r"(?<![\w-])fa-([a-z0-9-]*[a-z0-9])(?![\w-])")
SKIP_DIRS = {".git", "node_modules", "tests", "staticfiles", "venv", ".venv", "vendor"}


def loaded_version():
    found = LOADED.findall((ROOT / "templates" / "base.html").read_text(encoding="utf-8"))
    assert len(found) == 1, f"base.html should load Font Awesome once: {found}"
    return found[0]


def defined_classes():
    path = DATA / f"fontawesome-{loaded_version()}-classes.txt"
    assert path.exists(), f"no class list for the Font Awesome base.html loads: add {path.name} (see this module)"
    return {line.strip() for line in path.read_text().splitlines() if line.strip() and not line.startswith("#")}


class FontAwesomeIconTests(TestCase):
    def assert_draws(self, icon):
        self.assertTrue(icon.startswith("fa-"), icon)
        self.assertIn(icon[3:], defined_classes(), f"{icon} isn't in Font Awesome {loaded_version()}: it draws blank")

    def test_every_settings_menu_icon_draws(self):
        icons = [s["icon"] for s in views._lodge_sections()]
        icons += [icon for _label, icon, _name in views.CUSTOM_PAGES.values()]
        self.assertGreater(len(icons), 10)
        for icon in icons:
            with self.subTest(icon):
                self.assert_draws(icon)

    def test_every_permission_icon_draws(self):
        for _prefix, icon, title, _detail in apps_views.PERMISSIONS:
            with self.subTest(title):
                self.assert_draws(icon)

    def test_every_fa_class_in_the_hub_source_exists(self):
        # Templates, scripts and Python alike: any fa-* class the hub writes.
        names, bad, seen = defined_classes(), {}, 0
        for path in ROOT.rglob("*"):
            if path.suffix not in (".html", ".js", ".py") or not path.is_file():
                continue
            if SKIP_DIRS & set(path.relative_to(ROOT).parts):
                continue
            for m in TOKEN.finditer(path.read_text(encoding="utf-8", errors="ignore")):
                seen += 1
                if m.group(1) not in names:
                    bad.setdefault("fa-" + m.group(1), set()).add(str(path.relative_to(ROOT)))
        self.assertGreater(seen, 50, "the scan found the hub's icons")
        self.assertEqual(bad, {}, f"not in Font Awesome {loaded_version()}, so they draw blank")

    def test_the_scan_catches_a_name_from_a_later_version(self):
        # The class of bug: a name added after the loaded version (fa-mobile-screen is 6.0.0's
        # name for what beta3 calls fa-mobile-screen-button). A prefix built in code isn't a name.
        names = defined_classes()
        self.assertNotIn("mobile-screen", names)
        self.assertIn("mobile-screen-button", names)
        self.assertEqual(TOKEN.findall('<i class="fas fa-mobile-screen fa-fw"></i> "fa-chevron-" + dir'),
                         ["mobile-screen", "fw"])
