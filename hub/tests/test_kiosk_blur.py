"""No live blur on the BDH Display kiosk (#473).

Every ``backdrop-filter`` halves the kiosk's frame rate (glass tiles idled at
~25 fps), so pages for the kiosk carry ``<html class="bdh-kiosk">`` from the
server (the kiosk's user agent says ``BDHDisplay/<version>``) and base.html
turns every backdrop-filter off under it, including the ``::backdrop`` of open
dialogs. These tests walk the hub's frosted surfaces in a real browser, in
every home theme, and fail if any element or pseudo-element still has one.
Error and other standalone pages don't extend base.html, so they get no
marker; they are scanned as the kiosk sees them instead. Phones and browsers
keep the blur.
"""
import json
import logging
import re
from unittest import mock

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, SuspiciousOperation
from django.test import TestCase, override_settings, tag
from django.urls import path, reverse
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from BlackDiamondHub import views as hub_views
from BlackDiamondHub.urls import urlpatterns as hub_urlpatterns
from display.views import kiosk_tint
from hub import feedback as hub_feedback
from hub_settings import store
from hub_settings.models import AppSetting
from tests.selenium_helpers import SeleniumTestCase, click_until, login_via_browser, wait_for_paint

KIOSK_UA = ("Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/134.0.0.0 Safari/537.36 BDHDisplay/1.17")
THEMES = ("solid", "crystal", "clear", "frosted", "dark")

# Every element, ::before/::after, and the ::backdrop of anything in the top
# layer (an open modal dialog, a fullscreen element, an open popover) with a
# backdrop-filter, as "tag#id.class::pseudo filter".
BLURRED = """
    const topLayer = el => { try { return el.matches(':modal, :fullscreen, :popover-open'); }
                             catch (e) { return el.matches('dialog[open]'); } };
    const out = [];
    for (const el of document.querySelectorAll('*')) {
        const pseudos = [null, '::before', '::after'];
        if (topLayer(el)) pseudos.push('::backdrop');
        for (const pseudo of pseudos) {
            const s = getComputedStyle(el, pseudo);
            for (const v of [s.backdropFilter, s.webkitBackdropFilter]) {
                if (v && v !== 'none') {
                    out.push(el.tagName.toLowerCase() + (el.id ? '#' + el.id : '')
                             + (typeof el.className === 'string' && el.className
                                ? '.' + el.className.trim().split(/\\s+/).join('.') : '')
                             + (pseudo || '') + ' ' + v);
                    break;
                }
            }
        }
    }
    return out;
"""

# A modal dialog whose ::backdrop blurs, as a page could add one.
BLURRED_DIALOG = """
    const s = document.createElement('style');
    s.textContent = '#blurry-dialog::backdrop { backdrop-filter: blur(4px); }';
    document.head.appendChild(s);
    const d = document.createElement('dialog');
    d.id = 'blurry-dialog'; d.textContent = 'Blurred backdrop';
    document.body.appendChild(d);
    d.showModal();
    return d.open;
"""


def raise_error(request, code):
    raise {400: SuspiciousOperation, 403: PermissionDenied}.get(code, RuntimeError)("kiosk blur test")


# The hub's URLs plus views that fail with each error status.
urlpatterns = [path("kiosk-blur-error/<int:code>/", raise_error)] + hub_urlpatterns


def set_theme(tiles, dim=None):
    AppSetting.objects.update_or_create(app_id="display", key="home_bg", defaults={"value": "art"})
    AppSetting.objects.update_or_create(app_id="display", key="home_tiles", defaults={"value": tiles})
    if dim is not None:
        AppSetting.objects.update_or_create(app_id="display", key="home_dim", defaults={"value": dim})


RGBA = re.compile(r"rgba?\([^)]*\)|color\(srgb[^)]*\)")


def parse_color(css):
    """(r, g, b, a) from a computed ``rgb()``, ``rgba()`` or ``color(srgb ...)``."""
    parts = [float(x) for x in re.findall(r"[\d.]+", css)]
    if css.startswith("color("):
        parts = [x * 255 for x in parts[:3]] + parts[3:]
    return (parts + [1.0])[:4]


def blend(under, over):
    """``over`` (r, g, b, a) composited on the opaque ``under`` (r, g, b)."""
    return [u * (1 - over[3]) + o * over[3] for u, o in zip(under, over[:3])]


def layer_fills(layer):
    """A layer's paint, bottom first: a gradient's most see-through stop,
    the background colour, then full-cover inset shadows."""
    stops = [parse_color(x) for x in layer["stops"]]
    return ([min(stops, key=lambda c: c[3])] if stops else []) + [parse_color(x) for x in layer["colors"]]


def composite(under, layers, top=None):
    """The colour at one pixel: ``layers`` (outermost first) painted on the
    opaque ``under``, then ``top`` (a text or ring colour) on the innermost.
    Each layer is a group with its own opacity, as in CSS: the group's
    paint and everything inside it are blended onto what lies under it."""
    if not layers:
        return blend(under, top) if top is not None else list(under)
    layer, inner = layers[0], layers[1:]
    painted = list(under)
    for c in layer_fills(layer):
        painted = blend(painted, c)
    group = composite(painted, inner, top)
    o = layer.get("opacity", 1.0)
    return [u * (1 - o) + g * o for u, g in zip(under, group)]


def contrast(a, b):
    la, lb = srgb_luminance(a), srgb_luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def _tile(plugin, title, size, subtitle=""):
    return {"kind": "app", "id": plugin, "plugin": plugin, "title": title, "subtitle": subtitle,
            "url": "/", "icon": "", "size": size}


