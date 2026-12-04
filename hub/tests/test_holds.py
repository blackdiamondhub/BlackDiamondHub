"""Hold buttons on hub pages: one component, the SDK's bdh/hold.js (#474).

The browser behaviour (slide-off and pointercancel cancel) is in
test_holds_ui.py; these checks need no browser.
"""
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles import finders
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

ROOT = Path(settings.BASE_DIR)
LAYOUT = ROOT / "hub_settings" / "templates" / "hub_settings" / "_layout.html"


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


class SharedHoldPageTests(TestCase):
    def test_every_page_loads_the_shared_hold(self):
        # base.html carries it, so a hold works on any hub page without a per-page include.
        staff = get_user_model().objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(staff)
        page = self.client.get(reverse("hub_settings_ha"))
        self.assertContains(page, "/static/sdk/bdh/hold.js")
        self.assertContains(page, "/static/sdk/bdh/hold.css")
