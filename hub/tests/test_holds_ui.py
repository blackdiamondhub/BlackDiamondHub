"""Hold buttons cancel when the finger slides off or the browser cancels the
pointer, on every hub page that has one (#474, ui-surfaces rule 11).

Each page in hold_pages.HOLD_PAGES has a ``case_<name>`` here that sets up
something to remove and returns where its hold is. Every test runs every case:
a touch that slides past the 16 px slop, a touch the browser cancels
(pointercancel), a mouse that slides off, and a full hold as the control, so
a cancelled hold is known to be one that would otherwise have acted.

Touches go through Chrome DevTools (Input.dispatchTouchEvent), the same path
as a finger on the wall screen, so the browser makes the pointer events.
"""
import time
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import tag
from django.urls import reverse
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint

from .hold_pages import HOLD_PAGES

# Records hold events and anything that would post, so a cancelled hold can be
# shown to have done nothing at all.
INSTRUMENT = """
window.__holdLog = [];
window.__posts = 0;
['bdh:holdstart', 'bdh:holdcancel', 'bdh:hold'].forEach(function (t) {
    document.addEventListener(t, function (e) { window.__holdLog.push([t, (e.detail || {}).reason || '']); }, true);
});
document.addEventListener('submit', function () { window.__posts++; }, true);
var f = window.fetch;
window.fetch = function (url, opts) {
    if (opts && String(opts.method || '').toUpperCase() === 'POST') window.__posts++;
    return f.apply(this, arguments);
};
var s = HTMLFormElement.prototype.submit;
HTMLFormElement.prototype.submit = function () { window.__posts++; return s.apply(this, arguments); };
"""

CENTER = """
var el = arguments[0];
el.scrollIntoView({block: 'center'});
var r = el.getBoundingClientRect();
return [r.left + r.width / 2, r.top + r.height / 2];
"""

# What a danger hold's label is drawn on, as rendered: the label colour, the
# fill's colour, and each ancestor's background (colour plus the colour stops
# of any gradients, top layer first), innermost first, up to the first opaque
# one, so the test composites them the way the screen does.
SURFACE = """
function rgba(c) {
    var m = c.match(/rgba?\\(([^)]+)\\)/);
    if (!m) return [0, 0, 0, 0];
    var p = m[1].split(',').map(Number);
    return [p[0], p[1], p[2], p.length > 3 ? p[3] : 1];
}
function stops(img) {
    if (!img || img === 'none') return [];
    return img.split(/(?=(?:repeating-)?(?:linear|radial|conic)-gradient\\()/).filter(Boolean).map(function (g) {
        return (g.match(/rgba?\\([^)]+\\)/g) || []).map(rgba);
    }).filter(function (l) { return l.length; });
}
var btn = arguments[0], lbl = btn.querySelector('.lbl') || btn, sub = btn.querySelector('.sub');
var fill = btn.querySelector('.bdh-hold-fill');
// The sub line's colour with every opacity between it and the button folded into its alpha.
function seen(el) {
    var c = rgba(getComputedStyle(el).color);
    for (var e = el; e && e !== btn.parentElement; e = e.parentElement) c[3] *= Number(getComputedStyle(e).opacity);
    return c;
}
var layers = [];
for (var n = btn; n && n.nodeType === 1; n = n.parentElement) {
    var s = getComputedStyle(n), bg = rgba(s.backgroundColor), imgs = stops(s.backgroundImage);
    if (bg[3] > 0 || imgs.length) layers.push({color: bg, images: imgs});
    if (bg[3] >= 1 || imgs.some(function (l) { return l.every(function (c) { return c[3] >= 1; }); })) break;
}
return {fg: seen(lbl), sub: sub && sub.textContent.trim() ? seen(sub) : null,
        fill: fill ? rgba(getComputedStyle(fill).backgroundColor) : null, layers: layers};
"""
# Pages whose hold can be shown under the home screen's night theme.
NIGHT_PAGES = {"home_edit"}