# The home page fixture: a tile for each kind of status text.
HOME_TILES = [("main", "In the home", [
    _tile("calendar", "Calendar", "l"),      # rows on chips, one dimmed, and a count
    _tile("speakers", "Speakers", "l"),      # rows on chips and "1 playing"
    _tile("doors", "Doors", "m"),            # the first row (no chip) and a "+1" badge
    _tile("weather", "Weather", "l"),        # readings: big, sub and minis on chips
    _tile("heat", "Heat", "m"),              # an "on" subtitle in the accent
    _tile("notes", "Notes", "m", "Two new"),  # a plain subtitle on the tint
    _tile("smoke", "Smoke", "m"),            # a warning subtitle
    _tile("pets", "Pets", "m"),              # a stale (faded) subtitle
    _tile("garage", "Garage", "l"),          # stale rows
    _tile("gate", "Gate", "m"),              # stale rows, the first one title-only
    _tile("snow", "Snow", "l"),              # stale readings
    _tile("appl", "Appliances", "m"),        # the hub's "Checking…" line (an invalidated status)
    {"kind": "lodge", "id": "lodge", "size": "l"},  # the lodge card, stale, with an alert
]), ("more", "More", [_tile("music", "Music", "m", "Idle")])]
LODGE_CARD = {"title": "Black Diamond Lodge", "detail": "Hot tub 39°", "level": "warn", "url": "/", "stale": True,
              "alerts": ["Propane low"], "readings": [{"value": "-3", "unit": "C", "label": "Deck"},
                                                    {"value": "41", "unit": "%", "label": "Humidity"}]}
HOME_DATA = {
    "refreshing": False, "grouped": True,
    "shortcuts": [{"plugin": "lights", "app": "Lights", "id": "on", "title": "Lights on", "icon": "fas fa-bolt",
                   "order": 0, "pinned": False}],
    "status": {
        "calendar": {"level": "on", "text": "3 today", "actions": [], "rows": [
            {"id": "a", "title": "Ski lesson", "detail": "9:00 – 11:00 · Sundance", "actions": []},
            {"id": "b", "title": "Dinner at the lodge", "detail": "6:30 pm", "actions": []},
            {"id": "c", "title": "Hot tub service", "detail": "Done", "dimmed": True, "actions": []}]},
        "speakers": {"level": "on", "text": "1 playing", "actions": [], "rows": [
            {"id": "k", "title": "Kitchen", "detail": "Playing · Bon Iver", "actions": []},
            {"id": "l", "title": "Living room", "detail": "Paused", "dimmed": True, "actions": []}]},
        "doors": {"level": "off", "text": "2 locked", "actions": [], "rows": [
            {"id": "f", "title": "Front door", "detail": "Locked", "actions": []},
            {"id": "g", "title": "Garage", "detail": "Locked", "actions": []}]},
        "weather": {"level": "off", "text": "Snow", "readings": [
            {"value": "-5", "unit": "C", "label": "Summit"}, {"value": "2", "unit": "C", "label": "Village"},
            {"value": "0", "unit": "C", "label": "Mid"}]},
        "heat": {"level": "on", "text": "Heating to 21°"},
        "smoke": {"level": "warn", "text": "Low battery"},
        "pets": {"level": "off", "text": "Fed at 7:00", "stale": True},
        "garage": {"level": "off", "text": "1 open", "stale": True, "actions": [], "rows": [
            {"id": "d1", "title": "Bay 1", "detail": "Open", "actions": []},
            {"id": "d2", "title": "Bay 2", "detail": "Closed", "actions": []}]},
        "gate": {"level": "off", "text": "Shut", "stale": True, "actions": [], "rows": [
            {"id": "g1", "title": "Driveway gate", "actions": []}]},
        "snow": {"level": "off", "text": "Fresh", "stale": True, "readings": [
            {"value": "12", "unit": "cm", "label": "Overnight"}, {"value": "180", "unit": "cm", "label": "Base"}]},
        "appl": {"level": "info", "text": "Checking\u2026", "checking": True, "stale": False},
    },
}

# One element's paint as a layer: gradient stops, background colour, inset
# shadows that cover the whole box, and its opacity.
LAYER_JS = """
    const layerOf = n => {
        const s = getComputedStyle(n), colors = [];
        const img = s.backgroundImage;
        const stops = img.includes('gradient')
            ? (img.match(/rgba?\\([^)]*\\)|color\\(srgb[^)]*\\)/g) || []) : [];
        colors.push(s.backgroundColor);
        for (const m of s.boxShadow.matchAll(/(rgba?\\([^)]*\\)|color\\(srgb[^)]*\\))([^,]*)/g)) {
            const px = (m[2].match(/-?[\\d.]+px/g) || []).map(parseFloat);
            if (m[2].includes('inset') && (px[3] || 0) >= 100) colors.push(m[1]);
        }
        return {stops: stops, colors: colors, opacity: parseFloat(s.opacity)};
    };
    // The tile's ancestors below <body>, outermost first (the picture and
    // the dim are the control under them).
    const outerOf = tile => {
        const out = [];
        for (let n = tile.parentElement; n && n !== document.body && n !== document.documentElement; n = n.parentElement)
            out.unshift(layerOf(n));
        return out;
    };
"""

