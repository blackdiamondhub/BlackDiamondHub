"""Press and hold on the home screen (hub/static/hub/home_edit.js), in a real browser."""
import contextlib
import time
from dataclasses import replace

from django.contrib.auth.models import User
from django.test import override_settings, tag
from django.urls import reverse
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.actions.pointer_input import PointerInput
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from BlackDiamondHub.tests import FULL_HOMEPAGE, _full_homepage_plugins
from broker.models import AppInstall
from hub.plugins import PluginSpec, Tile
from hub.tests.test_home_edit import SPEAKERS as _SPEAKERS

# A container app's tile, with an icon the live server can serve.
SPEAKERS = replace(_SPEAKERS, tiles=tuple(replace(t, icon="android-chrome-192x192.png") for t in _SPEAKERS.tiles))
# An app installed while someone is editing.
NEWAPP = PluginSpec(id="newapp", app="newapp", tiles=(
    Tile(title="New", url_name="hub_settings_apps", icon="android-chrome-192x192.png", section="more"),))
NEW_ID = "newapp:hub_settings_apps"
from hub_settings.models import AppSetting
from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint

ORDER = """
return [...document.querySelectorAll('.hub-pane:not([hidden])')].map(p =>
    [p.dataset.group, [...p.querySelectorAll('.hub-cell[data-tile-id]')].map(c => c.dataset.tileId)
        .filter(id => id !== 'hub:lodge')])
    // Edit mode also shows empty groups as drop targets; they hold no tiles.
    .filter(g => g[1].length);
"""
# Every save the page makes, as the server answered it.
SPY = """
window.__saves = [];
const real = window.fetch;
window.fetch = function (url, opts) {
    const p = real.apply(this, arguments);
    if (opts && opts.method === 'POST') p.then(r => window.__saves.push([String(url), r.status]), () => {});
    return p;
};
"""
# Every CSS pixel of a hold button where a tap would land on something else that takes one: a
# neighbour's touch area (a link's ::after box, say) laid over it. ``covered`` counts those pixels
# by the element that takes them (``#id`` or tag.class); ``outside`` counts pixels off the screen,
# which this can't see. Both empty/0 is right. (The rounded corners show the panel behind them;
# that takes no tap.)
HOLD_HIT = """
const b = arguments[0];
b.scrollIntoView({block: 'center'});
const r = b.getBoundingClientRect(), covered = {};
const TAPS = 'a[href], button, input, select, textarea, [role="button"], [tabindex]:not([tabindex="-1"])';
let outside = 0;
for (let y = Math.floor(r.top) + 0.5; y < r.bottom; y++) for (let x = Math.floor(r.left) + 0.5; x < r.right; x++) {
    if (x < r.left || y < r.top) continue;
    const e = document.elementFromPoint(x, y);
    if (!e) { outside++; continue; }
    const t = e.closest(TAPS);
    if (t && t !== b) { const k = t.id ? '#' + t.id : t.tagName + '.' + t.className; covered[k] = (covered[k] || 0) + 1; }
}
return {covered: covered, outside: outside};
"""
# A 16 x 24 px link laid over a hold button, clear of where a coarse grid would look (between
# its columns), for HOLD_HIT to find. ``arguments[1]`` removes it.
HIT_PROBE = """
const b = arguments[0], r = b.getBoundingClientRect();
if (arguments[1]) { document.getElementById('hold-hit-probe').remove(); return; }
const a = document.createElement('a');
a.href = '#';
a.id = 'hold-hit-probe';
Object.assign(a.style, {position: 'fixed', zIndex: 2000, width: '16px', height: '24px',
                        left: Math.round(r.left + 1 + (r.width - 2) * 3.5 / 8) - 8 + 'px',
                        top: Math.round(r.top + r.height / 2) - 12 + 'px'});
document.body.append(a);
"""
# The point a press on ``arguments[0]`` lands on and the hold button there: an [x, y] point is
# pressed where it is; an element is scrolled into view if need be and pressed at the middle of
# its on-screen part. Returns [x, y, the hold button at that point or null], or null when the
# point is off the screen and can't be checked.
PRESS_POINT = """
const a = arguments[0], H = '.bdh-hold, [data-bdh-hold]';
let x, y;
if (Array.isArray(a)) {
    [x, y] = a;
} else {
    a.scrollIntoView({block: 'nearest', inline: 'nearest'});
    const r = a.getClientRects()[0];
    if (!r) return null;
    const left = Math.max(r.left, 0), top = Math.max(r.top, 0);
    const right = Math.min(r.right, innerWidth), bottom = Math.min(r.bottom, innerHeight);
    if (right <= left || bottom <= top) return null;
    x = Math.floor((left + right) / 2);
    y = Math.floor((top + bottom) / 2);
}
if (!(x >= 0 && y >= 0 && x < innerWidth && y < innerHeight)) return null;
const e = document.elementFromPoint(x, y);
return [x, y, e && e.closest(H)];
"""
# Counts the holds that start (``window.__started``) and fire (``window.__fired``) on the page,
# from the shared hold's own events, so a test can show none started without reading its state.
HOLD_EVENTS = """
window.__started = 0;
window.__fired = 0;
document.addEventListener('bdh:holdstart', () => { window.__started++; }, true);
document.addEventListener('bdh:hold', () => { window.__fired++; }, true);
"""
# Holds every POST until the test answers it: ``window.__gate.shift()(status[, body])`` answers it
# with that, ``window.__gate.shift()()`` lets it through to the server. ``window.__posts`` lists them.
# ``(status, null, true)`` answers with headers and a body that never ends (``(0, null, true)``: the
# server's status, after the server handled it); like a real one, it fails when the request is aborted.
GATE = """
window.__gate = [];
window.__posts = [];
const held = window.fetch;
const hang = (status, signal) => new Response(new ReadableStream({start(c) {
    c.enqueue(new TextEncoder().encode('{"rev": '));
    if (signal) signal.addEventListener('abort', () => c.error(new DOMException('aborted', 'AbortError')));
}}), {status: status, headers: {'Content-Type': 'application/json'}});
window.fetch = function (url, opts) {
    if (!(opts && opts.method === 'POST')) return held.apply(this, arguments);
    const self = this, args = arguments;
    window.__posts.push(String(url));
    return new Promise((resolve, reject) => window.__gate.push((status, body, hung) => hung
        ? (status ? Promise.resolve({status: status}) : held.apply(self, args))
            .then(r => resolve(hang(r.status, opts.signal)), reject)
        : status
        ? resolve(new Response(JSON.stringify(body || {}),
            {status: status, headers: {'Content-Type': 'application/json'}}))
        : held.apply(self, args).then(resolve, reject)));
};
"""


def pointer_chain(browser, kind="mouse"):
    """An action chain for the mouse, or the pen (its own input source, kept across calls).
    A module function, not a method, so the press helpers other test classes borrow from
    HomeEditUiTest (press_down, held, move_to, lift) need nothing else from it."""
    if kind == "mouse":
        return ActionChains(browser)
    return ActionChains(browser, devices=[PointerInput(kind, kind)])


