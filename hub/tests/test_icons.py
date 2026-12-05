"""Tile icons: white on the top gradient stop must reach 2:1 (``hub.icons``, used by ``hub_smoke``)."""
from pathlib import Path

from django.conf import settings
from django.contrib.staticfiles import finders
from django.test import SimpleTestCase

from bdh_sdk import PluginSpec, Tile
from hub.icons import UnsupportedColor, contrast_problem, parse_color, spec_icon_problems, top_stop, white_contrast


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
        svg = icon("#000").replace('stop-color="#000"', 'style="stop-opacity:1;stop-color:#E6AC3A"')
        self.assertEqual(contrast_problem(svg), "")

    def test_colour_syntax(self):
        for text, rgb in (("#fff", (255, 255, 255)), ("#FFFA", (255, 255, 255)), ("#e6ac3a", (230, 172, 58)),
                          ("#E6AC3AFF", (230, 172, 58)), ("rgb(100%,100%,100%)", (255, 255, 255)),
                          ("rgb(100% 100% 100%)", (255, 255, 255)), ("rgba(230, 172, 58, 0.5)", (230, 172, 58)),
                          ("rgb(230 172 58 / 50%)", (230, 172, 58)), ("rgb(300, -5, 50%)", (255, 0, 128))):
            self.assertEqual(parse_color(text), rgb, text)
        # Percent white is white (1:1), never scored as near-black.
        self.assertAlmostEqual(white_contrast(parse_color("rgb(100%,100%,100%)")), 1.0)
        self.assertIn("needs 2:1", contrast_problem(icon("rgb(100%,100%,100%)")))
        for bad in ("white", "currentColor", "var(--x)", "#ab", "#abcde", "rgb(1,2)", "hsl(0, 0%, 100%)", ""):
            with self.assertRaises(UnsupportedColor, msg=bad):
                parse_color(bad)
            if bad:
                self.assertIn("unsupported", contrast_problem(icon(bad)), bad)

    def test_no_gradient_is_not_checked(self):
        self.assertEqual(contrast_problem('<svg><rect fill="#fff"/></svg>'), "")
        self.assertEqual(contrast_problem(""), "")

    def test_an_unreadable_top_stop_is_unsupported_not_passed(self):
        # Reviewer: a white top stop set through a class passed as "no gradient". A gradient whose
        # top colour can't be read is reported; only an icon with no gradient at all is skipped.
        by_class = ('<svg><style>.w{stop-color:#fff}</style><defs><linearGradient id="g">'
                    '<stop class="w" offset="0"/><stop offset="1" stop-color="#23794F"/></linearGradient></defs>'
                    '<rect width="64" height="64" fill="url(#g)"/></svg>')
        no_stops = '<svg><defs><linearGradient id="g" href="#base"></linearGradient></defs></svg>'
        for svg in (by_class, no_stops):
            self.assertIn("can't be determined", contrast_problem(svg))
            self.assertIsNone(top_stop(svg))
        self.assertIn("unsupported", contrast_problem(icon("inherit")))
        self.assertEqual(contrast_problem(icon("#E6AC3A")), "")

    def test_a_gradient_without_its_own_stops_is_unsupported_closed_or_self_closing(self):
        # Reviewer: only the closed form was found, so <linearGradient href="..."/> read as
        # "no gradient" and passed. Every element form without stops of its own is reported.
        refs = ("", ' href="external.svg#base"', ' href="#base"', ' xlink:href="#base"',
                ' xlink:href="external.svg#base"')
        forms = {"closed": '<linearGradient id="g"{ref}></linearGradient>',
                 "closed, whitespace": '<linearGradient id="g"{ref}>\n  </linearGradient>',
                 "self-closing": '<linearGradient id="g"{ref} />',
                 "self-closing, no space": '<linearGradient id="g"{ref}/>',
                 "self-closing, upper case": '<LINEARGRADIENT id="g"{ref}/>'}
        for label, form in forms.items():
            for ref in refs:
                svg = ('<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">'
                       f'<defs>{form.format(ref=ref)}</defs><rect width="64" height="64" fill="url(#g)"/></svg>')
                with self.subTest(form=label, ref=ref):
                    self.assertIn("can't be determined", contrast_problem(svg))
                    self.assertIsNone(top_stop(svg))

    def test_a_gradient_with_its_own_stops_is_read_with_or_without_href(self):
        # Stops written on the element win over a referenced gradient's, so they are what's checked.
        for ref in ("", ' href="#base"', ' xlink:href="#base"'):
            for top, ok in (("#fff", False), ("#23794F", True)):
                svg = (f'<svg><defs><linearGradient id="g"{ref}><stop offset="0" stop-color="{top}"/>'
                       '<stop offset="1" stop-color="#000"/></linearGradient></defs></svg>')
                with self.subTest(ref=ref, top=top):
                    self.assertEqual(contrast_problem(svg) == "", ok, contrast_problem(svg))

    def test_tile_less_apps_conventional_icon_is_checked(self):
        # Announcements and Sun Peaks Events have no tiles; the catalog still draws hub/icon.svg.
        light, good = Path(self.tmp("light.svg", icon("#F5D27A"))), Path(self.tmp("good.svg", icon("#E6AC3A")))
        spec = PluginSpec(id="events", app="events")
        found = {"events/hub/icon.svg": light}
        self.assertEqual(len(spec_icon_problems(spec, found.get)), 1)
        self.assertIn("events: icon 'events/hub/icon.svg'", spec_icon_problems(spec, found.get)[0])
        self.assertEqual(spec_icon_problems(spec, {"events/hub/icon.svg": good}.get), [])
        self.assertEqual(spec_icon_problems(spec, {}.get), [])  # no icon at all: nothing to check

    def test_tile_icons_are_found_and_checked_once(self):
        light = Path(self.tmp("light.svg", icon("#F5D27A")))
        tile = Tile(title="T", url_name="hub_settings_location", icon="events/hub/icon.svg", section="more")
        spec = PluginSpec(id="events", app="events", tiles=(tile,))
        self.assertEqual(len(spec_icon_problems(spec, {"events/hub/icon.svg": light}.get)), 1)  # not twice
        self.assertIn("not found", spec_icon_problems(spec, {}.get)[0])

    def tmp(self, name, text):
        import tempfile

        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: [p.unlink() for p in d.iterdir()] and None)
        (d / name).write_text(text, encoding="utf-8")
        return d / name

    def test_every_installed_tile_icon_passes(self):
        for spec in settings.HUB_PLUGINS:
            self.assertEqual(spec_icon_problems(spec, finders.find), [], spec.id)