def _lum(rgb):
    def lin(c):
        c /= 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (lin(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a, b):
    hi, lo = sorted((_lum(a), _lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _over(top, under):
    a = top[3]
    return [a * t + (1 - a) * u for t, u in zip(top[:3], under[:3])]


def _surfaces(layers):
    """Every colour the composited background can take (a gradient takes each of its stops)."""
    surfaces = {(255, 255, 255)}  # the canvas under everything
    for layer in reversed(layers):  # outermost first
        for stack in [[layer["color"]]] + list(reversed(layer["images"])):  # colour, then images bottom-up
            surfaces = {tuple(round(v, 1) for v in _over(stop, s)) for s in surfaces for stop in stack}
    return surfaces


@tag("selenium")
class HoldCancelTests(SeleniumTestCase):
    databases = {"default", "history"}

    def setUp(self):
        super().setUp()
        from hub_settings import vault

        vault.set_provider(vault.StaticKeyProvider(("k1", vault.new_key())))
        self.addCleanup(vault.set_provider, None)
        get_user_model().objects.create_user("testuser", password="testpassword", is_staff=True)
        self.patch("hub_settings.apps_views._catalog", return_value=None)
        self.patch("hub_settings.apps_views._live_all", return_value={})
        self.patch("appliances.worker.nudge", return_value=None)
        self.patch("hub_settings.ha_views._probe", return_value="unreachable")
        self.patch("hub.events.sync_instances", return_value=None)
        # The browser is shared by the class; a touch screen left on by the
        # previous test would bring up the hub's on-screen keyboard at login.
        self.set_touch(False)
        self.addCleanup(self.set_touch, False)
        login_via_browser(self.browser, self.live_server_url)

    def set_touch(self, on):
        self.browser.execute_cdp_cmd(
            "Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 1} if on else {"enabled": False})

    def patch(self, target, **kw):
        patcher = mock.patch(target, **kw)
        self.addCleanup(patcher.stop)
        return patcher.start()

    # -- one case per page in HOLD_PAGES: (path, button selector, acted()) -------------------

    def case_manage(self):
        from broker.models import AppInstall

        AppInstall.objects.create(app_id="hello", runtime="container", memory_mb=128)
        self.patch("hub_settings.apps_views.services.uninstall",
                   side_effect=lambda app_id, purge=False: AppInstall.objects.filter(app_id=app_id).delete())
        return (reverse("hub_settings_app_manage", args=["hello"]), "#ap-uninstall-btn",
                lambda: not AppInstall.objects.filter(app_id="hello").exists())

    def case_connectors(self):
        from appliances.models import Appliance
        from appliances.tests.base import appliance, connector_install

        appliance(connector_install(app_id="hold_connector"), key="hold-heater", name="Hold heater")
        self.patch("appliances.remove.remove", side_effect=lambda a: a.delete())
        return (reverse("appliances_connectors"), ".ap-del [data-bdh-hold]",
                lambda: not Appliance.objects.filter(key="hold-heater").exists())

    def case_home_assistant(self):
        from hub_settings.models import HAInstance

        HAInstance.objects.create(id="holdha", name="Hold HA", url="http://a:8123", is_default=True)
        return (reverse("hub_settings_ha"), '[data-remove="holdha"]',
                lambda: not HAInstance.objects.filter(pk="holdha").exists())

    def case_home_edit(self):
        # The home screen's Uninstall panel: hold a container app's tile, then "Uninstall app".
        from django.test import override_settings

        from BlackDiamondHub.tests import _full_homepage_plugins
        from broker.models import AppInstall

        from .test_home_edit_ui import SPEAKERS

        plugins = override_settings(HUB_PLUGINS=_full_homepage_plugins() + (SPEAKERS,))
        plugins.enable()
        self.addCleanup(plugins.disable)
        AppInstall.objects.get_or_create(app_id=SPEAKERS.id, defaults=dict(
            runtime=AppInstall.CONTAINER, port=9150, upstream="http://127.0.0.1:9250"))
        self.patch("hub_settings.apps_views.uninstall_app",
                   side_effect=lambda app_id, purge=False: (
                       AppInstall.objects.filter(app_id=app_id).delete(), {"purged_data": True})[1])

        def open_panel():
            b = self.browser
            WebDriverWait(b, 10).until(lambda d: d.execute_script("return !!window.hubEdit"))
            cell = b.find_element(By.CSS_SELECTOR, f'.hub-pane:not([hidden]) a.hub-cell[data-plugin="{SPEAKERS.id}"]')
            x, y = b.execute_script(CENTER, cell)
            self.touch("touchStart", x, y)
            time.sleep(0.75)
            self.touch("touchEnd")
            row = WebDriverWait(b, 5).until(lambda d: next(
                (r for r in d.find_elements(By.CSS_SELECTOR, ".he-menu .he-row")
                 if r.is_displayed() and r.text.strip() == "Uninstall app"), None))
            row.click()

        return ("/", ".he-menu .bdh-hold",
                lambda: not AppInstall.objects.filter(app_id=SPEAKERS.id).exists(), open_panel)

    # -- helpers ----------------------------------------------------------------------------------

    def each_page(self, check):
        """Run ``check(name, path, selector, acted)`` for every page with a hold."""
        names = sorted(set(HOLD_PAGES.values()))
        self.assertTrue(names)
        for name in names:
            with self.subTest(page=name):
                path, selector, acted, *prepare = getattr(self, f"case_{name}")()
                self.prepare = prepare[0] if prepare else None
                check(name, path, selector, acted)

    def open(self, path, selector, touch=True):
        b = self.browser
        self.set_touch(touch)
        b.get(self.live_server_url + path)
        wait_for_paint(b)
        if self.prepare:
            self.set_touch(True)  # the home screen's tile hold is a touch
            self.prepare()
            self.set_touch(touch)
        btn = WebDriverWait(b, 15).until(lambda d: d.find_element(By.CSS_SELECTOR, selector))
        WebDriverWait(b, 5).until(lambda d: btn.get_attribute("data-hold") == "idle")
        b.execute_script(INSTRUMENT)
        x, y = b.execute_script(CENTER, btn)
        ms = int(btn.get_attribute("data-hold-ms") or (1500 if btn.get_attribute("data-hold-variant") == "compact" else 3000))
        return btn, x, y, ms

    def touch(self, kind, x=None, y=None):
        points = [] if kind in ("touchEnd", "touchCancel") else [{"x": x, "y": y}]
        self.browser.execute_cdp_cmd("Input.dispatchTouchEvent", {"type": kind, "touchPoints": points})

    def assert_holding(self, btn):
        time.sleep(0.35)
        self.assertEqual(btn.get_attribute("data-hold"), "holding", "the hold never started")

    def assert_cancelled(self, btn, ms, acted, reasons):
        time.sleep(ms / 1000 + 0.6)  # well past the hold time: a hold that wasn't cancelled has fired
        log = self.browser.execute_script("return window.__holdLog")
        kinds = [k for k, _ in log]
        self.assertEqual(btn.get_attribute("data-hold"), "idle")
        self.assertIn("bdh:holdstart", kinds)
        self.assertNotIn("bdh:hold", kinds)
        self.assertIn([k for k in log if k[0] == "bdh:holdcancel"][0][1], reasons)
        self.assertEqual(self.browser.execute_script("return window.__posts"), 0)
        self.assertFalse(acted())

    # -- tests ------------------------------------------------------------------------------------

    def test_touch_sliding_off_cancels_every_hold(self):
        def check(name, path, selector, acted):
            btn, x, y, ms = self.open(path, selector)
            self.touch("touchStart", x, y)
            self.assert_holding(btn)
            self.touch("touchMove", x + 6, y)  # inside the slop: still holding
            self.assertEqual(btn.get_attribute("data-hold"), "holding")
            # Well past the 16 px slop below the button (a wide button can't be left sideways).
            self.touch("touchMove", x, y + btn.rect["height"] / 2 + 40)
            self.touch("touchEnd")
            self.assert_cancelled(btn, ms, acted, {"slide"})
        self.each_page(check)

    def test_pointercancel_cancels_every_hold(self):
        def check(name, path, selector, acted):
            btn, x, y, ms = self.open(path, selector)
            self.touch("touchStart", x, y)
            self.assert_holding(btn)
            self.touch("touchCancel")
            self.assert_cancelled(btn, ms, acted, {"cancel"})
        self.each_page(check)

    def test_mouse_sliding_off_cancels_every_hold(self):
        def check(name, path, selector, acted):
            btn, x, y, ms = self.open(path, selector, touch=False)
            ActionChains(self.browser).move_to_element(btn).click_and_hold().perform()
            self.assert_holding(btn)
            ActionChains(self.browser).move_by_offset(0, 80).perform()
            ActionChains(self.browser).release().perform()
            self.assert_cancelled(btn, ms, acted, {"slide"})
        self.each_page(check)

    def test_every_danger_hold_label_keeps_contrast_as_rendered(self):
        # ui-surfaces rule 11: a danger label keeps 4.5:1 over the surface it is drawn on and over
        # that surface plus the full red fill, measured in the browser (day, and night where the
        # page has a night theme), so a new surface or theme can't slip under it. The same hold
        # disabled because the app is busy ("Updating", "Try again in a minute.") keeps 4.5:1 too.
        def measure(btn):
            got = self.browser.execute_script(SURFACE, btn)
            self.assertTrue(got["layers"], f"no background found behind the hold: {got}")
            surfaces = _surfaces(got["layers"])
            on_surface = min(_contrast(_over(got["fg"], s), s) for s in surfaces)
            on_fill = (min(_contrast(_over(got["fg"], f), f) for f in (_over(got["fill"], s) for s in surfaces))
                       if got["fill"] else None)
            on_sub = min(_contrast(_over(got["sub"], s), s) for s in surfaces) if got["sub"] else None
            return round(on_surface, 2), on_fill and round(on_fill, 2), on_sub and round(on_sub, 2), got

        def themes_for(name):
            return ("day", "night") if name in NIGHT_PAGES else ("day",)

        def set_theme(theme):
            self.browser.execute_script(
                "document.body.classList.toggle('theme-night', arguments[0])", theme == "night")

        def check(name, path, selector, acted):
            btn, _x, _y, _ms = self.open(path, selector)
            self.assertEqual(btn.get_attribute("data-hold-tone"), "danger")
            for theme in themes_for(name):
                set_theme(theme)
                on_surface, on_fill, _sub, got = measure(btn)
                self.assertIsNotNone(got["fill"], "no fill element")
                self.measured[f"{name}/{theme}"] = (on_surface, on_fill)
                with self.subTest(theme=theme):
                    self.assertGreaterEqual(on_surface, 4.5, f"{name} {theme}: label over the surface {got}")
                    self.assertGreaterEqual(on_fill, 4.5, f"{name} {theme}: label over the full fill {got}")
            # Busy: the same button, disabled, with the reason on two lines.
            self.browser.execute_script(
                "arguments[0].disabled = true; bdh.hold.label(arguments[0], 'Updating', 'Try again in a minute.')", btn)
            for theme in themes_for(name):
                set_theme(theme)
                on_surface, _fill, on_sub, got = measure(btn)
                self.measured[f"{name}/{theme}/busy"] = (on_surface, on_sub)
                with self.subTest(theme=theme, state="busy"):
                    self.assertIsNotNone(on_sub, f"{name}: the busy hold has no second line {got}")
                    self.assertGreaterEqual(on_surface, 4.5, f"{name} {theme}: busy label {got}")
                    self.assertGreaterEqual(on_sub, 4.5, f"{name} {theme}: busy second line {got}")

        self.measured = {}
        self.each_page(check)
        # The home screen's quick-controls popover header (.hub-pop-h), day and night, in the
        # page's own popover (one is made with the page's classes when the test hub has no
        # grouped quick actions to open).
        self.browser.get(self.live_server_url + "/")
        wait_for_paint(self.browser)
        head = self.browser.execute_script("""
            let pop = document.querySelector('.hub-pop');
            if (!pop) { pop = document.createElement('div'); pop.className = 'hub-pop'; document.body.appendChild(pop); }
            pop.textContent = '';
            const h = document.createElement('div'); h.className = 'hub-pop-h'; h.textContent = 'Lights';
            pop.appendChild(h); pop.hidden = false;
            return h;
        """)
        for theme in ("day", "night"):
            set_theme(theme)
            on_surface, _fill, _sub, got = measure(head)
            self.measured[f"hub-pop-h/{theme}"] = on_surface
            with self.subTest(popover=theme):
                self.assertGreaterEqual(on_surface, 4.5, f"popover header {theme}: {got}")
        print("\nhold and popover contrast (surface, full fill or second line):", self.measured)

    def test_the_also_delete_its_data_row_is_one_target(self):
        # Settings -> Apps -> Manage: "Also delete its data" is a <label> round its checkbox, so the
        # whole row (at least 48 px tall) is the target, tapping the words ticks the box, and the
        # keyboard focus ring goes round the row.
        path, _selector, _acted = self.case_manage()
        self.prepare = None
        b = self.browser
        b.get(self.live_server_url + path)
        wait_for_paint(b)
        box = b.find_element(By.CSS_SELECTOR, '#ap-uninstall input[name="purge"]')
        row = b.execute_script("return arguments[0].closest('label')", box)
        self.assertIsNotNone(row, "the checkbox isn't inside a <label>")
        self.assertEqual(row.text.strip(), "Also delete its data")
        b.execute_script("arguments[0].scrollIntoView({block: 'center'})", row)
        self.assertGreaterEqual(row.rect["height"], 48)
        # Every point across the row (the box, the words, the space after them) is the row.
        hits = b.execute_script("""
            const r = arguments[0].getBoundingClientRect(), y = r.top + r.height / 2;
            return [0.02, 0.3, 0.6, 0.98].map(f => {
                const e = document.elementFromPoint(r.left + r.width * f, y);
                return !!e && arguments[0].contains(e);
            });
        """, row)
        self.assertEqual(hits, [True, True, True, True])
        # A tap on the words ticks it, a second unticks it.
        words = b.execute_script("""
            const t = [...arguments[0].childNodes].find(n => n.nodeType === 3 && n.textContent.trim());
            const range = document.createRange(); range.selectNodeContents(t);
            const r = range.getBoundingClientRect();
            return [r.left + r.width / 2, r.top + r.height / 2];
        """, row)
        self.set_touch(True)
        for want in (True, False):
            self.touch("touchStart", *words)
            self.touch("touchEnd")
            WebDriverWait(b, 2).until(lambda d: box.is_selected() == want)
        self.set_touch(False)
        # Keyboard focus: the ring is on the row, not on the box.
        from selenium.webdriver.common.keys import Keys

        b.execute_script("arguments[0].focus()", box)
        ActionChains(b).key_down(Keys.SHIFT).send_keys(Keys.TAB).key_up(Keys.SHIFT).send_keys(Keys.TAB).perform()
        self.assertTrue(b.execute_script("return document.activeElement === arguments[0]", box))
        ring = b.execute_script("""
            const s = getComputedStyle(arguments[0]), i = getComputedStyle(arguments[1]);
            return [s.outlineStyle, parseFloat(s.outlineWidth), i.outlineStyle];
        """, row, box)
        self.assertEqual(ring[0], "solid", f"no focus ring on the row: {ring}")
        self.assertGreaterEqual(ring[1], 2)
        self.assertEqual(ring[2], "none", "a second ring on the box")

    def test_a_full_hold_acts(self):
        # The control: the same press, held to the end, does act.
        def check(name, path, selector, acted):
            btn, x, y, ms = self.open(path, selector)
            self.touch("touchStart", x, y)
            time.sleep(ms / 1000 + 0.4)
            self.touch("touchEnd")
            WebDriverWait(self.browser, 15).until(lambda d: acted(), f"{name}: a full hold didn't act")
        self.each_page(check)