@tag("selenium")
@FULL_HOMEPAGE
class HomeEditUiTest(SeleniumTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
            "width": 1920, "height": 1080, "deviceScaleFactor": 1, "mobile": False})

    def setUp(self):
        super().setUp()
        self.browser.delete_all_cookies()

    def admin_home(self):
        User.objects.create_superuser("admin", "a@example.com", "pw-12345")
        login_via_browser(self.browser, self.live_server_url, "admin", "pw-12345")
        self.home()
        WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return !!window.hubEdit"))
        self.browser.execute_script(SPY)

    def home(self):
        self.browser.get(self.live_server_url + "/")
        wait_for_paint(self.browser)

    def js(self, script, *args):
        return self.browser.execute_script(script, *args)

    def ax_name(self, element):
        """The accessible name Chrome gives ``element`` (what a screen reader says)."""
        self.js("arguments[0].setAttribute('data-ax-probe', '')", element)
        try:
            ref = self.browser.execute_cdp_cmd("Runtime.evaluate", {
                "expression": "document.querySelector('[data-ax-probe]')"})["result"]["objectId"]
            nodes = self.browser.execute_cdp_cmd("Accessibility.getPartialAXTree", {
                "objectId": ref, "fetchRelatives": False})["nodes"]
            return next(n for n in nodes if not n.get("ignored"))["name"]["value"]
        finally:
            self.js("arguments[0].removeAttribute('data-ax-probe')", element)

    def tiles(self):
        return self.browser.find_elements(By.CSS_SELECTOR, ".hub-pane:not([hidden]) a.hub-cell[data-tile-id]")

    def hold(self, cell, seconds=0.75):
        with self.held(cell):
            time.sleep(seconds)

    # Every pointer and touch press goes through press_down or touch, and both wait for the hold
    # button they land on to be live first (test_selenium_hold_lint checks that), so a test can't
    # press one too soon, whatever it presses and however it found it.

    def arm_if_hold(self, target):
        """Find the exact point a press on ``target`` (an element, or an (x, y) point; None: no
        press) lands on and, if a hold button is there, wait for it to take presses. Returns the
        point; the caller presses there and nowhere else. An (x, y) point is rounded to the
        whole pixel elementFromPoint looks at; the caller presses that pixel."""
        if target is None:
            return None
        hit = self.js(PRESS_POINT, [round(v) for v in target] if isinstance(target, tuple) else target)
        if hit is None:
            raise AssertionError(f"can't press {target}: no point of it is on the screen to check")
        x, y, button = hit
        if button is not None:
            self.wait_armed(button)
        return x, y

    def press_down(self, element, kind="mouse"):
        """Press a pointer on ``element`` (or an (x, y) point): the mouse, or ``kind="pen"``."""
        x, y = self.arm_if_hold(element)
        chain = pointer_chain(self.browser, kind)
        chain.w3c_actions.pointer_action.move_to_location(x, y)
        chain.click_and_hold().perform()

    def move_to(self, x, y, kind="mouse"):
        """Move the mouse or pen (pressed or not) to (x, y). Not a press."""
        chain = pointer_chain(self.browser, kind)
        chain.w3c_actions.pointer_action.move_to_location(round(x), round(y))
        chain.perform()

    def lift(self, kind="mouse"):
        """Let go of the mouse or pen."""
        pointer_chain(self.browser, kind).release().perform()

    @contextlib.contextmanager
    def held(self, element):
        """The pointer is down on ``element`` inside the block, and let go after it, however the
        block ends (the browser is shared by the whole class)."""
        self.press_down(element)
        try:
            yield element
        finally:
            ActionChains(self.browser).release().perform()

    def press(self, element, seconds):
        self.hold(element, seconds)

    def wait_armed(self, button):
        """Wait until the shared hold (bdh/hold.js) takes presses on a hold button: the script is
        on the page and the button is one of its own ([data-bdh-hold], in the document). It has
        no arming delay; this is what a press needs before it can start one.

        Only that: whether the button's state (pending, disabled...) takes a press is separate,
        and tests check that themselves."""
        WebDriverWait(self.browser, 3, poll_frequency=0.02).until(
            lambda d: d.execute_script("const b = arguments[0]; return !!(window.bdh && bdh.hold) && b.isConnected"
                                       " && b.matches('[data-bdh-hold]')", button),
            "the hold button never took presses")

    def wait_state(self, button, *states, timeout=3):
        """Wait until a hold button is in one of ``states`` (its data-hold). Its state moves on
        timers, so it is only ever read like this (test_selenium_hold_lint checks that)."""
        WebDriverWait(self.browser, timeout, poll_frequency=0.05).until(
            lambda d: button.get_attribute("data-hold") in states,
            f"the hold button never reached {states}")

    def menu_rows(self):
        WebDriverWait(self.browser, 5).until(lambda d: d.find_elements(By.CSS_SELECTOR, ".he-menu .he-row"))
        return [r for r in self.browser.find_elements(By.CSS_SELECTOR, ".he-menu .he-row") if r.is_displayed()]

    def enter_edit(self):
        self.hold(self.tiles()[0])
        rows = self.menu_rows()
        next(r for r in rows if r.text.strip() == "Edit home screen").click()
        WebDriverWait(self.browser, 5).until(
            lambda d: d.execute_script("return document.body.classList.contains('hub-editing')"))

    def bar_button(self, label):
        for b in self.browser.find_elements(By.CSS_SELECTOR, ".he-bar button"):
            if label in (b.text.strip(), b.get_attribute("aria-label")):
                return b
        raise AssertionError(f"no {label} button in the edit bar")

    def scripted_move(self, source, target):
        """Drag ``source`` onto ``target`` the way a finger would, frame by frame."""
        # Aim at where the tiles are, not where an Undo's slide is passing through.
        WebDriverWait(self.browser, 3, poll_frequency=0.05).until(lambda d: d.execute_script(
            "return [...document.querySelectorAll('.hub-cell[data-tile-id]')].every(c => !c.style.transform)"))
        time.sleep(0.25)
        self.js("""
            const [a, b] = [arguments[0], arguments[1]];
            const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
            const from = [ra.left + 20, ra.top + 20], to = [rb.left + rb.width / 2, rb.top + rb.height / 2];
            hubEdit._drag(a, from[0], from[1]);
            let i = 0;
            (function step() {
                i += 1;
                const f = Math.min(1, i / 20);
                hubEdit._move(from[0] + (to[0] - from[0]) * f, from[1] + (to[1] - from[1]) * f);
                if (f < 1) requestAnimationFrame(step);
            })();
        """, source, target)
        # The placeholder takes the target's place after it has hovered there a moment.
        WebDriverWait(self.browser, 3, poll_frequency=0.1).until(lambda d: d.execute_script(
            "const ph = document.querySelector('.he-ph'), t = arguments[0];"
            "return !!ph && (ph.previousElementSibling === t);", target))
        self.js("hubEdit._drop()")

    # --- the tests ---------------------------------------------------------------------

    def test_hold_opens_the_menu_and_edit_mode_wiggles(self):
        self.admin_home()
        start = self.js(ORDER)
        self.hold(self.tiles()[0])
        rows = self.menu_rows()
        labels = [r.text.strip() for r in rows]
        self.assertIn("Edit home screen", labels)
        self.assertFalse([t for t in labels if "Remove" in t], labels)
        # Holding didn't follow the link.
        self.assertEqual(self.browser.current_url.rstrip("/"), self.live_server_url)
        for r in rows + self.browser.find_elements(By.CSS_SELECTOR, ".he-menu .he-seg button"):
            self.assertGreaterEqual(r.size["height"], 48, r.text)
        self.assertEqual(self.js("return document.querySelectorAll('.he-menu').length"), 1)
        next(r for r in rows if r.text.strip() == "Edit home screen").click()
        WebDriverWait(self.browser, 5).until(
            lambda d: d.execute_script("return document.body.classList.contains('hub-editing')"))
        anim = self.js("return getComputedStyle(arguments[0]).animationName", self.tiles()[0])
        still = self.js("return document.body.classList.contains('he-static')")
        self.assertTrue(anim == "he-wig" or still, anim)
        # Flat tiles: no blur behind them, no shadow.
        self.assertEqual(self.js("return getComputedStyle(arguments[0]).backdropFilter", self.tiles()[0]), "none")
        for label in ("Done", "Cancel"):
            self.assertGreaterEqual(self.bar_button(label).size["height"], 48)
        # Done with nothing changed saves nothing.
        self.bar_button("Done").click()
        WebDriverWait(self.browser, 5).until(
            lambda d: not d.execute_script("return document.body.classList.contains('hub-editing')"))
        self.assertEqual(self.js("return window.__saves"), [])
        self.assertEqual(self.js(ORDER), start)
        self.assertFalse(AppSetting.objects.filter(key="home_layout").exists())

    def test_drag_reorder_is_saved_and_survives_a_reload(self):
        self.admin_home()
        self.enter_edit()
        first, third = self.tiles()[0], self.tiles()[2]
        moved = first.get_attribute("data-tile-id")
        self.scripted_move(first, third)
        after = self.js(ORDER)
        self.assertNotEqual(after[0][1][0], moved)
        self.bar_button("Done").click()
        WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return window.__saves.length"))
        self.assertEqual(self.js("return window.__saves")[0][1], 200)
        WebDriverWait(self.browser, 5).until(
            lambda d: not d.execute_script("return document.body.classList.contains('hub-editing')"))
        saved = AppSetting.objects.get(key="home_layout").value
        self.assertIn(moved, [t["id"] for g in saved["groups"] for t in g["tiles"]])
        self.home()
        self.assertEqual(self.js(ORDER), after)

    def test_undo_and_cancel_put_tiles_back_and_save_nothing(self):
        self.admin_home()
        start = self.js(ORDER)
        self.enter_edit()
        tiles = self.tiles()
        self.scripted_move(tiles[0], tiles[2])
        self.assertNotEqual(self.js(ORDER), start)
        self.bar_button("Undo").click()
        self.assertEqual(self.js(ORDER), start)
        tiles = self.tiles()
        self.scripted_move(tiles[0], tiles[2])
        self.bar_button("Cancel").click()
        sheet = WebDriverWait(self.browser, 5).until(
            lambda d: d.find_elements(By.CSS_SELECTOR, ".bdh-sheet"))[0]
        next(b for b in sheet.find_elements(By.CSS_SELECTOR, "button") if b.text.strip() == "Discard").click()
        WebDriverWait(self.browser, 5).until(
            lambda d: not d.execute_script("return document.body.classList.contains('hub-editing')"))
        self.assertEqual(self.js(ORDER), start)
        self.assertEqual(self.js("return window.__saves"), [])
        self.assertFalse(AppSetting.objects.filter(key="home_layout").exists())

    def test_edit_mode_tiles_are_flat_in_every_tile_look(self):
        # The wiggle is only fast enough on the wall screen with no blur or
        # shadow behind the tiles, and each tile look styles them its own way.
        from display.options import HOME_TILES
        self.admin_home()
        for look, _ in HOME_TILES:
            AppSetting.objects.update_or_create(app_id="display", key="home_tiles", defaults={"value": look})
            self.home()
            WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return !!window.hubEdit"))
            self.assertTrue(self.js("return document.body.classList.contains(arguments[0])", "tiles-" + look), look)
            self.js("hubEdit._enter()")
            looks = self.js("""
                return [...document.querySelectorAll('.hub-pane:not([hidden]) .hub-cell[data-tile-id]:not([hidden])')]
                    .map(c => { const s = getComputedStyle(c); return [c.dataset.tileId, s.backdropFilter, s.boxShadow]; });
            """)
            self.assertTrue(looks, look)
            for tile_id, blur, shadow in looks:
                self.assertEqual((blur, shadow), ("none", "none"), f"{look}: {tile_id}")
            self.js("hubEdit._leave()")

    def test_the_wiggle_freezes_while_a_tile_is_dragged(self):
        self.admin_home()
        self.enter_edit()
        if self.js("return document.body.classList.contains('he-static')"):
            self.skipTest("this browser was too slow for the wiggle")
        first, other = self.tiles()[0], self.tiles()[1]
        state = "return getComputedStyle(arguments[0]).animationPlayState"
        self.assertEqual(self.js(state, other), "running")
        self.js("const r = arguments[0].getBoundingClientRect(); hubEdit._drag(arguments[0], r.left + 20, r.top + 20)", first)
        self.assertEqual(self.js(state, other), "paused")
        self.js("hubEdit._drop()")
        self.assertEqual(self.js(state, other), "running")

    @override_settings(HUB_PLUGINS=_full_homepage_plugins() + (SPEAKERS,))
    def test_menu_text_with_a_link_reads_as_one_sentence(self):
        # A sentence with a link in it must wrap as text, at the wall size and on a phone; a flex
        # row lays its text runs out as side-by-side columns.
        self.admin_home()
        plugin = SPEAKERS.id
        AppInstall.objects.create(app_id=plugin, runtime=AppInstall.CONTAINER, port=9150,
                                  upstream="http://127.0.0.1:9250")
        for width, height in ((1920, 1080), (390, 844)):
            self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
                "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False})
            self.home()
            # Any POST waits at the gate, so a hold that ran long can't reach the real endpoint.
            self.js(GATE)
            self.hold(next(c for c in self.tiles() if c.get_attribute("data-plugin") == plugin))
            next(r for r in self.menu_rows() if r.text.strip() == "Uninstall app").click()
            notes = WebDriverWait(self.browser, 5).until(
                lambda d: d.find_elements(By.CSS_SELECTOR, ".he-menu .he-note"))
            # The keep-data note is there before the hold (idle) ...
            self.assertTrue(all(n.is_displayed() for n in notes), width)
            for note in notes:
                link = note.find_element(By.TAG_NAME, "a")
                # A 48 px tall touch area around the link (12 px above and below a 24 px line).
                hit = self.js("""
                    const a = arguments[0], r = a.getBoundingClientRect(), cx = r.left + r.width / 2, cy = r.top + r.height / 2;
                    return [-23, 0, 23].map(dy => { const e = document.elementFromPoint(cx, cy + dy); return !!e && e.closest('a') === a; });
                """, link)
                self.assertEqual(hit, [True, True, True], f"{width}: the link's touch area is under 48 px")
                self.assertIn("underline", self.js("return getComputedStyle(arguments[0]).textDecorationLine", link))
                lines = self.js("""
                    const n = arguments[0], a = arguments[1];
                    const lh = parseFloat(getComputedStyle(n).lineHeight);
                    return {display: getComputedStyle(n).display, rects: a.getClientRects().length,
                            lines: Math.round(n.getBoundingClientRect().height / lh)};
                """, note, link)
                self.assertNotIn("flex", lines["display"], width)
                self.assertEqual(lines["rects"], 1, f"{width}: the link broke across lines")
                self.assertLessEqual(lines["lines"], 3, f"{width}: {lines}")
            # The shared hold (bdh/hold.js), last in the panel: a bar danger hold (96 px on the wall,
            # 76 on a phone) with the #ff9a9a label and outline in both themes, the keep-data note
            # above it while held, solid red on a failure.
            button = self.browser.find_element(By.CSS_SELECTOR, ".he-menu .bdh-hold")
            self.assertTrue(self.js("return arguments[0] === arguments[0].parentElement.lastElementChild", button),
                            f"{width}: something renders under the hold button")
            self.assertEqual(button.get_attribute("data-hold-variant"), "bar")
            self.assertEqual(button.get_attribute("data-hold-ms"), "1500")
            self.assertRegex(button.text.strip(), r"^Uninstall \S")
            name = button.text.strip()[len("Uninstall "):]
            self.assertEqual(button.get_attribute("aria-label"), f"Press and hold to uninstall {name}")
            style = ("const s = getComputedStyle(arguments[0]); "
                     "return [s.color, s.boxShadow, s.backgroundColor, arguments[0].offsetHeight];")
            idle = self.js(style, button)
            self.assertEqual(idle[0], "rgb(255, 154, 154)", width)
            self.assertIn("rgb(255, 154, 154)", idle[1], width)
            self.assertGreaterEqual(idle[3], 96 if width > 600 else 76, width)
            self.js("document.body.classList.add('theme-night')")
            self.assertEqual(self.js(style, button)[0], "rgb(255, 154, 154)", f"{width}: night label")
            self.js("document.body.classList.remove('theme-night')")
            # Nothing else that takes a tap reaches into the hold button: every pixel of it is its own.
            self.assertEqual(self.js(HOLD_HIT, button), {"covered": {}, "outside": 0},
                             f"{width}: the hold button is covered")
            # ... which it would see, down to a small link sitting between where a coarse grid looks
            # (all of its 16 x 24 px; Chrome's hit test can count the edge rows and columns too).
            self.js(HIT_PROBE, button, False)
            try:
                hit = self.js(HOLD_HIT, button)
                self.assertEqual((list(hit["covered"]), hit["outside"]), (["#hold-hit-probe"], 0),
                                 f"{width}: the overlap check can't see a 16 x 24 px link")
                self.assertGreaterEqual(hit["covered"]["#hold-hit-probe"], 16 * 24, width)
            finally:
                self.js(HIT_PROBE, button, True)
            # The note stays while it is held; let go early: a cancel, nothing sent.
            with self.held(button):
                self.wait_state(button, "holding")
                note_shown = notes[0].is_displayed()
            self.assertTrue(note_shown, width)
            self.wait_state(button, "idle")
            self.assertEqual(self.js("return window.__posts.length"), 0, width)
            self.js("bdh.hold.state(arguments[0], 'err', {label: 'Not uninstalled', reset: 0})", button)
            self.assertEqual(self.js(style, button)[2], "rgb(185, 28, 28)")
        self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
            "width": 1920, "height": 1080, "deviceScaleFactor": 1, "mobile": False})

    def test_guests_get_no_menu_and_no_browser_menu(self):
        self.home()
        self.assertFalse(self.js("return !!window.hubEdit || !!document.getElementById('hub-edit-data')"))
        cell = self.tiles()[0]
        with self.held(cell):
            time.sleep(0.8)
            self.assertEqual(self.js("return document.querySelectorAll('.he-menu').length"), 0)
        self.home()
        cell = self.tiles()[0]
        blocked = self.js("""
            const e = new MouseEvent('contextmenu', {bubbles: true, cancelable: true});
            arguments[0].dispatchEvent(e);
            return e.defaultPrevented;
        """, cell)
        self.assertTrue(blocked)
        self.assertEqual(self.js("return getComputedStyle(arguments[0]).userSelect", cell), "none")

    # --- results that arrive late, pop-ups, touch ------------------------------------------

    def editing(self):
        return self.js("return document.body.classList.contains('hub-editing')")

    def test_a_late_size_result_leaves_the_edit_draft_alone(self):
        # Only the newest draft's result may change the screen: a size change outside edit
        # mode that fails after edit mode began must not resize the tile or speak up.
        self.admin_home()
        self.js(GATE)
        cell = self.tiles()[0]
        self.hold(cell)
        self.menu_rows()
        seg = next(b for b in self.browser.find_elements(By.CSS_SELECTOR, ".he-menu .he-seg button")
                   if b.get_attribute("aria-pressed") == "false")
        seg.click()
        WebDriverWait(self.browser, 5).until(lambda d: d.execute_script("return window.__gate.length"))
        size = cell.get_attribute("data-size")
        self.js("hubEdit._enter()")
        self.js("window.__gate.shift()(500)")
        time.sleep(0.8)
        self.assertTrue(self.editing())
        self.assertEqual(cell.get_attribute("data-size"), size)
        self.assertEqual(self.js("return [...document.querySelectorAll('.bdh-toast')].map(t => t.textContent)"), [])
        self.js("hubEdit._leave()")

    def test_a_popup_takes_the_draft_and_holds_off_a_pending_reload(self):
        # bdh:alert-show fires before the pop-up is open. Ending edit mode must not let a
        # reload that was waiting for it run under the pop-up, and the draft is saved as is.
        self.admin_home()
        self.enter_edit()
        tiles = self.tiles()
        moved = tiles[0].get_attribute("data-tile-id")
        self.scripted_move(tiles[0], tiles[2])
        after = self.js(ORDER)
        self.js("window.__alive = 1; hubEdit.requestReload()")
        time.sleep(1.2)
        self.assertEqual(self.js("return window.__alive"), 1, "a reload ran during edit mode")
        self.js("document.dispatchEvent(new CustomEvent('bdh:alert-show', {detail: {key: 'test'}}))")
        self.assertFalse(self.editing())
        WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return window.__saves.length"))
        self.assertEqual(self.js("return window.__saves")[0][1], 200)
        time.sleep(2.5)  # the deferred reload checks once a second
        self.assertEqual(self.js("return window.__alive"), 1, "the page reloaded under the pop-up")
        saved = AppSetting.objects.get(key="home_layout").value
        group = next(g for g in saved["groups"] if g["key"] == after[0][0])
        self.assertEqual([t["id"] for t in group["tiles"] if t["id"] in after[0][1]], after[0][1])
        self.assertIn(moved, after[0][1])
        self.js("document.dispatchEvent(new CustomEvent('bdh:alert-close'))")
        WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return window.__alive") is None)

    def test_a_guest_view_change_waits_for_editing_to_end(self):
        # #469's view poll reloads the page when the set of apps changes. Under someone
        # editing it must wait, however long they've been still, then reload once the
        # draft is saved.
        self.admin_home()
        self.enter_edit()
        tiles = self.tiles()
        moved = tiles[0].get_attribute("data-tile-id")
        self.scripted_move(tiles[0], tiles[2])
        after = self.js(ORDER)
        self.js("""
            window.__alive = 1;
            const viewUrl = arguments[0];
            const apps = [...new Set([...document.querySelectorAll('.hub-tile[data-plugin]')]
                .map(t => t.getAttribute('data-plugin')))];
            const real = window.fetch;
            window.fetch = function (url, opts) {
                if (String(url).indexOf(viewUrl) >= 0) return Promise.resolve(new Response(
                    JSON.stringify({sig: 'changed', apps: apps}), {status: 200, headers: {'Content-Type': 'application/json'}}));
                return real.apply(this, arguments);
            };
            hubViewPoll();
        """, reverse("hub_view"))
        time.sleep(12)  # past the poll's 10 s idle rule
        self.assertEqual(self.js("return window.__alive"), 1, "the view poll reloaded during edit mode")
        self.assertTrue(self.editing())
        self.assertEqual(self.js("return document.querySelectorAll('.hub-tile.is-gone').length"), 0)
        self.js("arguments[0].click()", self.bar_button("Done"))
        WebDriverWait(self.browser, 15).until(lambda d: d.execute_script("return window.__alive") is None)
        saved = AppSetting.objects.get(key="home_layout").value
        group = next(g for g in saved["groups"] if g["key"] == after[0][0])
        self.assertEqual([t["id"] for t in group["tiles"] if t["id"] in after[0][1]], after[0][1])
        self.assertIn(moved, after[0][1])

    def test_keep_mine_shows_the_layout_the_server_saved(self):
        # The saved layout can differ from the draft (new tiles merged in, removed ones dropped):
        # after Keep mine the page must match what was saved, not what was posted.
        from hub import layout_store
        self.admin_home()
        self.enter_edit()
        tiles = self.tiles()
        self.scripted_move(tiles[0], tiles[2])
        # Someone else saves in the meantime (same groups, so Keep mine is offered).
        cfg = self.js("return JSON.parse(document.getElementById('hub-edit-data').textContent)")
        groups = [{"key": g["key"], "title": g.get("title", ""), "tiles": [dict(t) for t in g["tiles"]]}
                  for g in cfg["layout"]["groups"]]
        last = next(g for g in reversed(groups) if g["tiles"])["tiles"][-1]
        last["size"] = "l" if last["size"] != "l" else "s"
        layout_store.write(cfg["rev"], {"groups": groups})
        # What the server answers to Keep mine, changed the way its clean-up could change it.
        self.js("""
            const real = window.fetch;
            window.fetch = function (url, opts) {
                return real.apply(this, arguments).then(r => {
                    if (!(opts && opts.method === 'POST') || r.status !== 200) return r;
                    return r.json().then(d => {
                        const ids = new Set([...document.querySelectorAll('.hub-cell[data-tile-id]:not([hidden])')]
                            .map(c => c.dataset.tileId));
                        const g = d.layout.groups.find(g => g.tiles.filter(t => ids.has(t.id)).length >= 2);
                        const shown = g.tiles.map((t, i) => [t, i]).filter(x => ids.has(x[0].id));
                        const [a, b] = [shown[0][1], shown[1][1]];
                        [g.tiles[a], g.tiles[b]] = [g.tiles[b], g.tiles[a]];
                        g.tiles[a].size = g.tiles[a].size === 'l' ? 's' : 'l';
                        window.__patched = d.layout;
                        return new Response(JSON.stringify(d), {status: 200, headers: {'Content-Type': 'application/json'}});
                    });
                });
            };
        """)
        self.bar_button("Done").click()
        sheet = WebDriverWait(self.browser, 10).until(lambda d: d.find_elements(By.CSS_SELECTOR, ".bdh-sheet"))[0]
        next(b for b in sheet.find_elements(By.CSS_SELECTOR, "button") if b.text.strip() == "Keep my layout").click()
        WebDriverWait(self.browser, 10).until(lambda d: not d.execute_script(
            "return document.body.classList.contains('hub-editing')"))
        time.sleep(0.5)
        on_page = self.js("""
            return Object.fromEntries([...document.querySelectorAll('.hub-pane .hub-cell[data-tile-id]:not([hidden])')]
                .map(c => [c.dataset.tileId, [c.closest('.hub-pane').dataset.group, c.dataset.size]]));
        """)
        order = {g: ids for g, ids in self.js(ORDER)}
        for g in self.js("return window.__patched.groups"):
            want = [t["id"] for t in g["tiles"] if t["id"] in on_page and t["id"] != "hub:lodge"]
            self.assertEqual(order.get(g["key"], []), want, g["key"])
            for t in g["tiles"]:
                if t["id"] in on_page:
                    self.assertEqual(on_page[t["id"]][1], t["size"], t["id"])

    def touch(self, kind, x=0, y=0):
        point = self.arm_if_hold((x, y) if kind == "touchStart" else None)
        if point is not None:
            x, y = point  # the point the guard probed, exactly
        points = [] if kind in ("touchEnd", "touchCancel") else [{"x": x, "y": y, "id": 1}]
        self.browser.execute_cdp_cmd("Input.dispatchTouchEvent", {"type": kind, "touchPoints": points})
        self.finger_down = bool(points)  # for a cleanup that lets go (test_holds_ui lift_inputs)

    def test_touches_raise_no_errors_and_a_touch_hold_works(self):
        # Every touch on the page ends in the editor's touchend listener, most of them with no
        # hold at all. A real finger: a tap off the tiles, then a hold that keeps holding.
        self.admin_home()
        self.js("window.__errs = []; window.addEventListener('error', e => window.__errs.push(String(e.message)));")
        self.browser.execute_cdp_cmd("Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 5})
        try:
            spot = self.js("const r = document.querySelector('.hub-pane h2').getBoundingClientRect();"
                           "return [r.left + 10, r.top + r.height / 2];")
            self.touch("touchStart", *spot)
            self.touch("touchEnd")
            self.assertEqual(self.js("return window.__errs"), [])
            r = self.tiles()[0].rect
            x, y = r["x"] + r["width"] / 2, r["y"] + r["height"] / 2
            self.touch("touchStart", x, y)
            time.sleep(0.8)
            self.assertEqual(self.js("return document.querySelectorAll('.he-menu').length"), 1)
            time.sleep(0.7)  # keep holding past 1.2 s: edit mode with the tile picked up
            self.assertTrue(self.js("return !!document.querySelector('.he-drag')"))
            self.touch("touchEnd")
            WebDriverWait(self.browser, 3).until(lambda d: not d.execute_script(
                "return !!document.querySelector('.he-drag')"))
            self.assertTrue(self.editing())
            self.assertEqual(self.js("return window.__errs"), [])
            self.assertEqual(self.browser.current_url.rstrip("/"), self.live_server_url)
        finally:
            self.browser.execute_cdp_cmd("Emulation.setTouchEmulationEnabled", {"enabled": False})
            self.js("window.hubEdit && hubEdit._leave()")

    def test_wall_sizes_outline_section_pill_and_focus_ring(self):
        self.admin_home()
        self.hold(self.tiles()[0])
        self.menu_rows()
        foot = self.browser.find_elements(By.CSS_SELECTOR, ".he-menu .he-foot")
        for f in foot:
            self.assertGreaterEqual(self.js("return parseFloat(getComputedStyle(arguments[0]).fontSize)", f), 18)
        ActionChains(self.browser).send_keys("\ue00c").perform()  # Escape
        self.js("document.querySelector('.he-scrim') && document.querySelector('.he-scrim').click()")
        self.enter_edit()
        sub = self.browser.find_element(By.CSS_SELECTOR, ".he-bar-sub.is-long")
        self.assertGreaterEqual(self.js("return parseFloat(getComputedStyle(arguments[0]).fontSize)", sub), 18)
        # An unbroken 2 px accent ring, not a 1 px border.
        ring = self.js("const s = getComputedStyle(arguments[0]);"
                       "return [s.outlineStyle, s.outlineWidth, s.outlineColor, s.borderTopColor, s.boxShadow];",
                       self.tiles()[0])
        night = self.js("return document.body.classList.contains('theme-night')")
        accent = "rgb(242, 166, 90)" if night else "rgb(91, 164, 230)"
        self.assertEqual(ring, ["solid", "2px", accent, "rgba(0, 0, 0, 0)", "none"])
        # The pill of the section in view is lit, and follows the scroll.
        active = "return [...document.querySelectorAll('.he-pills button[data-key]')].map(b => b.classList.contains('is-active'))"
        pills = self.js(active)
        if len(pills) > 1 and self.js("const v = document.getElementById('hub-view'); return v.scrollWidth > v.clientWidth + 4"):
            self.assertEqual(pills[0], True)
            self.assertEqual(sum(pills), 1)
            self.js("const v = document.getElementById('hub-view'); v.scrollTo({left: v.scrollWidth})")
            WebDriverWait(self.browser, 3).until(lambda d: d.execute_script(active)[-1])
            self.assertEqual(sum(self.js(active)), 1)
        # The default sheet button shows its ring when the sheet gives it focus (a headless
        # window never has system focus, so :focus would never match without this).
        self.browser.execute_cdp_cmd("Emulation.setFocusEmulationEnabled", {"enabled": True})
        tiles = self.tiles()
        self.scripted_move(tiles[0], tiles[2])
        self.bar_button("Cancel").click()
        WebDriverWait(self.browser, 5).until(lambda d: d.find_elements(By.CSS_SELECTOR, ".bdh-sheet"))
        focused = self.js("const b = document.activeElement; const s = getComputedStyle(b);"
                          "return [b.textContent.trim(), s.outlineStyle, s.outlineWidth];")
        self.browser.execute_cdp_cmd("Emulation.setFocusEmulationEnabled", {"enabled": False})
        self.assertEqual(focused, ["Keep editing", "solid", "3px"])

    def test_dragging_to_the_edge_scrolls_on_the_wall_and_on_a_phone(self):
        # The wall view snaps to sections (which pulled every step back) and a phone
        # scrolls the body, not the window (so window.scrollBy did nothing).
        self.admin_home()
        where = ("const v = document.getElementById('hub-view');"
                 "return [v.scrollLeft, document.body.scrollTop + document.documentElement.scrollTop];")
        try:
            for width, height, mobile, axis in ((1200, 800, False, 0), (390, 844, True, 1)):
                self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
                    "width": width, "height": height, "deviceScaleFactor": 1, "mobile": mobile})
                self.home()
                WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return !!window.hubEdit"))
                self.assertTrue(self.js(
                    "const v = document.getElementById('hub-view'), b = document.body, e = document.scrollingElement;"
                    "return arguments[0] ? Math.max(b.scrollHeight - b.clientHeight, e.scrollHeight - e.clientHeight) > 40"
                    "                    : v.scrollWidth > v.clientWidth + 40;", axis), f"{width} px: nothing to scroll")
                self.js("hubEdit._enter()")
                before = self.js(where)
                self.js("const a = arguments[0], r = a.getBoundingClientRect();"
                        "hubEdit._drag(a, r.left + r.width / 2, r.top + r.height / 2);"
                        "arguments[1] ? hubEdit._move(innerWidth / 2, innerHeight - 20) : hubEdit._move(innerWidth - 20, innerHeight / 2);",
                        self.tiles()[0], axis)
                time.sleep(1.0)
                after = self.js(where)
                self.js("hubEdit._drop(); hubEdit._leave()")
                self.assertGreater(after[axis], before[axis] + 20, f"{width} px: {before} -> {after}")
        finally:
            self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
                "width": 1920, "height": 1080, "deviceScaleFactor": 1, "mobile": False})

    # --- uninstall: one deliberate hold, one purge -----------------------------------------

    def uninstall_panel(self):
        self.hold(next(c for c in self.tiles() if c.get_attribute("data-plugin") == SPEAKERS.id))
        next(r for r in self.menu_rows() if r.text.strip() == "Uninstall app").click()
        button = WebDriverWait(self.browser, 5).until(
            lambda d: d.find_elements(By.CSS_SELECTOR, ".he-menu .bdh-hold"))[0]
        return button, self.browser.find_element(By.CSS_SELECTOR, ".he-menu .he-note")

    @override_settings(HUB_PLUGINS=_full_homepage_plugins() + (SPEAKERS,))
    def test_an_uninstall_posts_once_and_only_for_a_full_hold(self):
        from unittest.mock import patch

        self.admin_home()
        AppInstall.objects.create(app_id=SPEAKERS.id, runtime=AppInstall.CONTAINER, port=9150,
                                  upstream="http://127.0.0.1:9250")
        self.home()
        WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return !!window.hubEdit"))
        self.js(GATE)
        posts = lambda: self.js("return window.__posts.filter(u => u.includes('/uninstall/')).length")  # noqa: E731
        # Opening the panel with a long press on its row sends nothing (only the busy check, a GET).
        self.hold(next(c for c in self.tiles() if c.get_attribute("data-plugin") == SPEAKERS.id))
        row = next(r for r in self.menu_rows() if r.text.strip() == "Uninstall app")
        self.press(row, 2.0)
        button = WebDriverWait(self.browser, 5).until(
            lambda d: d.find_elements(By.CSS_SELECTOR, ".he-menu .bdh-hold"))[0]
        note = self.browser.find_element(By.CSS_SELECTOR, ".he-menu .he-note")
        self.assertEqual(posts(), 0)
        # A hold let go early is a cancel.
        self.press(button, 0.6)
        self.wait_state(button, "idle")
        time.sleep(0.3)  # long enough for a stray POST to show
        self.assertEqual(posts(), 0)
        self.assertTrue(note.is_displayed())
        # A full hold sends exactly one; holding again while it runs sends nothing.
        self.press(button, 1.9)
        WebDriverWait(self.browser, 3).until(lambda d: posts() == 1)
        self.wait_state(button, "pending")
        self.assertFalse(note.is_displayed(), "the keep-data note shows while uninstalling")
        self.press(button, 1.9)
        time.sleep(0.3)
        self.assertEqual(posts(), 1)
        # It failed: the note is back and a new full hold is the second POST.
        self.js("window.__gate.shift()(502, {code: 'failed', detail: 'x'})")
        self.wait_state(button, "err")
        self.assertTrue(note.is_displayed())
        self.press(button, 1.9)
        WebDriverWait(self.browser, 3).until(lambda d: posts() == 2)
        self.assertFalse(note.is_displayed())
        self.js("window.__gate.shift()(200, {ok: true, purged_data: false})")
        self.wait_state(button, "maybe")
        self.assertFalse(note.is_displayed(), "the keep-data note shows after a 'maybe'")
        # Through the real endpoint: one hold, one uninstall, with the data.
        with patch("hub_settings.apps_views.uninstall_app", return_value={"purged_data": True}) as uninstall:
            self.home()
            WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return !!window.hubEdit"))
            self.js(SPY)
            button, note = self.uninstall_panel()
            self.press(button, 1.9)
            self.wait_state(button, "ok", timeout=5)
            self.assertFalse(note.is_displayed(), "the keep-data note shows after an uninstall")
            WebDriverWait(self.browser, 5).until(lambda d: d.execute_script("return window.__saves.length"))
        uninstall.assert_called_once_with(SPEAKERS.id, purge=True)
        self.assertEqual([s[1] for s in self.js("return window.__saves")], [200])

    @override_settings(HUB_PLUGINS=_full_homepage_plugins() + (SPEAKERS,))
    def test_uninstall_panel_results_say_what_happened(self):
        # The C4 copy (ui-surfaces rule 11): the result is on the button (label and one sub line),
        # a toast repeats it, and an app that is busy before the hold says so on a disabled button.
        self.admin_home()
        AppInstall.objects.create(app_id=SPEAKERS.id, runtime=AppInstall.CONTAINER, port=9150,
                                  upstream="http://127.0.0.1:9250")
        read = """
            const b = arguments[0], l = b.querySelector('.lbl'), s = b.querySelector('.sub');
            const n = document.querySelector('.he-menu .he-note');
            const t = [...document.querySelectorAll('.bdh-toast')].map(t => [t.className, t.textContent.trim()]);
            return [l ? l.textContent.trim() : '', s ? s.textContent.trim() : '', t,
                    !!n && n.isConnected && !!n.getClientRects().length];
        """
        answers = (
            (502, {"code": "failed"}, "err", "Not uninstalled", "Try again in a minute.",
             ("tone-error", "Couldn\u2019t uninstall {n}. Try again in a minute.")),
            (409, {"code": "busy"}, "err", "Not uninstalled", "It\u2019s updating. Try again soon.", None),
            (200, {"ok": True, "purged_data": False}, "maybe", "Uninstalled", "Its data is still on the hub",
             ("tone-warning", "{n} was uninstalled, but its data couldn\u2019t be deleted, so it\u2019s still on the hub.")),
            (200, {"ok": True, "purged_data": True}, "ok", "Uninstalled", "", ("tone-success", "{n} uninstalled")),
        )
        for status, body, state, label, sub, toast in answers:
            with self.subTest(status=status, body=body):
                self.home()
                WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return !!window.hubEdit"))
                self.js(GATE)
                button, _note = self.uninstall_panel()
                name = button.text.strip()[len("Uninstall "):]
                time.sleep(0.4)
                self.press(button, 1.9)
                WebDriverWait(self.browser, 3).until(lambda d: self.js("return window.__gate.length"))
                self.wait_state(button, "pending")
                got = self.js(read, button)
                self.assertEqual(got[:2], ["Uninstalling\u2026", ""])
                self.assertFalse(got[3], "the keep-data note shows while uninstalling")
                self.js("window.__gate.shift()(arguments[0], arguments[1])", status, body)
                self.wait_state(button, state)
                got = self.js(read, button)
                self.assertEqual(got[:2], [label, sub])
                self.assertEqual(got[3], state == "err", "the keep-data note is back only on a failure")
                if toast:
                    self.assertEqual(len(got[2]), 1, got[2])
                    self.assertIn(toast[0], got[2][0][0])
                    self.assertEqual(got[2][0][1], toast[1].format(n=name))
                if state == "err":
                    # A failure goes back to "Uninstall <App>" by itself, note and all, ready to retry.
                    self.wait_state(button, "idle", timeout=7)
                    got = self.js(read, button)
                    self.assertEqual(got[:2], [f"Uninstall {name}", ""])
                    self.assertTrue(got[3], "the keep-data note isn't back after a failure")
                    self.assertTrue(button.is_enabled())
                    self.assertEqual(self.ax_name(button), f"Press and hold to uninstall {name}")
                else:
                    # Uninstalled (data deleted or kept): the result shows briefly, then the panel
                    # closes and the toast stays with the detail.
                    WebDriverWait(self.browser, 2, poll_frequency=0.05).until(
                        lambda d: not d.find_elements(By.CSS_SELECTOR, ".he-menu"))
                    toasts = self.js("return [...document.querySelectorAll('.bdh-toast')].map(t => t.textContent.trim())")
                    self.assertEqual(toasts, [toast[1].format(n=name)])
        # On a phone the menu is a bottom sheet: the failure's toast must not land on the hold,
        # so holding again right away retries.
        self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
            "width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": False})
        self.home()
        WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return !!window.hubEdit"))
        self.js(GATE)
        button, _note = self.uninstall_panel()
        time.sleep(0.4)
        self.press(button, 1.9)
        WebDriverWait(self.browser, 3).until(lambda d: self.js("return window.__gate.length"))
        self.js("window.__gate.shift()(502, {code: 'failed'})")
        WebDriverWait(self.browser, 3).until(lambda d: button.get_attribute("data-hold") == "err")
        time.sleep(0.4)
        self.assertFalse(self.js("""
            const a = document.querySelector('.bdh-toast').getBoundingClientRect();
            const b = document.querySelector('.he-menu').getBoundingClientRect();
            return a.bottom > b.top && a.top < b.bottom;
        """), "the toast covers the menu sheet")
        self.press(button, 1.9)
        WebDriverWait(self.browser, 3).until(lambda d: self.js("return window.__gate.length"))
        self.js("window.__gate.shift()(502, {code: 'failed'})")
        self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
            "width": 1920, "height": 1080, "deviceScaleFactor": 1, "mobile": False})
        # Busy before the hold: disabled, and the label is the reason.
        self.home()
        WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return !!window.hubEdit"))
        self.js("""
            const real = window.fetch;
            window.fetch = function (url, opts) {
                if (String(url).includes('/uninstall/') && !(opts && opts.method === 'POST'))
                    return Promise.resolve(new Response('{"busy": true}', {status: 200,
                        headers: {'Content-Type': 'application/json'}}));
                return real.apply(this, arguments);
            };
        """)
        button, _note = self.uninstall_panel()
        WebDriverWait(self.browser, 3).until(lambda d: not button.is_enabled())
        got = self.js(read, button)
        self.assertEqual(got[:2], ["Updating", "Try again in a minute."])
        self.assertRegex(self.ax_name(button), r"^\S.* is updating$")
        self.assertEqual(self.ax_name(button), button.get_attribute("aria-label"))

    @override_settings(HUB_PLUGINS=_full_homepage_plugins() + (SPEAKERS,))
    def test_the_leftover_data_toast_action_is_a_pill_under_the_text_on_a_phone(self):
        # #477 (UX): kept data the card lists: the warning toast's "Leftover data" goes there. It is
        # a pill (no underline) at both widths; on a phone it sits under the text, full width, 48 px.
        self.admin_home()
        AppInstall.objects.create(app_id=SPEAKERS.id, runtime=AppInstall.CONTAINER, port=9150,
                                  upstream="http://127.0.0.1:9250")
        read = """
            const t = document.querySelector('.bdh-toast'), a = t && t.querySelector('.bdh-toast-act');
            if (!a) return null;
            const s = t.querySelector('.bdh-toast-text').getBoundingClientRect(), r = a.getBoundingClientRect();
            const tr = t.getBoundingClientRect(), cs = getComputedStyle(t);
            return {label: a.textContent, line: getComputedStyle(a).textDecorationLine,
                    below: r.top >= s.bottom - 0.5, height: r.height,
                    full: r.width >= t.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight) - 1};
        """
        for width, height in ((390, 844), (1920, 1080)):
            with self.subTest(width=width):
                self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
                    "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False})
                self.home()
                WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return !!window.hubEdit"))
                self.js(GATE)
                button, _note = self.uninstall_panel()
                time.sleep(0.4)
                self.press(button, 1.9)
                WebDriverWait(self.browser, 3).until(lambda d: self.js("return window.__gate.length"))
                self.js("window.__gate.shift()(200, {ok: true, purged_data: false, "
                        "leftover_url: '/settings/apps/#leftover-data'})")
                WebDriverWait(self.browser, 5).until(lambda d: self.js(read))
                got = self.js(read)
                self.assertEqual(got["label"], "Leftover data")
                self.assertEqual(got["line"], "none")
                if width < 600:
                    self.assertTrue(got["below"], got)
                    self.assertTrue(got["full"], got)
                    self.assertGreaterEqual(got["height"], 48)
                else:
                    self.assertFalse(got["below"], got)  # the wall keeps it beside the text
        self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
            "width": 1920, "height": 1080, "deviceScaleFactor": 1, "mobile": False})

    @override_settings(HUB_PLUGINS=_full_homepage_plugins() + (SPEAKERS,))
    def test_the_uninstall_hold_reads_uninstall_and_tells_screen_readers_to_hold(self):
        # UX ruling: the button shows "Uninstall <App>" only; "Press and hold to uninstall <App>" is
        # its accessible name, for screen readers, and nowhere on screen.
        self.admin_home()
        AppInstall.objects.create(app_id=SPEAKERS.id, runtime=AppInstall.CONTAINER, port=9150,
                                  upstream="http://127.0.0.1:9250")
        for width, height in ((1920, 1080), (390, 844)):
            self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
                "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False})
            self.home()
            WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return !!window.hubEdit"))
            button, _note = self.uninstall_panel()
            time.sleep(0.4)
            self.assertRegex(button.text.strip(), r"^Uninstall \S")
            name = button.text.strip()[len("Uninstall "):]
            self.assertEqual(self.ax_name(button), f"Press and hold to uninstall {name}", width)
            shown = self.js("return document.querySelector('.he-menu').innerText")
            self.assertNotIn("hold", shown.lower(), f"{width}: a hold instruction is on screen")
        self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
            "width": 1920, "height": 1080, "deviceScaleFactor": 1, "mobile": False})

    # --- nothing changes the draft while its save is out ---------------------------------

    def test_drag_resize_and_undo_wait_for_a_save_in_flight(self):
        self.admin_home()
        self.enter_edit()
        tiles = self.tiles()
        self.scripted_move(tiles[0], tiles[2])
        after = self.js(ORDER)
        self.js(GATE)
        self.bar_button("Done").click()
        WebDriverWait(self.browser, 5).until(lambda d: d.execute_script("return window.__gate.length"))
        self.assertEqual(self.js("return hubEdit._saving()"), [True, False])
        tiles = self.tiles()
        # A drag (scripted and by hand), a tap for the size menu, Undo, Cancel and Escape do nothing.
        self.js("hubEdit._drag(arguments[0], 10, 10)", tiles[1])
        self.assertFalse(self.js("return !!document.querySelector('.he-drag')"))
        with self.held(tiles[1]):
            time.sleep(0.8)
            ActionChains(self.browser).move_by_offset(200, 0).perform()
        self.assertFalse(self.js("return !!document.querySelector('.he-drag')"))
        tiles[1].click()
        time.sleep(0.3)
        self.assertEqual(self.js("return document.querySelectorAll('.he-menu').length"), 0)
        self.assertFalse(self.bar_button("Undo").is_enabled())
        self.assertFalse(self.bar_button("Cancel").is_enabled())
        self.js("arguments[0].click()", self.bar_button("Undo"))
        self.js("arguments[0].click()", self.bar_button("Cancel"))
        ActionChains(self.browser).send_keys("\ue00c").perform()  # Escape
        time.sleep(0.3)
        self.assertEqual(self.js("return document.querySelectorAll('.bdh-sheet').length"), 0)
        self.assertEqual(self.js(ORDER), after)
        self.assertEqual(self.js("return [window.__gate.length, hubEdit._saving()]"), [1, [True, False]])
        self.assertTrue(self.js("return document.body.classList.contains('he-saving')"))
        # It lands: out of edit mode, with what was on screen when Done was tapped.
        self.js("window.__gate.shift()()")
        WebDriverWait(self.browser, 10).until(lambda d: not self.editing())
        self.assertEqual(self.js(ORDER), after)
        saved = AppSetting.objects.get(key="home_layout").value
        for key, ids in after:
            group = next(g for g in saved["groups"] if g["key"] == key)
            self.assertEqual([t["id"] for t in group["tiles"] if t["id"] in ids], ids)
        # Outside edit mode too: while a size change is saving, another tile's sizes are off.
        tiles = self.tiles()
        self.hold(tiles[0])
        self.menu_rows()
        next(b for b in self.browser.find_elements(By.CSS_SELECTOR, ".he-menu .he-seg button")
             if b.get_attribute("aria-pressed") == "false").click()
        WebDriverWait(self.browser, 5).until(lambda d: d.execute_script("return window.__gate.length"))
        ActionChains(self.browser).send_keys("\ue00c").perform()
        WebDriverWait(self.browser, 3).until(lambda d: not d.find_elements(By.CSS_SELECTOR, ".he-menu"))
        self.hold(tiles[1])
        self.menu_rows()
        seg = self.browser.find_elements(By.CSS_SELECTOR, ".he-menu .he-seg button")
        self.assertTrue(seg and not any(b.is_enabled() for b in seg))
        size = tiles[1].get_attribute("data-size")
        self.js("arguments[0].click()", next(b for b in seg if b.get_attribute("aria-pressed") == "false"))
        self.assertEqual(tiles[1].get_attribute("data-size"), size)
        self.assertEqual(self.js("return window.__gate.length"), 1)
        self.js("window.__gate.shift()()")
        WebDriverWait(self.browser, 5).until(lambda d: not d.execute_script("return hubEdit._saving()[0]"))
        self.assertTrue(all(b.is_enabled() for b in self.browser.find_elements(By.CSS_SELECTOR, ".he-menu .he-seg button")))

    # --- leaving without anyone there: idle, pop-ups, losing admin --------------------------

    def moved_draft(self):
        self.enter_edit()
        tiles = self.tiles()
        self.scripted_move(tiles[0], tiles[2])
        return self.js(ORDER)

    def assert_saved(self, order):
        saved = AppSetting.objects.get(key="home_layout").value
        for key, ids in order:
            group = next(g for g in saved["groups"] if g["key"] == key)
            self.assertEqual([t["id"] for t in group["tiles"] if t["id"] in ids], ids, key)

    def test_idle_exit_saves_before_a_reload_that_was_waiting(self):
        # Leaving edit mode is where a waiting reload runs: the idle save must already be out,
        # or the page reloads first and the draft is lost.
        self.admin_home()
        after = self.moved_draft()
        self.js(GATE)
        self.js("window.__alive = 1; hubEdit.requestReload()")
        time.sleep(1.2)
        self.assertEqual(self.js("return window.__alive"), 1, "a reload ran during edit mode")
        self.js("hubEdit._idle()")
        self.assertFalse(self.editing())
        self.assertEqual(self.js("return [window.__gate.length, window.__alive]"), [1, 1])
        time.sleep(2.5)  # the deferred reload checks once a second; it waits for the save
        self.assertEqual(self.js("return window.__alive"), 1, "the page reloaded before the idle save landed")
        self.js("window.__gate.shift()()")
        WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return window.__alive") is None)
        self.assert_saved(after)

    def test_idle_exit_adopts_a_done_that_is_still_saving(self):
        self.admin_home()
        after = self.moved_draft()
        self.js(GATE)
        self.bar_button("Done").click()
        WebDriverWait(self.browser, 5).until(lambda d: d.execute_script("return window.__gate.length"))
        self.js("hubEdit._idle()")
        self.assertFalse(self.editing())
        self.assertEqual(self.js("return [window.__posts.length, hubEdit._saving()]"), [1, [True, False]])
        self.js("window.__gate.shift()()")
        WebDriverWait(self.browser, 10).until(lambda d: not d.execute_script("return hubEdit._saving()[0]"))
        time.sleep(0.5)
        self.assertEqual(self.js("return window.__posts.length"), 1, "the draft was posted twice")
        self.assertFalse(self.editing())
        self.assertEqual(self.js(ORDER), after)
        self.assert_saved(after)
        self.assertEqual(self.js("return [...document.querySelectorAll('.bdh-toast.tone-warning')].length"), 0)

    def test_losing_admin_drops_a_save_in_flight_and_a_late_answer(self):
        # Done is out, a pop-up adopts it and holds reloads off, then the viewer stops being an
        # admin: the screen goes back to the saved layout at once, and the late answer (even a
        # 200) can't bring the draft back or end in a toast. The page reloads when the pop-up goes.
        self.admin_home()
        start = self.js(ORDER)
        after = self.moved_draft()
        self.assertNotEqual(after, start)
        self.js(GATE)
        self.bar_button("Done").click()
        WebDriverWait(self.browser, 5).until(lambda d: d.execute_script("return window.__gate.length"))
        self.js("window.__alive = 1;"
                "document.dispatchEvent(new CustomEvent('bdh:alert-show', {detail: {key: 'test'}}))")
        self.assertFalse(self.editing())
        self.assertEqual(self.js("return window.__posts.length"), 1)
        self.js("hubEdit.statusSeen({can_edit: false})")
        time.sleep(0.4)
        self.assertEqual(self.js(ORDER), start)
        layout = [{"key": k, "tiles": [{"id": i, "size": "m"} for i in ids]} for k, ids in after]
        self.js("window.__gate.shift()(200, {rev: 'late', known: 'x', layout: {groups: arguments[0]},"
                " removed: [], added: []})", layout)
        time.sleep(1.5)
        self.assertEqual(self.js(ORDER), start)
        self.assertFalse(self.editing())
        self.assertEqual(self.js("return document.querySelectorAll('.bdh-toast').length"), 0)
        self.assertEqual(self.js("return window.__alive"), 1, "the page reloaded under the pop-up")
        self.assertFalse(AppSetting.objects.filter(key="home_layout").exists())
        self.js("document.dispatchEvent(new CustomEvent('bdh:alert-close'))")
        WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return window.__alive") is None)

    # --- Keep mine after apps came and went --------------------------------------------------

    @override_settings(HUB_PLUGINS=_full_homepage_plugins() + (SPEAKERS,))
    def test_keep_mine_after_an_install_and_an_uninstall_matches_the_saved_tiles(self):
        from hub import layout_store

        self.admin_home()
        speakers = next(c.get_attribute("data-tile-id") for c in self.tiles()
                        if c.get_attribute("data-plugin") == SPEAKERS.id)
        after = self.moved_draft()
        # Meanwhile Speakers is uninstalled, New is installed and someone saves elsewhere.
        # (``_full_homepage_plugins()`` copies the plugins in force, Speakers included.)
        from django.conf import settings
        swap = override_settings(HUB_PLUGINS=tuple(
            s for s in settings.HUB_PLUGINS if s.id != SPEAKERS.id) + (NEWAPP,))
        swap.enable()
        try:
            cfg = self.js("return JSON.parse(document.getElementById('hub-edit-data').textContent)")
            groups = [{"key": g["key"], "title": g.get("title", ""), "tiles": [dict(t) for t in g["tiles"]]}
                      for g in cfg["layout"]["groups"]]
            last = next(g for g in reversed(groups) if g["tiles"])["tiles"][-1]
            last["size"] = "l" if last["size"] != "l" else "s"
            layout_store.write(cfg["rev"], {"groups": groups})
            self.js("window.__alive = 1")
            self.bar_button("Done").click()
            sheet = WebDriverWait(self.browser, 10).until(lambda d: d.find_elements(By.CSS_SELECTOR, ".bdh-sheet"))[0]
            next(b for b in sheet.find_elements(By.CSS_SELECTOR, "button") if b.text.strip() == "Keep my layout").click()
            # New isn't on this page yet: it reloads to draw it.
            WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return window.__alive") is None)
            wait_for_paint(self.browser)
            WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return !!window.hubEdit"))
            on_page = [c.get_attribute("data-tile-id") for c in self.tiles()]
            self.assertIn(NEW_ID, on_page)
            self.assertNotIn(speakers, on_page)
            saved = AppSetting.objects.get(key="home_layout").value
            flat = [t["id"] for g in saved["groups"] for t in g["tiles"]]
            self.assertIn(NEW_ID, flat)
            self.assertNotIn(speakers, flat)
            # My order survived (less the tile that went).
            order = dict(self.js(ORDER))
            for key, ids in after:
                kept = [i for i in ids if i != speakers]
                self.assertEqual([i for i in order.get(key, []) if i in kept], kept, key)
            # And the next save is an ordinary one: no conflict.
            self.browser.execute_script(SPY)
            again = self.moved_draft()
            self.bar_button("Done").click()
            WebDriverWait(self.browser, 10).until(lambda d: not self.editing())
            self.assertEqual(self.js("return document.querySelectorAll('.bdh-sheet').length"), 0)
            self.assertEqual([s[1] for s in self.js("return window.__saves")], [200])
            self.assert_saved(again)
        finally:
            swap.disable()

    # --- touch: scrolling and cancelled touches never open the menu ---------------------------

    def test_a_touch_that_scrolls_opens_no_menu_on_the_wall_or_a_phone(self):
        self.admin_home()
        self.js("window.__errs = []; window.addEventListener('error', e => window.__errs.push(String(e.message)));")
        where = ("const v = document.getElementById('hub-view');"
                 "return [v.scrollLeft, document.body.scrollTop + document.documentElement.scrollTop];")
        self.browser.execute_cdp_cmd("Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 5})
        try:
            for width, height, mobile, axis in ((1200, 800, False, 0), (390, 844, True, 1)):
                self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
                    "width": width, "height": height, "deviceScaleFactor": 1, "mobile": mobile})
                self.home()
                WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return !!window.hubEdit"))
                self.js("window.__errs = []; window.addEventListener('error', e => window.__errs.push(String(e.message)));"
                        "window.__alive = 1")
                cell = self.tiles()[0] if axis else next(
                    c for c in self.tiles() if c.rect["x"] + c.rect["width"] < width - 50)
                r = cell.rect
                x, y = r["x"] + r["width"] / 2, r["y"] + r["height"] / 2
                before = self.js(where)
                self.touch("touchStart", x, y)
                for step in range(1, 16):
                    time.sleep(0.016)
                    self.touch("touchMove", x - (step * 20 if not axis else 0), y - (step * 20 if axis else 0))
                time.sleep(0.9)  # past the hold time, finger still down
                self.assertEqual(self.js("return document.querySelectorAll('.he-menu').length"), 0, width)
                self.touch("touchEnd")
                time.sleep(0.4)
                after = self.js(where)
                self.assertGreater(after[axis], before[axis] + 20, f"{width} px didn't scroll: {before} -> {after}")
                self.assertEqual(self.js("return document.querySelectorAll('.he-menu').length"), 0, width)
                self.assertFalse(self.editing())
                self.assertEqual(self.js("return [window.__alive, window.__errs]"), [1, []], width)
        finally:
            self.browser.execute_cdp_cmd("Emulation.setTouchEmulationEnabled", {"enabled": False})
            self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
                "width": 1920, "height": 1080, "deviceScaleFactor": 1, "mobile": False})

    def test_a_touch_cancelled_before_the_menu_opens_nothing(self):
        self.admin_home()
        self.js("window.__errs = []; window.addEventListener('error', e => window.__errs.push(String(e.message)));"
                "window.__alive = 1")
        self.browser.execute_cdp_cmd("Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 5})
        try:
            r = self.tiles()[0].rect
            x, y = r["x"] + r["width"] / 2, r["y"] + r["height"] / 2
            self.touch("touchStart", x, y)
            time.sleep(0.3)
            self.touch("touchCancel")
            time.sleep(0.8)  # past when the menu would have opened
            self.assertEqual(self.js("return document.querySelectorAll('.he-menu').length"), 0)
            self.assertFalse(self.editing())
            self.assertEqual(self.js("return [window.__alive, window.__errs]"), [1, []])
            self.assertEqual(self.browser.current_url.rstrip("/"), self.live_server_url)
            # Nothing was left half-held: the next hold works.
            self.touch("touchStart", x, y)
            time.sleep(0.8)
            self.assertEqual(self.js("return document.querySelectorAll('.he-menu').length"), 1)
            self.touch("touchEnd")
            self.assertEqual(self.js("return window.__errs"), [])
        finally:
            self.browser.execute_cdp_cmd("Emulation.setTouchEmulationEnabled", {"enabled": False})

    # --- an uninstall belongs to the app, not to the panel that started it ---------------------

    @override_settings(HUB_PLUGINS=_full_homepage_plugins() + (SPEAKERS,))
    def test_closing_and_reopening_the_panel_shows_the_same_uninstall(self):
        self.admin_home()
        AppInstall.objects.create(app_id=SPEAKERS.id, runtime=AppInstall.CONTAINER, port=9150,
                                  upstream="http://127.0.0.1:9250")
        self.home()
        WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return !!window.hubEdit"))
        self.js(GATE)
        posts = lambda: self.js("return window.__posts.filter(u => u.includes('/uninstall/')).length")  # noqa: E731
        button, note = self.uninstall_panel()
        self.press(button, 1.9)
        WebDriverWait(self.browser, 3).until(lambda d: posts() == 1)
        # Closed while it runs (Escape, then a tap outside), and opened again each time.
        for close in ("escape", "scrim"):
            if close == "escape":
                ActionChains(self.browser).send_keys("\ue00c").perform()
            else:
                self.js("document.querySelector('.he-scrim').dispatchEvent(new PointerEvent('pointerdown',"
                        " {bubbles: true, pointerId: 77}))")
            WebDriverWait(self.browser, 3).until(lambda d: not d.find_elements(By.CSS_SELECTOR, ".he-menu"))
            # uninstall_panel waited for it to arm, so a press is refused only for being pending.
            button, note = self.uninstall_panel()
            self.wait_state(button, "pending")  # reopened: shown as uninstalling
            self.assertFalse(note.is_displayed(), "the keep-data note shows while uninstalling")
            self.press(button, 1.9)
            time.sleep(0.3)
            self.assertEqual(posts(), 1, f"a second uninstall was sent after {close}")
        # It finishes into the panel that is open now.
        self.js("window.__gate.shift()(200, {ok: true, purged_data: true})")
        self.wait_state(button, "ok")
        WebDriverWait(self.browser, 5).until(lambda d: not d.find_elements(
            By.CSS_SELECTOR, f'.hub-cell[data-plugin="{SPEAKERS.id}"]'))
        self.assertEqual(posts(), 1)

    @override_settings(HUB_PLUGINS=_full_homepage_plugins() + (SPEAKERS,))
    def test_an_uninstall_that_ends_with_the_panel_closed_still_lands(self):
        self.admin_home()
        AppInstall.objects.create(app_id=SPEAKERS.id, runtime=AppInstall.CONTAINER, port=9150,
                                  upstream="http://127.0.0.1:9250")
        self.home()
        WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return !!window.hubEdit"))
        self.js(GATE)
        button, _ = self.uninstall_panel()
        self.press(button, 1.9)
        WebDriverWait(self.browser, 3).until(lambda d: d.execute_script("return window.__posts.length") == 1)
        ActionChains(self.browser).send_keys("\ue00c").perform()
        WebDriverWait(self.browser, 3).until(lambda d: not d.find_elements(By.CSS_SELECTOR, ".he-menu"))
        self.js("window.__gate.shift()(200, {ok: true, purged_data: true})")
        WebDriverWait(self.browser, 5).until(lambda d: not d.find_elements(
            By.CSS_SELECTOR, f'.hub-cell[data-plugin="{SPEAKERS.id}"]'))
        self.assertIn("uninstalled", self.js("return document.querySelector('.bdh-toast').textContent"))
        self.assertEqual(self.js("return document.querySelectorAll('.he-menu').length"), 0)

    # --- a press that opened the panel is not a press on the hold ------------------------------

    @override_settings(HUB_PLUGINS=_full_homepage_plugins() + (SPEAKERS,))
    def test_only_a_new_press_on_the_hold_counts_and_it_counts_at_once(self):
        # The shared hold (bdh/hold.js) starts only on a new press on the button itself: Enter
        # still auto-repeating from the row that opened the panel never starts it. Nothing has to
        # arm first, so a new press straight after the panel appears is taken (no hidden window
        # in which presses are dropped, which is what made the old hub hold's tests flaky).
        self.admin_home()
        AppInstall.objects.create(app_id=SPEAKERS.id, runtime=AppInstall.CONTAINER, port=9150,
                                  upstream="http://127.0.0.1:9250")
        self.home()
        WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return !!window.hubEdit"))
        self.js(GATE)
        posts = lambda: self.js("return window.__posts.filter(u => u.includes('/uninstall/')).length")  # noqa: E731
        self.hold(next(c for c in self.tiles() if c.get_attribute("data-plugin") == SPEAKERS.id))
        row = next(r for r in self.menu_rows() if r.text.strip() == "Uninstall app")
        row.click()
        button = WebDriverWait(self.browser, 5).until(
            lambda d: d.find_elements(By.CSS_SELECTOR, ".he-menu .bdh-hold"))[0]
        self.js(HOLD_EVENTS)
        self.js("""
            const b = arguments[0], o = {key: 'Enter', repeat: true, bubbles: true, cancelable: true};
            b.focus();
            window.__rep = setInterval(() => b.dispatchEvent(new KeyboardEvent('keydown', o)), 30);
        """, button)
        time.sleep(2.0)
        self.js("clearInterval(window.__rep);"
                "arguments[0].dispatchEvent(new KeyboardEvent('keyup', {key: 'Enter', bubbles: true}))", button)
        self.assertEqual([posts(), self.js("return window.__started")], [0, 0], "auto-repeating Enter started the hold")
        # A new press, at once, on a freshly opened panel.
        self.home()
        WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return !!window.hubEdit"))
        self.js(GATE)
        self.hold(next(c for c in self.tiles() if c.get_attribute("data-plugin") == SPEAKERS.id))
        next(r for r in self.menu_rows() if r.text.strip() == "Uninstall app").click()
        button = WebDriverWait(self.browser, 5).until(
            lambda d: d.find_elements(By.CSS_SELECTOR, ".he-menu .bdh-hold"))[0]
        self.press(button, 1.9)
        WebDriverWait(self.browser, 3).until(lambda d: posts() == 1, "a press straight away was dropped")

    @override_settings(HUB_PLUGINS=_full_homepage_plugins() + (SPEAKERS,))
    def test_a_press_that_began_before_the_hold_was_ready_never_starts_it(self):
        # The race the old hub hold's 300 ms arming covered, for a finger and a mouse. A press
        # that went down before the hold could take it never starts it, however long it then
        # stays on the button:
        #   opened under it  - down on the "Uninstall app" row, the panel opens under the press;
        #   from elsewhere   - down on the panel's text, then slid onto the button;
        #   enabled under it - down on the button while it's disabled, then it's enabled.
        # Nothing is posted and the real endpoint is never called. A new full press of the same
        # kind straight after reaches it exactly once.
        from unittest.mock import patch

        self.admin_home()
        AppInstall.objects.create(app_id=SPEAKERS.id, runtime=AppInstall.CONTAINER, port=9150,
                                  upstream="http://127.0.0.1:9250")
        # Counts what the page posts, and passes it on to the hub untouched.
        count = """
            window.__posts = [];
            const f = window.fetch;
            window.fetch = function (url, opts) {
                if (opts && String(opts.method || '').toUpperCase() === 'POST') window.__posts.push(String(url));
                return f.apply(this, arguments);
            };
        """
        posts = lambda: self.js("return window.__posts.filter(u => u.includes('/uninstall/')).length")  # noqa: E731
        centre = "const r = arguments[0].getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2];"
        # Something in the open panel that isn't the hold or a control.
        elsewhere = """
            const menu = document.querySelector('.he-menu'), btn = menu.querySelector('.bdh-hold');
            return [...menu.querySelectorAll('*')].find(e => !e.closest('.bdh-hold, button, a, input, label')
                && !e.contains(btn) && e.getBoundingClientRect().height >= 12 && e.textContent.trim());
        """

        # Every press goes through press_down/touch (test_selenium_hold_lint): they wait only for
        # a hold that is under the press point when it goes down, which none of these is.
        def down(kind, x, y):
            if kind == "touch":
                self.touch("touchStart", x, y)
            else:
                self.press_down((x, y))

        def move(kind, x, y):
            if kind == "touch":
                self.touch("touchMove", x, y)
            else:
                self.move_to(x, y)

        def up(kind, x, y):
            if kind == "touch":
                self.touch("touchEnd")
            else:
                ActionChains(self.browser).release().perform()

        def open_menu():
            self.home()
            WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return !!window.hubEdit"))
            self.js(count)
            self.js(HOLD_EVENTS)
            self.hold(next(c for c in self.tiles() if c.get_attribute("data-plugin") == SPEAKERS.id))
            return next(r for r in self.menu_rows() if r.text.strip() == "Uninstall app")

        def panel_button():
            return WebDriverWait(self.browser, 5).until(lambda d: d.find_elements(By.CSS_SELECTOR, ".he-menu .bdh-hold"))[0]

        def slide(kind, x, y, button):
            bx, by = self.js(centre, button)
            move(kind, (x + bx) / 2, (y + by) / 2)
            move(kind, bx, by)
            return bx, by

        with patch("hub_settings.apps_views.uninstall_app", return_value={"purged_data": True}) as endpoint:
            for kind in ("mouse", "touch"):
                if kind == "touch":
                    self.browser.execute_cdp_cmd("Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 5})
                    self.addCleanup(self.browser.execute_cdp_cmd, "Emulation.setTouchEmulationEnabled", {"enabled": False})
                for case in ("opened under it", "from elsewhere", "enabled under it"):
                    with self.subTest(kind=kind, case=case):
                        row = open_menu()
                        if case == "opened under it":
                            x, y = self.js(centre, row)
                            down(kind, x, y)
                            self.js("arguments[0].click()", row)  # the panel opens while the press is still down
                            bx, by = slide(kind, x, y, panel_button())
                        elif case == "from elsewhere":
                            self.js("arguments[0].click()", row)
                            button = panel_button()
                            x, y = self.js(centre, self.js(elsewhere))
                            down(kind, x, y)
                            bx, by = slide(kind, x, y, button)
                        else:
                            self.js("arguments[0].click()", row)
                            button = panel_button()
                            self.js("arguments[0].disabled = true", button)
                            bx, by = self.js(centre, button)
                            down(kind, bx, by)
                            time.sleep(0.2)
                            self.js("arguments[0].disabled = false", button)
                        time.sleep(2.0)
                        held = [posts(), self.js("return window.__started")]
                        up(kind, bx, by)
                        time.sleep(0.3)
                        self.assertEqual(held, [0, 0], f"a {kind} press {case} started the hold")
                        self.assertEqual([posts(), self.js("return window.__fired")], [0, 0])
                        self.assertEqual(endpoint.call_count, 0, f"a {kind} press {case} reached the endpoint")
                with self.subTest(kind=kind, case="a new full press"):
                    # A new press of the same kind, straight away, is a hold: one POST, one call.
                    row = open_menu()
                    self.js("arguments[0].click()", row)
                    bx, by = self.js(centre, panel_button())
                    down(kind, bx, by)
                    time.sleep(1.9)
                    up(kind, bx, by)
                    WebDriverWait(self.browser, 5).until(lambda d: endpoint.call_count >= 1, f"a new {kind} press was dropped")
                    time.sleep(0.5)
                    self.assertEqual((posts(), endpoint.call_count), (1, 1))
                    endpoint.reset_mock()

    def test_a_press_through_the_helpers_waits_for_a_new_hold_button_to_arm(self):
        # The other half of test_selenium_hold_lint's press rule: a test that presses a hold
        # button the moment it appears still gets a full hold, and the helpers wait on the button
        # at the point the press lands, not the one asked for.
        self.admin_home()
        WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return !!(window.bdh && bdh.hold)"))
        # A new hold button (or, with arguments[5], a plain box) at (left, top) of the screen or
        # of arguments[4], width x height.
        make = """
            const [id, left, top, size, parent, plain] = arguments;
            const b = document.createElement(plain ? 'div' : 'button');
            b.id = id;
            b.dataset.probe = '';
            Object.assign(b.style, {position: parent ? 'absolute' : 'fixed', left: left + 'px', top: top + 'px',
                                    zIndex: 2000 + document.querySelectorAll('[data-probe]').length,
                                    width: size[0] + 'px', height: size[1] + 'px'});
            (parent || document.body).append(b);
            if (plain) return b;
            b.type = 'button';
            b.className = 'bdh-hold';
            b.setAttribute('data-bdh-hold', '');
            b.dataset.holdMs = '600';
            b.textContent = 'Probe';
            window.__fired = window.__fired || {};
            bdh.hold(b, () => { window.__fired[b.id] = true; });
            return b;
        """
        fired = lambda b: self.js("return !!(window.__fired || {})[arguments[0]]", b)  # noqa: E731
        try:
            button = self.js(make, "fresh", 40, 200, [200, 60])
            self.press(button, 0.9)
            WebDriverWait(self.browser, 2).until(lambda d: fired("fresh"), "a press on a new hold button was refused")
            # Asked for one hold button, landing on a new one laid over its middle.
            under = self.js(make, "under", 40, 400, [200, 60])
            self.wait_armed(under)
            self.js(make, "over", 90, 410, [200, 60])
            self.press(under, 0.9)
            WebDriverWait(self.browser, 2).until(lambda d: fired("over"), "a press landing on a new hold button was refused")
            self.assertFalse(fired("under"))
            # Asked for a box hanging off the screen, whose on-screen middle is a new hold button.
            box = self.js(make, "box", -1000, 600, [1400, 200], None, True)
            self.js(make, "edge", 1100, 70, [200, 60], box)
            self.press(box, 0.9)
            WebDriverWait(self.browser, 2).until(lambda d: fired("edge"), "a press on a box's visible middle was refused")
            # A box with no point on the screen can't be checked, so it isn't pressed.
            gone = self.js(make, "gone", -500, 600, [200, 60], None, True)
            with self.assertRaisesRegex(AssertionError, "no point of it is on the screen"):
                self.press(gone, 0.1)
            # A plain element that only looks like one (no data-bdh-hold) never takes a press,
            # so the helpers say so rather than press it and wait.
            fake = self.js(make, "fake", 40, 800, [200, 60])
            self.js("arguments[0].removeAttribute('data-bdh-hold')", fake)
            with self.assertRaisesRegex(Exception, "never took presses"):
                self.press(fake, 0.1)
            # A touch, by its place on the screen.
            self.browser.execute_cdp_cmd("Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 5})
            self.js(make, "touched", 900, 170, [200, 60])
            self.touch("touchStart", 1000, 200)
            time.sleep(0.9)
            self.touch("touchEnd")
            WebDriverWait(self.browser, 2).until(lambda d: fired("touched"), "a touch on a new hold button was refused")
            # Two hold buttons side by side, the edge between them at x = 500, and a touch asked
            # for at 499.6. Chrome's elementFromPoint looks at whole pixels, so the guard probes
            # the pixel (500, 930) and touch() must send the touch to that very pixel: the touch
            # lands where the probe looked, on the button the guard waited for, and on no other.
            # (border-box: a button's padding and border would push its edge past 500.)
            for probe in (self.js(make, "left", 300, 900, [200, 60]), self.js(make, "right", 500, 900, [200, 60])):
                self.js("arguments[0].style.boxSizing = 'border-box'", probe)
            self.js("window.__touchAt = null; document.addEventListener('touchstart', e => {"
                    " window.__touchAt = [e.touches[0].clientX, e.touches[0].clientY]; }, {capture: true, once: true})")
            probed, wait_armed = [], self.wait_armed
            self.wait_armed = lambda b: (probed.append(b.get_attribute("id")), wait_armed(b))[1]
            try:
                self.touch("touchStart", 499.6, 930.4)
            finally:
                self.wait_armed = wait_armed
            time.sleep(0.9)
            self.touch("touchEnd")
            WebDriverWait(self.browser, 2).until(lambda d: fired("left") or fired("right"), "the edge touch fired nothing")
            self.assertEqual(self.js("return window.__touchAt"), [500, 930], "the touch didn't go where the guard probed")
            self.assertEqual(probed, ["right"], "the guard probed another point than the touch")
            self.assertEqual((fired("left"), fired("right")), (False, True))
        finally:
            self.browser.execute_cdp_cmd("Emulation.setTouchEmulationEnabled", {"enabled": False})
            self.js("document.querySelectorAll('[data-probe]').forEach(b => b.remove())")

    # --- an answer that never finishes arriving is not an answer -----------------------------

    def test_a_save_whose_body_never_arrives_is_checked_not_adopted(self):
        self.admin_home()
        after = self.moved_draft()
        self.js(GATE)
        self.js("hubEdit._timeouts(1200, 5000)")
        # The server never got it: the check finds the old layout, so this is a failed save.
        self.bar_button("Done").click()
        WebDriverWait(self.browser, 5).until(lambda d: d.execute_script("return window.__gate.length"))
        self.js("window.__gate.shift()(200, null, true)")
        WebDriverWait(self.browser, 8).until(lambda d: d.find_elements(By.CSS_SELECTOR, ".bdh-toast.tone-warning"))
        self.assertTrue(self.editing(), "an unread 200 was taken as saved")
        self.assertEqual(self.js(ORDER), after)
        self.assertFalse(AppSetting.objects.filter(key="home_layout").exists())
        # Done again goes out against the real revision, and saves.
        self.bar_button("Done").click()
        WebDriverWait(self.browser, 5).until(lambda d: d.execute_script("return window.__gate.length"))
        self.js("window.__gate.shift()()")
        WebDriverWait(self.browser, 10).until(lambda d: not self.editing())
        self.assert_saved(after)

    def test_a_save_that_landed_but_whose_body_hung_is_confirmed_by_the_check(self):
        self.admin_home()
        after = self.moved_draft()
        self.js(GATE)
        self.js("hubEdit._timeouts(1200, 5000)")
        self.bar_button("Done").click()
        WebDriverWait(self.browser, 5).until(lambda d: d.execute_script("return window.__gate.length"))
        self.js("window.__gate.shift()(0, null, true)")  # the server saves it; its answer hangs
        WebDriverWait(self.browser, 8).until(lambda d: not self.editing())
        self.assert_saved(after)
        self.assertEqual(self.js("return [...document.querySelectorAll('.bdh-toast.tone-warning')].length"), 0)
        # What the page kept is the server's real state: the next save isn't refused.
        self.js("window.__r = null; hubEdit._save(hubEdit._draft()).then(r => window.__r = r.kind)")
        WebDriverWait(self.browser, 5).until(lambda d: d.execute_script("return window.__gate.length"))
        self.js("window.__gate.shift()()")
        WebDriverWait(self.browser, 8).until(lambda d: d.execute_script("return window.__r"))
        self.assertEqual(self.js("return window.__r"), "ok")

    def test_a_queued_draft_is_not_sent_after_a_conflict(self):
        self.admin_home()
        self.js(GATE)
        self.js("""
            window.__r = [];
            const one = hubEdit._draft(), two = JSON.parse(JSON.stringify(one));
            two[0].tiles.reverse();
            window.__two = two;
            hubEdit._save(one).then(r => window.__r.push(r.kind));
            hubEdit._save(two).then(r => window.__r.push(r.kind));
        """)
        WebDriverWait(self.browser, 5).until(lambda d: d.execute_script("return window.__gate.length"))
        self.assertEqual(self.js("return [window.__posts.length, hubEdit._saving()]"), [1, [True, True]])
        self.js("window.__gate.shift()(409, {code: 'conflict', rev: 'zzz', known: '',"
                " layout: {groups: window.__two.map(g => ({key: g.key, title: g.key, tiles: g.tiles.slice(1)}))}})")
        WebDriverWait(self.browser, 5).until(lambda d: d.execute_script("return window.__r.length") == 2)
        time.sleep(1.0)
        self.assertEqual(self.js("return window.__r"), ["conflict", "conflict"])
        self.assertEqual(self.js("return [window.__posts.length, hubEdit._saving()]"), [1, [False, False]],
                         "the queued draft was posted against the conflict")

    # --- an idle save's own window, however old the waiting reload is ------------------------

    def test_idle_save_holds_off_a_reload_asked_for_long_ago(self):
        self.admin_home()
        after = self.moved_draft()
        self.js(GATE)
        self.js("window.__alive = 1; hubEdit.requestReload(); hubEdit._ageReload(31000)")
        time.sleep(1.2)
        self.assertEqual(self.js("return window.__alive"), 1, "a reload ran during edit mode")
        self.js("hubEdit._idle()")
        self.assertFalse(self.editing())
        self.assertEqual(self.js("return [window.__gate.length, window.__alive]"), [1, 1])
        time.sleep(2.5)
        self.assertEqual(self.js("return window.__alive"), 1,
                         "a reload older than the bound ran before the idle save landed")
        self.js("window.__gate.shift()()")
        WebDriverWait(self.browser, 10).until(lambda d: d.execute_script("return window.__alive") is None)
        self.assert_saved(after)
