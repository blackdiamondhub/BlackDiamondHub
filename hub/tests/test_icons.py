"""Tile icons: white on the top gradient stop must reach 2:1 (``hub.icons``, used by ``hub_smoke``)."""
from pathlib import Path

from django.conf import settings
from django.contrib.staticfiles import finders
from django.test import SimpleTestCase

from hub.icons import contrast_problem, top_stop, white_contrast


def icon(top, bottom="#23794F"):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><defs><linearGradient id="g" x1="0" '
            f'y1="0" x2="0" y2="1"><stop offset="0" stop-color="{top}"/><stop offset="1" stop-color="{bottom}"/>'
            f'</linearGradient></defs><rect width="64" height="64" rx="14" fill="url(#g)"/></svg>')


class IconContrastTests(SimpleTestCase):
    def test_the_approved_icons_pass(self):
        for top in ("#E6AC3A", "#5CC98A"):  # Sun Peaks Events, Announcements (#482)
            self.assertEqual(contrast_problem(icon(top)), "", top)
            self.assertGreaterEqual(white_contrast(top_stop(icon(top))), 2.0)

    def test_a_washed_out_top_stop_fails(self):
        self.assertIn("needs 2:1", contrast_problem(icon("#F5D27A")))
        self.assertIn("#ffffff", contrast_problem(icon("#fff")))

    def test_styles_and_rgb(self):
        svg = icon("#000").replace('stop-color="#000"', 'style="stop-color: rgb(250, 240, 200)"')
        self.assertTrue(contrast_problem(svg))

    def test_no_gradient_is_not_checked(self):
        self.assertEqual(contrast_problem('<svg><rect fill="#fff"/></svg>'), "")
        self.assertEqual(contrast_problem(""), "")

    def test_every_installed_tile_icon_passes(self):
        for spec in settings.HUB_PLUGINS:
            for tile in spec.tiles:
                found = finders.find(tile.icon) if tile.icon else None
                if found and str(found).lower().endswith(".svg"):
                    svg = Path(found).read_text(encoding="utf-8", errors="replace")
                    self.assertEqual(contrast_problem(svg), "", f"{spec.id}: {tile.icon}")