# A focused tile's ring, drawn by its cell (the lodge card's cell clips, so
# its ring is on the cell): the outline, the outer box-shadows (colour,
# spread), the layers under them, and any ancestor that would clip the ring
# (an overflow box that doesn't contain the cell plus the ring).
RING = LAYER_JS + """
    const cell = arguments[0].closest('.hub-cell'), s = getComputedStyle(cell);
    const shadows = [];
    for (const m of s.boxShadow.matchAll(/(rgba?\\([^)]*\\)|color\\(srgb[^)]*\\))([^,]*)/g)) {
        if (m[2].includes('inset')) continue;
        const px = (m[2].match(/-?[\\d.]+px/g) || []).map(parseFloat);
        if (!px[0] && !px[1] && !px[2] && px[3] > 0) shadows.push({color: m[1], spread: px[3]});
    }
    const reach = Math.max(0, ...shadows.map(x => x.spread),
        s.outlineStyle !== 'none' ? parseFloat(s.outlineOffset) + parseFloat(s.outlineWidth) : 0);
    const r = cell.getBoundingClientRect(), clipped = [];
    for (let n = cell.parentElement; n && n !== document.documentElement; n = n.parentElement) {
        const c = getComputedStyle(n);
        if (c.overflowX === 'visible' && c.overflowY === 'visible') continue;
        const b = n.getBoundingClientRect();
        // Only hidden/clip axes cut the ring (a scrolling axis scrolls it into
        // view), and only around a cell that is itself inside the box.
        const cuts = v => v === 'hidden' || v === 'clip';
        const inX = r.left >= b.left && r.right <= b.right, inY = r.top >= b.top && r.bottom <= b.bottom;
        if ((cuts(c.overflowX) && inX && inY && (r.left - reach < b.left || r.right + reach > b.right))
            || (cuts(c.overflowY) && inX && inY && (r.top - reach < b.top || r.bottom + reach > b.bottom)))
            clipped.push(n.className || n.tagName);
    }
    return {outline: s.outlineStyle === 'none' ? null : {color: s.outlineColor, width: parseFloat(s.outlineWidth)},
            shadows: shadows, opacity: parseFloat(s.opacity), outer: outerOf(cell), reach: reach, clipped: clipped};
"""

# Each visible text in a tile: its colour and the layers under it, from the
# tile's container down to the text. Elements hidden by display:none, zero
# size or opacity 0 (tiles fading out) are skipped.
TEXT_LAYERS = LAYER_JS + """
    const tile = arguments[0], out = [], outer = outerOf(tile);
    const walker = document.createTreeWalker(tile, NodeFilter.SHOW_TEXT);
    const seen = new Set();
    while (walker.nextNode()) {
        const node = walker.currentNode, el = node.parentElement;
        if (!node.textContent.trim() || seen.has(el)) continue;
        seen.add(el);
        if (!el.getClientRects().length || el.closest('[aria-hidden="true"]')) continue;
        const chain = [];
        for (let n = el; n; n = n.parentElement) { chain.unshift(n); if (n === tile) break; }
        const layers = outer.concat(chain.map(layerOf));
        if (layers.some(l => l.opacity === 0)) continue;   // faded out (removed tiles)
        out.push({text: node.textContent.trim().slice(0, 40), cls: el.className,
                  color: getComputedStyle(el).color, layers: layers});
    }
    return out;
"""


