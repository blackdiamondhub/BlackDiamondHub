"""Hold buttons on hub pages: one component, the SDK's bdh/hold.js (#474).

The browser behaviour (slide-off and pointercancel cancel) is in
test_holds_ui.py; these checks need no browser.
"""
import re
import subprocess
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles import finders
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from .hold_pages import HOLD_PAGES

ROOT = Path(settings.BASE_DIR)
LAYOUT = ROOT / "hub_settings" / "templates" / "hub_settings" / "_layout.html"
SKIP_DIRS = {"tests", "vendor", "node_modules", "staticfiles", ".venv", "venv"}
# Words a hold must not show: the press is the instruction (ui-surfaces rule 11).
# Accessible names may say "Press and hold to ...", so aria-label values are skipped.
BANNED_TEXT = re.compile(r"\b(?:Hold to\b|Keep holding|Tap again to\b)", re.I)
# Hand-rolled holds the shared one replaced.
BANNED_CODE = re.compile(r"\bap-hold\b|\bnv-hold\b|\bBDHHold\b|hub/hold\.js")
ARIA_LABEL = re.compile(r"""aria-label\s*=\s*("[^"]*"|'[^']*')""")


def ui_files():
    """Hub templates and scripts (tracked files when git is there), not tests or vendored code."""
    try:
        out = subprocess.run(["git", "ls-files", "*.html", "*.js"], cwd=ROOT, capture_output=True,
                             text=True, check=True).stdout.split()
        paths = [ROOT / p for p in out]
    except (OSError, subprocess.CalledProcessError):
        paths = [p for ext in ("*.html", "*.js") for p in ROOT.rglob(ext)]
    for path in paths:
        rel = path.relative_to(ROOT)
        if SKIP_DIRS & set(rel.parts[:-1]) or path.name.endswith(".min.js") or not path.is_file():
            continue
        yield rel.as_posix(), path.read_text(encoding="utf-8", errors="replace")


def _rgb(text):
    """'#rrggbb' or 'rgba(r,g,b,a)' -> ((r, g, b), alpha)."""
    text = text.strip()
    if text.startswith("#"):
        return tuple(int(text[i:i + 2], 16) for i in (1, 3, 5)), 1.0
    parts = [p.strip() for p in text[text.index("(") + 1:text.rindex(")")].split(",")]
    return tuple(int(p) for p in parts[:3]), float(parts[3]) if len(parts) > 3 else 1.0


def _luminance(rgb):
    def lin(c):
        c /= 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (lin(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a, b):
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def over(fill, alpha, bg):
    return tuple(alpha * f + (1 - alpha) * b for f, b in zip(fill, bg))


class SharedHoldStaticTests(SimpleTestCase):
    def test_sdk_hold_files_are_served_from_the_pinned_sdk(self):
        for name in ("sdk/bdh/hold.js", "sdk/bdh/hold.css"):
            with self.subTest(name=name):
                path = finders.find(name)
                self.assertTrue(path, f"{name} isn't found; is bdh-sdk >= 0.63 installed?")
                self.assertIn("bdh_sdk", Path(path).as_posix())

    def test_settings_danger_hold_keeps_contrast_on_its_cards(self):
        css = LAYOUT.read_text(encoding="utf-8")

        def prop(name):
            m = re.search(rf"{re.escape(name)}:\s*([^;]+);", css)
            self.assertTrue(m, f"{name} missing from {LAYOUT.name}")
            return _rgb(m.group(1))

        fg, _ = prop("--bdh-hold-danger-fg")
        fill, alpha = prop("--bdh-hold-danger-fill")
        for surface in ("--card", "--card2"):
            bg, _ = prop(surface)
            with self.subTest(surface=surface):
                self.assertGreaterEqual(round(contrast(fg, bg), 2), 4.5, "label over the card")
                self.assertGreaterEqual(round(contrast(fg, over(fill, alpha, bg)), 2), 4.5, "label over the full fill")


class HoldGuardTests(SimpleTestCase):
    def test_every_file_with_a_hold_has_a_browser_case(self):
        from . import test_holds_ui

        found = {rel for rel, text in ui_files() if "data-bdh-hold" in text}
        self.assertTrue(found, "no holds found; is the scan looking in the right place?")
        missing = sorted(found - set(HOLD_PAGES))
        self.assertEqual(missing, [], "add these to hub/tests/hold_pages.py with a case in test_holds_ui.py")
        self.assertEqual(sorted(set(HOLD_PAGES) - found), [], "HOLD_PAGES lists files with no hold")
        for name in set(HOLD_PAGES.values()):
            with self.subTest(case=name):
                self.assertTrue(hasattr(test_holds_ui.HoldCancelTests, f"case_{name}"))

    def test_no_hold_instructions_or_hand_rolled_holds(self):
        bad = []
        for rel, text in ui_files():
            visible = ARIA_LABEL.sub('aria-label=""', text)
            for n, line in enumerate(visible.splitlines(), 1):
                if BANNED_TEXT.search(line) or BANNED_CODE.search(line):
                    bad.append(f"{rel}:{n}: {line.strip()[:120]}")
        self.assertEqual(bad, [], "use the shared hold (data-bdh-hold) with no visible instruction")


class SharedHoldPageTests(TestCase):
    def test_every_page_loads_the_shared_hold(self):
        # base.html carries it, so a hold works on any hub page without a per-page include.
        staff = get_user_model().objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(staff)
        page = self.client.get(reverse("hub_settings_ha"))
        self.assertContains(page, "/static/sdk/bdh/hold.js")
        self.assertContains(page, "/static/sdk/bdh/hold.css")