def srgb_luminance(rgb):
    lin = [(c / 255) / 12.92 if c / 255 <= 0.04045 else ((c / 255 + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


class KioskTintTest(TestCase):
    """The kiosk tint keeps tile text readable over the brightest possible picture."""

    TEXT = (0xc3, 0xd0, 0xe0)  # --mut, the lightest-weight text on glass tiles

    def contrast_over_white(self, dim, alpha, tint=(12, 18, 30)):
        # A pure white picture under the home dim, then the tint layer, blended in sRGB as browsers do.
        under = 255 * (1 - dim / 100)
        bg = [under * (1 - alpha) + c * alpha for c in tint]
        return (srgb_luminance(self.TEXT) + 0.05) / (srgb_luminance(bg) + 0.05)

    def test_every_dim_reaches_4_5_to_1_over_white(self):
        for dim in range(0, 81):
            k = kiosk_tint(dim)
            light, dark, dark_tiles, nav = (float(k[x]) for x in ("light", "dark", "dark_tiles", "nav"))
            a = max(0.48, 1 - 0.286 / (1 - dim / 100))
            self.assertGreaterEqual(light, a - 1e-9, dim)          # rounded up, never down
            self.assertLess(light - a, 0.01 + 1e-9, dim)
            self.assertAlmostEqual(dark, min(light + 0.06, 0.80), places=6, msg=dim)
            self.assertAlmostEqual(dark_tiles, max(0.72, light), places=6, msg=dim)
            self.assertAlmostEqual(nav, max(0.72, light), places=6, msg=dim)
            self.assertGreaterEqual(self.contrast_over_white(dim, light), 4.5, dim)
            self.assertGreaterEqual(self.contrast_over_white(dim, dark_tiles, (16, 24, 38)), 4.5, dim)
            self.assertGreaterEqual(self.contrast_over_white(dim, nav, (13, 20, 32)), 4.5, dim)

    def test_known_points_and_bad_input(self):
        self.assertEqual(kiosk_tint(0), {"light": "0.72", "dark": "0.78", "dark_tiles": "0.72", "nav": "0.72"})
        self.assertEqual(kiosk_tint(45), {"light": "0.48", "dark": "0.54", "dark_tiles": "0.72", "nav": "0.72"})
        self.assertEqual(kiosk_tint(80)["light"], "0.48")
        self.assertEqual(kiosk_tint("x"), kiosk_tint(45))
        self.assertEqual(kiosk_tint(None), kiosk_tint(45))
        self.assertEqual(kiosk_tint(200), kiosk_tint(80))

    def test_home_renders_the_tint_for_its_dim(self):
        # On the server, so the kiosk's first paint already has it.
        set_theme("clear", dim=20)
        with mock.patch.object(store, "TTL", 0):
            page = self.client.get("/", HTTP_USER_AGENT=KIOSK_UA)
        self.assertContains(page, "rgba(12, 18, 30, 0.71), rgba(12, 18, 30, 0.65)")
        self.assertContains(page, "rgba(13, 20, 32, 0.72) !important")


class KioskMarkerTest(TestCase):
    """The marker is in the HTML itself, so the first painted frame is already flat."""

    def setUp(self):
        self.staff = User.objects.create_user("stefan", password="pw", is_staff=True, is_superuser=True)

    def pages(self):
        yield "/"
        yield reverse("login")
        self.client.force_login(self.staff)
        yield reverse("display_settings")

    def test_kiosk_pages_are_marked(self):
        for path in self.pages():
            page = self.client.get(path, HTTP_USER_AGENT=KIOSK_UA)
            self.assertContains(page, '<html lang="en" class="bdh-kiosk">', msg_prefix=path)

    def test_other_browsers_are_not(self):
        for path in self.pages():
            page = self.client.get(path, HTTP_USER_AGENT=KIOSK_UA.replace(" BDHDisplay/1.17", ""))
            self.assertContains(page, '<html lang="en">', msg_prefix=path)

    def test_settings_explains_the_tint(self):
        self.client.force_login(self.staff)
        page = self.client.get(reverse("display_settings"))
        self.assertContains(page, "On the wall display, tiles are tinted instead of blurred")


@tag("selenium")
class KioskNoBlurTest(SeleniumTestCase):
    """The kiosk (by its user agent): no element on any page has a backdrop-filter."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.browser.execute_cdp_cmd("Emulation.setUserAgentOverride", {"userAgent": KIOSK_UA})

    def setUp(self):
        super().setUp()
        User.objects.create_user("stefan", password="testpassword", is_staff=True, is_superuser=True)

    def blurred(self):
        return self.browser.execute_script(BLURRED)

    def open(self, path):
        self.browser.get(self.live_server_url + path)
        wait_for_paint(self.browser)
        self.assertTrue(self.browser.execute_script(
            "return document.documentElement.classList.contains('bdh-kiosk')"), path)

    def test_home_in_every_theme(self):
        for tiles in THEMES:
            set_theme(tiles)
            self.open("/")
            self.assertTrue(self.browser.find_elements(By.CSS_SELECTOR, f"body.tiles-{tiles}"), tiles)
            self.assertEqual(self.blurred(), [], tiles)

    def with_home_fixture(self):
        """Tiles with every kind of text a status can put on them (rows on
        chips, a count, a badge, readings on minis, an "on" subtitle) and a
        quick-action group, so none of them can silently go missing."""
        patcher = mock.patch.object(hub_views, "tiles_for_mode", lambda mode, **kw: json.loads(json.dumps(HOME_TILES)))
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch("hub.status.home_data", lambda mode, timeout=None: json.loads(json.dumps(HOME_DATA)))
        patcher.start()
        self.addCleanup(patcher.stop)
        for target in (hub_views, "hub.status"):
            patcher = (mock.patch.object(target, "lodge_card", lambda mode, **kw: dict(LODGE_CARD))
                       if not isinstance(target, str) else
                       mock.patch(target + ".lodge_card", lambda mode, **kw: dict(LODGE_CARD)))
            patcher.start()
            self.addCleanup(patcher.stop)
    def test_home_tiles_are_tinted_and_keep_their_shadows(self):
        self.with_home_fixture()
        for dim in (0, 45):
            k = kiosk_tint(dim)
            glass = f"rgba(12, 18, 30, {float(k['dark'])})"
            expect = {"crystal": glass, "clear": glass, "frosted": glass,
                      "dark": f"rgba(16, 24, 38, {float(k['dark_tiles'])})"}
            for tiles, tint in expect.items():
                set_theme(tiles, dim)
                self.open("/")
                for sel in (".hub-cell:not(.hub-lodge)", ".hub-quick-btn", ".hub-nav"):
                    found = self.browser.execute_script(
                        "const e = document.querySelector(arguments[0]); if (!e) return null;"
                        "const s = getComputedStyle(e); return [s.backgroundImage + ' ' + s.backgroundColor, s.boxShadow];",
                        sel)
                    self.assertIsNotNone(found, f"{sel} isn't on the page ({tiles}, dim {dim})")
                    bg, shadow = found
                    self.assertIn(tint, bg, (dim, tiles, sel))
                    self.assertIn("rgba(0, 0, 0, 0.25) 0px 8px 24px", shadow, (dim, tiles, sel))
                navbar = self.browser.execute_script(
                    "return getComputedStyle(document.querySelector('.navbar.bg-dark')).backgroundColor")
                want = "0.85" if tiles == "dark" else str(float(k["nav"]))
                self.assertEqual(navbar, f"rgba(13, 20, 32, {want})", (dim, tiles))

    def worst_contrast(self, tile, dim):
        """The lowest contrast of any visible text in the tile over a pure
        white picture under the home dim (the white control), as
        (ratio, text, class, ...). The glyph and the pixel beside it are both
        composited from the control up through every layer from the tile's
        container to the text (background colours, a gradient's most
        see-through stop, full-cover inset shadows), each layer's opacity
        included, so a faded (stale) text is measured as it is seen."""
        worst = None
        texts = self.browser.execute_script(TEXT_LAYERS, tile)
        self.assertTrue(texts, "no text in the tile")
        for item in texts:
            under = [255 * (1 - dim / 100)] * 3
            bg = composite(under, item["layers"])
            fg = composite(under, item["layers"], parse_color(item["color"]))
            ratio = contrast(fg, bg)
            if worst is None or ratio < worst[0]:
                worst = (round(ratio, 2), item["text"], item["cls"], [round(x) for x in bg],
                         [round(x) for x in fg], item["color"],
                         [(layer["stops"] + layer["colors"], layer["opacity"]) for layer in item["layers"]])
        return worst

    def ring_bands(self, ring, picture):
        """The focus ring as bands outward from the tile edge, each
        (width, colour), then the picture beside it, over an even ``picture``
        grey under the home dim. An outline is one band with the picture on
        both sides; box-shadow rings stack, the first listed on top."""
        under = composite([picture] * 3, ring["outer"])
        if ring["outline"]:
            c = parse_color(ring["outline"]["color"])
            return [(ring["outline"]["width"], blend(under, c[:3] + [c[3] * ring["opacity"]]))], under
        shadows = sorted(ring["shadows"], key=lambda x: x["spread"])
        bands, inner = [], 0
        for i, sh in enumerate(shadows):
            px = list(under)
            for over in reversed(shadows[i:]):   # everything at least this wide, bottom first
                c = parse_color(over["color"])
                px = blend(px, c[:3] + [c[3] * ring["opacity"]])
            bands.append((sh["spread"] - inner, px))
            inner = sh["spread"]
        return bands, under

    def assert_ring_visible(self, tile, dim, where):
        """The focus ring sits outside the tile, over the picture. Over the
        brightest (white) and darkest (black) picture under the home dim, a
        band at least 2 px wide must reach 3:1 against the band (or picture)
        just outside it, and nothing may clip the ring."""
        ring = self.browser.execute_script(RING, tile)
        self.assertTrue(ring["outline"] or ring["shadows"], where + ("no focus ring",))
        self.assertEqual(ring["clipped"], [], where + ("ring clipped", ring["reach"]))
        for name, picture in (("white", 255 * (1 - dim / 100)), ("black", 0)):
            bands, beside = self.ring_bands(ring, picture)
            best = 0
            for i, (width, px) in enumerate(bands):
                outside = bands[i + 1][1] if i + 1 < len(bands) else beside
                if width >= 2:
                    best = max(best, contrast(px, outside))
            self.assertGreaterEqual(best, 3, where + ("ring over " + name, round(best, 2),
                                                      ring["outline"] or ring["shadows"]))

    def park_pointer(self):
        # The pointer stays where the last page left it: park it on the navbar.
        ActionChains(self.browser).move_to_element(self.browser.find_element(By.CSS_SELECTOR, ".navbar")).perform()

    def test_text_on_tiles_and_chips_reaches_4_5_to_1(self):
        """Over a white picture, every text in a glass tile (on the tint, on a
        row or reading chip, accent text) by day and night, at rest, touched
        and focused; focus also draws a ring outside the tile."""
        self.with_home_fixture()
        for dim in (0, 20, 30, 45, 80):
            for tiles in ("crystal", "clear", "frosted", "dark"):
                set_theme(tiles, dim)
                self.open("/")
                self.park_pointer()
                missing = self.browser.execute_script(
                    "return ['.hub-row', '.hub-rows-count', '.hub-rows-badge', '.hub-wx-mini div',"
                    " '.hub-tile-sub.lvl-on', '.hub-tile-sub.lvl-warn', '.hub-tile-sub.is-stale', '.hub-tile-sub.is-checking',"
                    " '.hub-rows.is-stale .hub-row', '.hub-wx-in.is-stale .hub-wx-mini div']"
                    ".filter(s => !document.querySelector('a.hub-tile ' + s))"
                    ".concat(['a.hub-card.is-stale .hub-card-alerts'].filter(s => !document.querySelector(s)))")
                self.assertEqual(missing, [], "fixture text missing")
                cells = self.browser.find_elements(By.CSS_SELECTOR, "a.hub-tile, a.hub-card")
                for night in (False, True):
                    self.browser.execute_script("document.body.classList.toggle('theme-night', arguments[0])", night)
                    for tile in cells:
                        where = (tiles, dim, "night" if night else "day", tile.get_attribute("data-plugin") or "lodge")
                        self.check_tile_states(tile, dim, where)

    def check_tile_states(self, tile, dim, where):
        """Rest, focus (text and ring) and touch, each its own subtest so one
        run lists every failure; focus and touch are checked at dims 0 and 45."""
        rest = self.worst_contrast(tile, dim)
        with self.subTest(where=where, state="rest"):
            self.assertGreaterEqual(rest[0], 4.5, where + ("rest",) + rest)
        if dim not in (0, 45):
            return
        self.browser.execute_script("arguments[0].focus()", tile)
        try:
            self.assertTrue(self.browser.execute_script(
                "return arguments[0].matches(':focus-visible')", tile), where)
            with self.subTest(where=where, state="focus ring"):
                self.assert_ring_visible(tile, dim, where)
            focused = self.worst_contrast(tile, dim)
            with self.subTest(where=where, state="focus"):
                self.assertGreaterEqual(focused[0], max(4.5, rest[0] - 0.01), where + ("focus",) + focused)
        finally:
            self.browser.execute_script("arguments[0].blur()", tile)
        ActionChains(self.browser).move_to_element(tile).perform()
        try:
            self.assertTrue(self.browser.execute_script("return arguments[0].matches(':hover')", tile), where)
            hovered = self.worst_contrast(tile, dim)
            with self.subTest(where=where, state="hover"):
                self.assertGreaterEqual(hovered[0], max(4.5, rest[0] - 0.01), where + ("hover",) + hovered)
        finally:
            self.park_pointer()

    def test_accent_text_is_lighter_but_borders_and_controls_keep_the_accent(self):
        self.with_home_fixture()
        set_theme("clear", 45)
        self.open("/")
        for night, text, acc in ((False, "rgb(181, 221, 255)", "rgb(91, 164, 230)"),
                                 (True, "rgb(255, 211, 163)", "rgb(242, 166, 90)")):
            self.browser.execute_script("document.body.classList.toggle('theme-night', arguments[0])", night)
            got = self.browser.execute_script(
                "const c = s => getComputedStyle(document.querySelector(s));"
                "return [c('a.hub-tile .hub-rows-count').color, c('a.hub-tile .hub-tile-sub.lvl-on').color,"
                " c('a.hub-tile .hub-rows-badge').color, c('a.hub-tile.has-rows').borderTopColor,"
                " c('.hub-quick-btn i').color]")
            self.assertEqual(got, [text, text, text, acc, acc], night)
            warn = self.browser.execute_script(
                "const c = s => getComputedStyle(document.querySelector(s));"
                "return [c('a.hub-tile .hub-tile-sub.lvl-warn').color, c('.hub-card-alerts').color,"
                " c('a.hub-card.lvl-warn').borderTopColor]")
            self.assertEqual(warn, ["rgb(255, 214, 102)", "rgb(255, 214, 102)", "rgb(240, 180, 41)"], night)

    STALE = """
        const out = [];
        for (const box of document.querySelectorAll('.is-stale')) {
            if (!box.getClientRects().length) continue;
            let o = 1;
            for (let n = box; n; n = n.parentElement) o *= parseFloat(getComputedStyle(n).opacity);
            const marks = [...box.querySelectorAll('.hub-stale[role="img"]')].filter(m => m.getClientRects().length);
            const m = marks[0], svg = m && m.querySelector('svg');
            const italic = [...box.querySelectorAll('*')].concat([box])
                .some(n => getComputedStyle(n).fontStyle !== 'normal');
            out.push({box: box.className, opacity: o, label: m ? m.getAttribute('aria-label') : null,
                      size: svg ? svg.getBoundingClientRect().width : 0,
                      glyph: m ? getComputedStyle(m).color : null, mut: getComputedStyle(box).getPropertyValue('--mut').trim(),
                      text: box.textContent, italic: italic});
        }
        return out;
    """

    def check_stale(self, size):
        found = self.browser.execute_script(self.STALE)
        kinds = {re.search(r"hub-(tile-sub|rows|wx-in|card)\b", f["box"]).group(1) for f in found}
        self.assertEqual(kinds, {"tile-sub", "rows", "wx-in", "card"}, found)
        for f in found:
            self.assertEqual(f["opacity"], 1, f)
            self.assertEqual(f["label"], "Not updated recently", f)
            self.assertEqual(f["size"], size, f)
            self.assertFalse(f["italic"], f)
            if "hub-wx-in" in f["box"] or "hub-card" in f["box"]:
                self.assertIn("· Not updating", f["text"], f)

    # Per visible tile with a stale or warning status: the glyphs a person
    # can actually see (a box, not display:none or hidden), and every warning
    # subtitle, shown or not, with its glyphs.
    MARKS = """
        const seen = n => { const r = n.getBoundingClientRect();
            return r.width > 0 && r.height > 0 && getComputedStyle(n).visibility === 'visible'; };
        const marks = (cell, sel) => [...cell.querySelectorAll(sel)].filter(seen).map(m => ({
            label: m.getAttribute('aria-label'), color: getComputedStyle(m).color,
            size: m.querySelector('svg').getBoundingClientRect().width}));
        const out = [];
        for (const cell of document.querySelectorAll('.hub-cell')) {
            if (!seen(cell)) continue;
            const stale = !!cell.querySelector('.is-stale'), warn = !!cell.querySelector('.hub-tile-sub.lvl-warn');
            if (!stale && !warn) continue;
            out.push({tile: cell.dataset.plugin || 'lodge', size: cell.dataset.size, stale: stale, warn: warn,
                      staleMarks: marks(cell, '.hub-stale[role="img"]'), warnMarks: marks(cell, '.hub-warn[role="img"]')});
        }
        const subs = [...document.querySelectorAll('.hub-tile-sub.lvl-warn')].map(s =>
            [s.closest('.hub-cell').dataset.plugin, !!s.querySelector(':scope > .hub-warn[role="img"] svg')]);
        // The lodge card's stale line (lines, and whether the words show) and
        // the weather head (does a visible clock lead the title text?).
        const p = document.querySelector('.hub-card.is-stale .hub-card-main p'), nu = p && p.querySelector('.hub-card-nu');
        const card = p && seen(p) ? {lines: Math.round(p.getBoundingClientRect().height / (parseFloat(getComputedStyle(p).lineHeight) || 1.2 * parseFloat(getComputedStyle(p).fontSize))),
                                     words: !!nu && seen(nu)} : null;
        const h = document.querySelector('a.hub-tile[data-plugin=snow] .hub-wx-head');
        const g = h && [...h.querySelectorAll('.hub-stale')].find(seen);
        const tn = h && [...h.childNodes].find(n => n.nodeType === 3 && n.textContent.trim());
        let lead = null;
        if (g && tn) { const r = document.createRange(); r.selectNodeContents(tn);
                       lead = g.getBoundingClientRect().right <= r.getBoundingClientRect().left; }
        return [out, subs, card, lead];
    """
    MARKED = ("pets", "smoke", "garage", "gate", "snow")

    def check_marks(self, size, px, where):
        found, subs, card, lead = self.browser.execute_script(self.MARKS)
        medium = size == "m" and px == 16  # a medium tile on the wall display (not the phone's stacked card)
        with self.subTest(where=where, tile="lodge stale line"):
            if size != "s":
                self.assertIsNotNone(card, where)
                self.assertEqual(card["words"], not medium, (where, card))
                if medium:
                    self.assertEqual(card["lines"], 1, (where, card))
        with self.subTest(where=where, tile="weather head"):
            # Small and medium: the clock leads the title; large: the sub line has it.
            self.assertEqual(lead, True if size in ("s", "m") else None, where)
        self.assertEqual(sorted(f["tile"] for f in found), sorted(self.MARKED + ("lodge",)), (where, found))
        with self.subTest(where=where, tile="warning subtitles"):
            self.assertEqual(subs, [["smoke", True]], where)
        for f in found:
            with self.subTest(where=where, tile=f["tile"]):
                self.assertEqual(f["size"], size, f)
                self.assertEqual(f["warn"], f["tile"] == "smoke", f)
                for kind, label, want in (("stale", "Not updated recently", f["stale"]), ("warn", "Warning", f["warn"])):
                    got = f[kind + "Marks"]
                    self.assertEqual(len(got), 1 if want else 0, (kind, f))
                    for m in got:
                        self.assertEqual((m["label"], m["size"]), (label, px), (kind, f))
                        if kind == "warn":
                            self.assertEqual(m["color"], "rgb(255, 214, 102)", f)

    def test_status_glyphs_show_at_every_tile_size(self):
        """A stale or warning tile shows its glyph at every size (small tiles
        hide the subtitle, a medium row may have no detail, a small lodge card
        hides its detail line), on the kiosk and on a phone."""
        self.with_home_fixture()
        set_theme("clear", 45)
        phone_ua = KIOSK_UA.replace(" BDHDisplay/1.17", "")
        self.addCleanup(self.browser.set_window_size, 1920, 1080)
        self.addCleanup(self.browser.execute_cdp_cmd, "Emulation.setUserAgentOverride", {"userAgent": KIOSK_UA})
        for (w, h, ua, px) in ((1920, 1080, KIOSK_UA, 16), (390, 844, phone_ua, 14)):
            self.browser.set_window_size(w, h)
            self.browser.execute_cdp_cmd("Emulation.setUserAgentOverride", {"userAgent": ua})
            for size in ("s", "m", "l"):
                tiles = [("main", "Marked", [_tile(p, p.title(), size) for p in self.MARKED]
                          + [{"kind": "lodge", "id": "lodge", "size": size}])]
                with mock.patch.object(hub_views, "tiles_for_mode", lambda mode, tiles=tiles, **kw: json.loads(json.dumps(tiles))):
                    self.browser.get(self.live_server_url + "/")
                    wait_for_paint(self.browser)
                    self.check_marks(size, px, (w, size))

    def test_fresh_medium_lodge_detail_is_not_cut(self):
        """Only a stale medium lodge card keeps its line to one: a fresh one
        wraps and shows its whole detail."""
        self.with_home_fixture()
        detail = "Hot tub 39° · Sauna warming up · Front doors locked"
        fresh = dict(LODGE_CARD, stale=False, detail=detail, readings=[])  # the detail gets the width
        tiles = [("main", "Lodge", [{"kind": "lodge", "id": "lodge", "size": "m"}, _tile("notes", "Notes", "m", "Two new")])]
        set_theme("clear", 45)
        with mock.patch.object(hub_views, "tiles_for_mode", lambda mode, **kw: json.loads(json.dumps(tiles))), \
                mock.patch.object(hub_views, "lodge_card", lambda mode, **kw: dict(fresh)), \
                mock.patch("hub.status.lodge_card", lambda mode, **kw: dict(fresh)):
            self.open("/")
            got = self.browser.execute_script(
                "const p = document.querySelector('.hub-card:not(.is-stale) .hub-card-main p'); if (!p) return null;"
                "const s = getComputedStyle(p);"
                "return {text: p.textContent, ws: s.whiteSpace, tx: s.textOverflow,"
                " cut: p.scrollWidth > p.clientWidth + 1 || p.scrollHeight > p.clientHeight + 1}")
        self.assertIsNotNone(got, "no fresh lodge card detail")
        self.assertEqual(got["text"], detail, got)
        self.assertNotEqual(got["ws"], "nowrap", got)
        self.assertFalse(got["cut"], got)

    def test_stale_text_is_full_contrast_and_marked(self):
        """Stale status keeps full contrast and carries the clock glyph (16 px
        on the kiosk, 14 px on a phone); the lodge and weather cards also say
        "Not updating". On every client, not only the kiosk."""
        self.with_home_fixture()
        set_theme("clear", 45)
        self.open("/")
        self.check_stale(16)
        self.browser.set_window_size(390, 844)
        self.addCleanup(self.browser.set_window_size, 1920, 1080)
        self.browser.execute_cdp_cmd("Emulation.setUserAgentOverride",
                                     {"userAgent": KIOSK_UA.replace(" BDHDisplay/1.17", "")})
        self.addCleanup(self.browser.execute_cdp_cmd, "Emulation.setUserAgentOverride", {"userAgent": KIOSK_UA})
        self.browser.get(self.live_server_url + "/")
        wait_for_paint(self.browser)
        self.check_stale(14)
    def test_signed_in_menu_and_settings(self):
        login_via_browser(self.browser, self.live_server_url, "stefan")
        set_theme("frosted")
        self.open("/")
        self.browser.find_element(By.ID, "user-menu-button").click()
        WebDriverWait(self.browser, 5).until(EC.visibility_of_element_located((By.CSS_SELECTOR, ".hub-menu")))
        self.assertEqual(self.blurred(), [])

        self.open(reverse("display_settings"))
        self.assertEqual(self.blurred(), [])
        # The Tiles preview follows the picker: check it in every theme.
        for tiles in THEMES:
            self.browser.execute_script(
                "const r = document.querySelector('input[name=\"home_tiles\"][value=\"' + arguments[0] + '\"]');"
                "r.checked = true; r.dispatchEvent(new Event('change', {bubbles: true}));", tiles)
            self.assertIn(f"tiles-{tiles}", self.browser.find_element(By.ID, "dsp-mini").get_attribute("class"))
            self.assertEqual(self.blurred(), [], tiles)
        # ... and the dim slider, with the server's formula.
        for dim in (0, 20, 35, 45, 80):
            self.browser.execute_script(
                "const r = document.querySelector('input[name=\"home_tiles\"][value=\"clear\"]');"
                "r.checked = true; r.dispatchEvent(new Event('change', {bubbles: true}));"
                "const d = document.getElementById('dsp-dim'); d.value = arguments[0];"
                "d.dispatchEvent(new Event('input', {bubbles: true}));", dim)
            k = kiosk_tint(dim)
            glass = self.browser.execute_script(
                "return getComputedStyle(document.querySelector('#dsp-mini .grid i')).backgroundImage"
                " + ' ' + getComputedStyle(document.querySelector('#dsp-mini .bar')).backgroundColor")
            self.assertIn(f"rgba(12, 18, 30, {float(k['dark'])}), rgba(12, 18, 30, {float(k['light'])})", glass, dim)
            self.assertIn(f"rgba(13, 20, 32, {float(k['nav'])})", glass, dim)

    def test_feedback_modal(self):
        # The feedback app is "installed", so base.html renders the real modal.
        patcher = mock.patch.object(hub_feedback, "container_enabled", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        login_via_browser(self.browser, self.live_server_url, "stefan")
        self.open("/")
        self.browser.execute_script(
            "window.__fbShown = false; document.getElementById('feedback-modal')"
            ".addEventListener('shown.bs.modal', () => { window.__fbShown = true; });")
        click_until(self.browser, (By.ID, "feedback-button"),
                    lambda d: d.execute_script("return window.__fbShown"))
        self.assertTrue(self.browser.find_element(By.ID, "feedback-modal").is_displayed())
        self.assertEqual(self.blurred(), [])

    def test_dialog_backdrop(self):
        self.open("/")
        self.assertTrue(self.browser.execute_script(BLURRED_DIALOG))
        self.assertEqual(self.blurred(), [])

    def test_login_with_the_on_screen_keyboard(self):
        self.open(reverse("login"))
        self.browser.execute_script("localStorage.setItem('hub-kb', 'on')")
        self.addCleanup(self.browser.execute_script, "localStorage.removeItem('hub-kb')")
        self.open(reverse("login"))
        self.browser.find_element(By.CSS_SELECTOR, "input[name='username']").click()
        WebDriverWait(self.browser, 5).until(EC.visibility_of_element_located((By.CSS_SELECTOR, ".hub-kb")))
        self.assertEqual(self.blurred(), [])


@tag("selenium")
class BrowserKeepsBlurTest(SeleniumTestCase):
    """Phones and browsers keep the glass; kiosks too old to send the user
    agent marker are caught by their JS bridge before the first paint."""

    def test_glass_tiles_blur_in_a_browser(self):
        set_theme("clear")
        self.browser.get(self.live_server_url + "/")
        wait_for_paint(self.browser)
        self.assertFalse(self.browser.execute_script(
            "return document.documentElement.classList.contains('bdh-kiosk')"))
        blurred = self.browser.execute_script(BLURRED)
        self.assertTrue(any("hub-nav" in b for b in blurred), blurred)
        self.assertTrue(any("navbar" in b for b in blurred), blurred)

    def test_kiosk_bridge_without_the_user_agent(self):
        set_theme("clear")
        script = self.browser.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
            "source": "window.BDHDisplay = {};"
                      "document.addEventListener('DOMContentLoaded', () => { window.__kioskAtDcl ="
                      " document.documentElement.classList.contains('bdh-kiosk'); });"})
        self.addCleanup(self.browser.execute_cdp_cmd, "Page.removeScriptToEvaluateOnNewDocument",
                        {"identifier": script["identifier"]})
        self.browser.get(self.live_server_url + "/")
        wait_for_paint(self.browser)
        self.assertTrue(self.browser.execute_script("return window.__kioskAtDcl"))
        self.assertEqual(self.browser.execute_script(BLURRED), [])

    def test_scan_catches_a_blurred_dialog_backdrop(self):
        """Negative control: the scan sees a ::backdrop blur when nothing turns it off."""
        self.browser.get(self.live_server_url + "/")
        wait_for_paint(self.browser)
        self.assertTrue(self.browser.execute_script(BLURRED_DIALOG))
        self.assertIn("dialog#blurry-dialog::backdrop blur(4px)", self.browser.execute_script(BLURRED))


@tag("selenium")
@override_settings(DEBUG=False, ROOT_URLCONF=__name__)
class KioskStandalonePagesTest(SeleniumTestCase):
    """Pages outside base.html, as the kiosk (by its user agent) sees them: no live blur."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.browser.execute_cdp_cmd("Emulation.setUserAgentOverride", {"userAgent": KIOSK_UA})

    def setUp(self):
        super().setUp()
        # The error views log each failure; the test provokes them on purpose.
        for name in ("django.request", "django.security"):
            logger = logging.getLogger(name)
            self.addCleanup(logger.setLevel, logger.level)
            logger.setLevel(logging.CRITICAL)

    def scan(self, path, text):
        self.browser.get(self.live_server_url + path)
        wait_for_paint(self.browser)
        self.assertIn(text, self.browser.find_element(By.TAG_NAME, "body").text, path)
        self.assertEqual(self.browser.execute_script(BLURRED), [], path)

    def test_error_pages(self):
        self.scan("/kiosk-blur-error/400/", "Bad Request (400)")
        self.scan("/kiosk-blur-error/403/", "403 Forbidden")
        self.scan("/no-such-page/", "Not Found")
        self.scan("/kiosk-blur-error/500/", "Server Error (500)")

    def test_csrf_failure(self):
        self.browser.get(self.live_server_url + reverse("login"))
        wait_for_paint(self.browser)
        self.browser.execute_script(
            "const f = document.createElement('form'); f.method = 'post'; f.action = location.pathname;"
            "document.body.appendChild(f); f.submit();")
        WebDriverWait(self.browser, 10).until(
            lambda d: "CSRF verification failed" in d.find_element(By.TAG_NAME, "body").text)
        self.assertEqual(self.browser.execute_script(BLURRED), [])

    def test_admin_login(self):
        self.scan(reverse("admin:login"), "Username")

    def test_photo_upload_error(self):
        self.scan(reverse("display_upload", args=["no-such-link"]), "This upload link isn't valid")
