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
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from tests.phone_layout import TURNS_IN_PLACE
from tests.selenium_helpers import SeleniumTestCase, login_via_browser, shown_toast, wait_for_paint

from . import test_home_edit_ui as home_ui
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

# Is anything on the page still animating towards where it will rest (a CSS transition such as
# the wall keyboard sliding up, a panel opening)? Endless animations (spinners) don't count.
MOVING = """
return (document.getAnimations ? document.getAnimations() : []).some(function (a) {
    return a.playState === 'running' && a.effect && a.effect.getComputedTiming().endTime !== Infinity;
});
"""

# A hold's centre, taken once the page has stopped moving: centred, the same on two frames in a
# row, nothing animating, and the hold itself under it (not a keyboard, sheet or toast over it).
STILL_POINT = """
var el = arguments[0], done = arguments[arguments.length - 1];
function moving() {""" + MOVING + """}
function centre() { var r = el.getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2]; }
el.scrollIntoView({block: 'center'});
requestAnimationFrame(function () {
    var a = centre();
    requestAnimationFrame(function () {
        var b = centre(), hit = document.elementFromPoint(b[0], b[1]);
        done({x: b[0], y: b[1], still: a[0] === b[0] && a[1] === b[1] && !moving(),
              on: !!hit && hit.closest('[data-bdh-hold]') === el,
              hit: hit ? hit.tagName + '.' + hit.className : null});
    });
});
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
# Holds every POST the page makes until the test answers it: __gate.shift()(status, body);
# status 0 is a network error; (status, null, true) sends the headers and a body that never
# ends (one that fails, as fetch's does, when the request is aborted). A request whose wait
# runs out (its AbortSignal) fails as fetch does. Other requests go to the hub.
GATE = """
window.__gate = []; window.__sent = [];
const real = window.fetch;
window.fetch = function (url, opts) {
    if (!opts || String(opts.method || '').toUpperCase() !== 'POST') return real.apply(this, arguments);
    window.__sent.push(String(url));
    return new Promise(function (resolve, reject) {
        if (opts.signal) opts.signal.addEventListener('abort', function () {
            reject(new DOMException('The user aborted a request.', 'AbortError'));
        });
        window.__gate.push(function (status, body, hung) {
            if (!status) { reject(new TypeError('Failed to fetch')); return; }
            if (hung) {
                resolve(new Response(new ReadableStream({start: function (c) {
                    c.enqueue(new TextEncoder().encode('{"ok": '));
                    if (opts.signal) opts.signal.addEventListener('abort', function () {
                        c.error(new DOMException('The user aborted a request.', 'AbortError'));
                    });
                }}), {status: status, headers: {'Content-Type': 'application/json'}}));
                return;
            }
            resolve(new Response(typeof body === 'string' ? body : JSON.stringify(body),
                                 {status: status, headers: {'Content-Type': 'application/json'}}));
        });
    });
};
"""

# Settings' "Unsaved changes" bar is showing.
BAR_UP = "return document.getElementById('hst-dirty').classList.contains('on')"

# Every state the button shows, kept across the page change that may follow. A log of every
# change, read afterwards, not a state read at a moment the test picks (test_selenium_hold_lint).
HOLD_LOG = """
const b = arguments[0];
sessionStorage.setItem('holdlog', '[]');
new MutationObserver(function () {
    const l = JSON.parse(sessionStorage.getItem('holdlog'));
    l.push(b.getAttribute('data-hold') + '|' + b.textContent.replace(/\\s+/g, ' ').trim());
    sessionStorage.setItem('holdlog', JSON.stringify(l));
}).observe(b, {attributes: true, childList: true, subtree: true, characterData: true});
"""

# A hold button's label or second line that is cut: overflowing its own box ("…") or running
# out of the button. The page-wide version is phone_layout.js's `cut`, and this shares its
# rule for a text-free box turning in place (the pending spinner, #528): its holdTurns() and
# putTurnsBack(), put back also when measuring throws.
HOLD_TEXT_CUT = TURNS_IN_PLACE + """
const b = arguments[0], bb = b.getBoundingClientRect(), out = [], range = document.createRange();
b.querySelectorAll('.lbl, .sub').forEach(function (s) {
    if (!/\\S/.test(s.textContent)) return;
    const held = [];
    try {
        holdTurns(s, held);
        if (s.scrollWidth > s.clientWidth + 1 || s.scrollHeight > s.clientHeight + 1) { out.push(s.className + ' overflows'); return; }
        range.selectNodeContents(s);
        [...range.getClientRects()].forEach(function (r) {
            if (r.width >= 1 && (r.left < bb.left - 1 || r.right > bb.right + 1 || r.top < bb.top - 1 || r.bottom > bb.bottom + 1))
                out.push(s.className + ' runs out of the button');
        });
    } finally {
        putTurnsBack(held);
    }
});
return out;
"""

# Holds the pending spinner's turn (bdh-hold-spin, 0.9 s a turn) an eighth of the way in, 45
# degrees: the angle whose turned box sticks out the most, so a check that mistakes the turning
# icon for cut text fails every run, not only when a slow CPU happens to measure mid-turn
# (#528). Returns how many spinner animations it found and the icon's computed transform, so
# the test can tell it really turned it.
TURN_SPINNER = """
const ico = arguments[0].querySelector('.lbl .bdh-hold-ico-pending');
if (!ico) return {found: 0, transform: null};
const spins = ico.getAnimations().filter(a => a.animationName === 'bdh-hold-spin');
spins.forEach(function (a) {
    a.pause();
    a.currentTime = a.effect.getComputedTiming().duration / 8;
});
return {found: spins.length, transform: getComputedStyle(ico).transform};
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
        # Runs first: a check that failed mid-press leaves nothing down for the next test.
        self.addCleanup(self.lift_inputs)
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
                   side_effect=lambda app_id, purge=False, **kw: (
                       AppInstall.objects.filter(app_id=app_id).delete(), {"purged_data": purge})[1])
        return (reverse("hub_settings_app_manage", args=["hello"]), "#ap-uninstall-btn",
                lambda: not AppInstall.objects.filter(app_id="hello").exists())

    def case_leftover(self):
        # Settings -> Apps -> Leftover data (#477): a row's "Delete <App> data".
        from broker import services

        deleted = []
        self.patch("hub_settings.apps_views.services.leftover_data", side_effect=lambda *a, **kw: services.Leftovers(
            "ok", [] if deleted else [{"app_id": "hello", "generation": "a" * 32, "state": "not_installed",
                                       "volumes": [{"name": "bdh-app-hello-data", "role": "data"}]}]))
        self.patch("hub_settings.apps_views.services.delete_data",
                   side_effect=lambda app_id, generation, by="": (deleted.append(app_id), services.DataDeleted(
                       "deleted", ["bdh-app-hello-data"]))[1])
        return (reverse("hub_settings_apps"), ".ap-left-del [data-bdh-hold]", lambda: bool(deleted))

    def case_connectors(self):
        from appliances.models import Appliance
        from appliances.tests.base import appliance, connector_install, supervisor_runs_admitted

        supervisor_runs_admitted(self)
        appliance(connector_install(app_id="hold_connector"), key="hold-heater", name="Hold heater")
        self.patch("appliances.remove.remove", side_effect=lambda a: a.delete())
        return (reverse("appliances_connectors"), "#connector-hold_connector .ap-del [data-bdh-hold]",
                lambda: not Appliance.objects.filter(key="hold-heater").exists())

    def case_connectors_no_connector(self):
        # The "No connector" card's Remove: an appliance whose connector was uninstalled (Keep).
        from appliances import bindings
        from appliances.models import Appliance, Binding
        from appliances.tests.base import appliance, connector_install, supervisor_runs_admitted

        supervisor_runs_admitted(self)
        install = connector_install(app_id="hold_gone")
        appliance(install, key="hold-loose", name="Loose heater")
        bindings.unbind_all(install, Binding.UNINSTALL)
        self.patch("appliances.remove.remove", side_effect=lambda a: a.delete())
        return (reverse("appliances_connectors"), "#no-connector .ap-del [data-bdh-hold]",
                lambda: not Appliance.objects.filter(key="hold-loose").exists())

    def case_connectors_allow_control(self):
        # M3 §7.7: "Allow control of <name>" under an appliance whose connector can command it.
        from appliances.control import policy
        from appliances.tests.base import appliance, approved_mapping, supervisor_runs_admitted
        from appliances.tests.test_control import CTRL_ROLES, CTRL_SPEC, control_connector

        supervisor_runs_admitted(self, spec=CTRL_SPEC)
        heater = appliance(control_connector(), key="hold-ctl", name="Hold heater")
        approved_mapping(heater, host="127.0.0.1", spec=CTRL_SPEC, roles=CTRL_ROLES)
        self.patch("appliances.control.gate.is_open", return_value=True)
        return (reverse("appliances_connectors"), "#control-hold-ctl .ap-allow [data-bdh-hold]",
                lambda: policy.live_approval(heater.pk) is not None)

    def case_confirm_sheet(self):
        # M5 H2 S14: the hub's own sheet over an app page, for a control marked confirm: "screen" (PetKit's
        # feed). The app frame asks bdh.confirm; the hold redeems it and the hub submits the command.
        from appliances.models import Command
        from appliances.tests import h2_rig

        user = get_user_model().objects.get(username="testuser")
        _install, feeder, path = h2_rig.s14_stage(self, user)
        return (path, "#bdh-confirm .bdh-cf-hold",
                lambda: Command.objects.filter(appliance_id=feeder.pk, via="screen").exists(),
                lambda: h2_rig.open_sheet(self))

    def case_home_assistant(self):
        from hub_settings.models import HAInstance

        HAInstance.objects.create(id="holdha", name="Hold HA", url="http://a:8123", is_default=True)
        return (reverse("hub_settings_ha"), '[data-remove="holdha"]',
                lambda: not HAInstance.objects.filter(pk="holdha").exists())

    def case_ha_limits_off(self):
        # Settings -> Home Assistant -> What apps can control: the red "Turn off limits for all
        # apps" hold, inside its fold (opened first).
        from broker import ha_policy
        from hub_settings.models import HAInstance

        HAInstance.objects.get_or_create(id="holdhm", defaults=dict(name="Hold HA", url="http://a:8123",
                                                                    is_default=True))
        ha_policy.set_mode("log", by="test")

        def open_fold():
            WebDriverWait(self.browser, 10).until(lambda d: d.find_element(By.CSS_SELECTOR, "#hm-off summary")).click()

        return (reverse("hub_settings_ha"), "#hm-off-btn", lambda: ha_policy.mode() == "off", open_fold)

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
                   side_effect=lambda app_id, purge=False, **kw: (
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

    def case_wall_screens(self):
        # Settings -> Wall screens: Edit opens the row's panel with the red "Remove <name>" hold.
        from hub import screens
        from wallscreens import core
        from wallscreens.models import WallScreen
        from wallscreens.tests import rig

        self.patch("wallscreens.core.kick")
        self.patch("wallscreens.core.stay_now", return_value=(core.NONE, None))
        self.patch("wallscreens.core._push_offline")
        screens.reset()
        self.addCleanup(screens.reset)
        WallScreen.objects.all().delete()  # one screen on the page: the other wall case's too
        rig.Wall("Kitchen").boot()

        def open_panel():
            WebDriverWait(self.browser, 10).until(lambda d: d.find_element(
                By.CSS_SELECTOR, '#wsc-rows .scr [data-act="edit"]')).click()

        return (reverse("hub_settings_wallscreens"), '#wsc-rows .scr [data-act="remove"]',
                lambda: not WallScreen.objects.exists(), open_panel)

    def case_wall_screen_sign_in(self):
        # Settings -> Wall screens: a row's blue "Sign in as <name>" hold sends the screen a grant.
        from hub import screens
        from wallscreens import core
        from wallscreens.models import WallScreen
        from wallscreens.tests import rig

        self.patch("wallscreens.core.kick")
        self.patch("wallscreens.core.stay_now", return_value=(core.NONE, None))
        self.patch("wallscreens.core._push_offline")
        screens.reset()
        self.addCleanup(screens.reset)
        WallScreen.objects.all().delete()  # one screen on the page: the other wall case's too
        rig.Wall("Kitchen").boot()
        sent = rig.Sent().__enter__()
        self.addCleanup(sent.__exit__)
        return (reverse("hub_settings_wallscreens"), '#wsc-rows .scr [data-act="in"]', lambda: bool(sent.grants()))

    # -- helpers ----------------------------------------------------------------------------------

    def each_page(self, check):
        """Run ``check(name, path, selector, acted)`` for every page with a hold."""
        names = sorted({name for cases in HOLD_PAGES.values() for name in cases})
        self.assertTrue(names)
        for name in names:
            with self.subTest(page=name):
                path, selector, acted, *prepare = getattr(self, f"case_{name}")()
                self.prepare = prepare[0] if prepare else None
                try:
                    check(name, path, selector, acted)
                finally:
                    self.lift_inputs()  # a failed page leaves no finger down for the next one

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
        x, y = self.press_point(btn)
        ms = int(btn.get_attribute("data-hold-ms") or (1500 if btn.get_attribute("data-hold-variant") == "compact" else 3000))
        return btn, x, y, ms

    # Presses go through the home screen tests' guarded helpers, which wait for the hold button
    # under the press point to take presses (test_selenium_hold_lint allows no other).
    arm_if_hold = home_ui.HomeEditUiTest.arm_if_hold
    wait_armed = home_ui.HomeEditUiTest.wait_armed
    press_down = home_ui.HomeEditUiTest.press_down
    touch = home_ui.HomeEditUiTest.touch

    def press_point(self, btn, timeout=5):
        """Where to press ``btn``: its centre once the page has settled (STILL_POINT). Opening a
        page or panel can still be moving things: on a touch screen, a field that takes focus
        brings up the wall keyboard, which slides over the foot of the page and then makes room
        for it, so a centre taken straight away can end up under the keyboard."""
        last = {}

        def settled(d):
            last.update(d.execute_async_script(STILL_POINT, btn))
            return (last["x"], last["y"]) if last["still"] and last["on"] else None

        try:
            return WebDriverWait(self.browser, timeout, poll_frequency=0.05).until(settled)
        except TimeoutException:
            raise AssertionError(f"the hold never settled under its own centre: {last}") from None

    def lift_inputs(self):
        """Let go of anything still pressed. The browser is shared by the class, and a finger a
        failed check left down turns every later touchStart into a move, so no hold starts."""
        if getattr(self, "finger_down", False):
            self.touch("touchCancel")
        ActionChains(self.browser).reset_actions()

    def assert_holding(self, btn):
        WebDriverWait(self.browser, 1, poll_frequency=0.05).until(
            lambda d: btn.get_attribute("data-hold") == "holding", "the hold never started")

    def assert_cancelled(self, btn, ms, acted, reasons):
        self.wait_state(btn, "idle", timeout=2)
        time.sleep(ms / 1000 + 0.6)  # well past the hold time: a hold that wasn't cancelled has fired
        log = self.browser.execute_script("return window.__holdLog")
        kinds = [k for k, _ in log]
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
            self.assertNotIn("bdh:holdcancel", [k for k, _ in self.js("return window.__holdLog")])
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

    # -- the press lands where the test means it to ---------------------------------------------------

    def test_the_press_point_waits_for_a_moving_hold(self):
        # The hold moves 120 px down a moment after the test looks for it (a panel opening above it,
        # late): the point is where it comes to rest, and a press there starts it.
        path, selector, _acted = self.case_wall_screen_sign_in()
        self.prepare = None
        btn, *_ = self.open(path, selector)
        self.js("var b = arguments[0]; b.style.transition = 'transform .8s steps(1, end)'; b.getBoundingClientRect();"
                "b.style.transform = 'translateY(120px)';", btn)
        x, y = self.press_point(btn)
        WebDriverWait(self.browser, 5).until(lambda d: not d.execute_script(MOVING))
        self.touch("touchStart", x, y)
        self.assert_holding(btn)
        self.touch("touchCancel")

    def test_the_press_point_waits_for_the_wall_keyboard(self):
        # The CI flake: on a touch screen Edit focuses the name field and the wall keyboard slides
        # up over the foot of the page; on its next frame the page makes room for it. A centre
        # taken before that frame ends up under the keyboard. Here frames come late (a busy
        # runner) and the keyboard is slow, so the window is wide, not a matter of timing.
        path, selector, _acted, open_panel = self.case_wall_screens()
        b = self.browser
        self.set_touch(True)
        b.get(self.live_server_url + path)
        wait_for_paint(b)
        self.js("var s = document.createElement('style');"
                "s.textContent = '.hub-kb { transition-duration: 2s !important; }'; document.head.append(s);"
                "var raf = window.requestAnimationFrame.bind(window);"
                "window.requestAnimationFrame = function (f) { return setTimeout(function () { raf(f); }, 400); };")
        open_panel()
        btn = WebDriverWait(b, 15).until(lambda d: d.find_element(By.CSS_SELECTOR, selector))
        x, y = self.press_point(btn)
        WebDriverWait(b, 5).until(lambda d: not d.execute_script(MOVING))
        self.assertTrue(self.js("return window.hubKeyboard.isOpen()"), "the keyboard didn't come up: no test")
        hit = self.js("var e = document.elementFromPoint(arguments[1], arguments[2]);"
                      "return !!e && e.closest('[data-bdh-hold]') === arguments[0];", btn, x, y)
        self.assertTrue(hit, "the point given is under the keyboard once it is up")
        self.touch("touchStart", x, y)
        self.assert_holding(btn)
        self.touch("touchCancel")

    def test_the_press_point_refuses_a_covered_hold(self):
        # Something resting over the hold: say so, rather than press whatever is on top.
        path, selector, _acted = self.case_wall_screen_sign_in()
        self.prepare = None
        btn, *_ = self.open(path, selector)
        self.js("var r = arguments[0].getBoundingClientRect(), c = document.createElement('div');"
                "Object.assign(c.style, {position: 'fixed', zIndex: 99999, left: (r.left - 10) + 'px', top: (r.top - 10) + 'px',"
                " width: (r.width + 20) + 'px', height: (r.height + 20) + 'px', background: '#000'});"
                "document.body.append(c);", btn)
        with self.assertRaisesRegex(AssertionError, "never settled"):
            self.press_point(btn, timeout=1)

    def test_a_finger_left_down_is_lifted_before_the_next_page(self):
        # A check that fails mid-press never lets go; Chrome then takes the next touchStart as a
        # move of that finger and no hold starts (the second CI failure followed from the first).
        path, selector, _acted = self.case_wall_screen_sign_in()
        self.prepare = None
        _btn, _x, y, _ms = self.open(path, selector)
        self.touch("touchStart", 5, y)  # off any hold, and never let go
        self.lift_inputs()
        btn, x, y, _ms = self.open(path, selector)
        self.touch("touchStart", x, y)
        self.assert_holding(btn)
        self.touch("touchCancel")

    def test_mouse_sliding_off_cancels_every_hold(self):
        def check(name, path, selector, acted):
            btn, x, y, ms = self.open(path, selector, touch=False)
            self.press_down(btn)
            self.assert_holding(btn)
            # Well past the slop, below the button, or above it when it sits at the foot of the page.
            room = self.browser.execute_script("return innerHeight") - y
            ActionChains(self.browser).move_by_offset(0, 80 if room > 90 else -80).perform()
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
            if btn.get_attribute("data-hold-tone") != "danger":
                not_danger.add(name)
                return  # a blue hold (the wall screen's sign-in) isn't a removal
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
        not_danger = set()
        self.each_page(check)
        # Only the blue holds aren't removals: the wall screen's sign-in, "Allow control" (it grants) and
        # the S14 sheet's action (it sends what the person asked for).
        self.assertEqual(not_danger, {"wall_screen_sign_in", "connectors_allow_control", "confirm_sheet"})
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
        # Settings -> Apps -> Manage: "Also delete its data and settings" is a <label> round its checkbox, so the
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
        self.assertEqual(row.text.strip(), "Also delete its data and settings")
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

    # -- what a destructive hold reports (#503 review): said no, no reply, partly done ---------

    def full_hold(self, x, y, ms):
        self.touch("touchStart", x, y)
        time.sleep(ms / 1000 + 0.3)
        self.touch("touchEnd")

    def js(self, script, *args):
        return self.browser.execute_script(script, *args)

    def wait_state(self, btn, state, timeout=10):
        WebDriverWait(self.browser, timeout).until(lambda d: btn.get_attribute("data-hold") == state,
                                                   f"never {state}: {btn.get_attribute('data-hold')} {btn.text!r}")

    def ha_pair(self):
        from hub_settings.models import HAInstance

        HAInstance.objects.all().delete()  # a subtest that failed leaves its rows
        HAInstance.objects.create(id="one", name="One HA", url="http://a:8123", is_default=True)
        HAInstance.objects.create(id="two", name="Two HA", url="http://b:8123", order=1)
        self.prepare = None
        return HAInstance

    def test_ha_delete_locks_the_form_until_it_is_answered(self):
        # A Delete on its way and a Save (or a second Delete) could cross; the Save could
        # bring the deleted server back. Nothing else in the form starts until it's answered.
        HAInstance = self.ha_pair()
        btn, x, y, ms = self.open(reverse("hub_settings_ha"), '[data-remove="one"]')
        self.js(GATE)
        # An edit not yet saved, so Save is live (a clean form's Save is already disabled).
        edit = "const i = document.querySelector('input[name=\"two__name\"]'); i.value = 'Cabin'; " \
               "i.dispatchEvent(new Event('input', {bubbles: true}));"
        self.js(edit)
        self.assertFalse(self.js("return document.querySelector('[data-save]').disabled"))
        self.full_hold(x, y, ms)
        self.wait_state(btn, "pending")
        # Locked fields aren't an edit: the unsaved-changes bar doesn't come up (or stay up).
        self.assertFalse(self.js(BAR_UP))
        locked = """
            const q = s => document.querySelector(s);
            return [q('[data-remove="two"]').disabled, q('[data-save]').disabled,
                    q('input[name="one__name"]').disabled, q('[data-test]').disabled,
                    q('#hst-dirty [data-act="save"]').disabled, q('#hst-dirty [data-act="discard"]').disabled];
        """
        self.assertEqual(self.js(locked), [True] * 6)
        other = self.browser.find_element(By.CSS_SELECTOR, '[data-remove="two"]')
        self.full_hold(*self.js(CENTER, other), ms)
        self.js("document.getElementById('hst-ha').requestSubmit()")
        time.sleep(0.8)
        self.assertEqual(self.js("return window.__sent.length"), 1, "a second change went out")
        self.assertTrue(self.js("return !!window.__gate"), "the form was submitted")
        self.js("window.__gate.shift()(500, {ok: false})")
        self.wait_state(btn, "err")
        self.assertIn("Not deleted", btn.text)
        self.assertEqual(self.js(locked), [False] * 6)
        self.assertEqual(self.js("return document.querySelector('input[name=\"two__name\"]').value"), "Cabin")
        self.assertEqual(HAInstance.objects.count(), 2)

    def test_ha_delete_tells_a_no_from_no_reply(self):
        no_reply = "No reply from the hub. Open this page again to see whether One HA was deleted."
        for case, answer, gone, want, label in (
            ("the hub said no", "(500, {ok: false})", False, "err", "Not deleted"),
            ("a reply it can't read", "(502, '<html>Bad gateway</html>')", False, "maybe", "No reply"),
            ("the network broke", "(0)", False, "maybe", "No reply"),
            ("no reply", None, False, "maybe", "No reply"),
            ("headers, then a body that never ends", "(200, null, true)", False, "maybe", "No reply"),
            ("no reply, but it went", None, True, "gone", ""),
        ):
            with self.subTest(case):
                HAInstance = self.ha_pair()
                btn, x, y, ms = self.open(reverse("hub_settings_ha"), '[data-remove="one"]')
                self.js(GATE + "document.getElementById('hst-ha').dataset.waitMs = '600';")
                if gone:
                    HAInstance.objects.filter(pk="one").delete()
                self.full_hold(x, y, ms)
                self.wait_state(btn, "pending")
                self.assertFalse(self.js(BAR_UP), "a form nobody edited says it has unsaved changes")
                if answer:
                    self.js(f"window.__gate.shift(){answer}")
                if want == "gone":
                    # The page reloads (?saved=1, which the layout then drops from the address).
                    from selenium.webdriver.support import expected_conditions as EC

                    WebDriverWait(self.browser, 10).until(EC.staleness_of(btn))
                    WebDriverWait(self.browser, 5).until(lambda d: d.find_elements(By.CSS_SELECTOR, '[data-remove="two"]'))
                    self.assertFalse(self.browser.find_elements(By.CSS_SELECTOR, '[data-remove="one"]'))
                else:
                    self.wait_state(btn, want)
                    self.assertIn(label, btn.text)
                    if want == "maybe":
                        self.assertIn("Reopen this page to check", btn.text)
                        # And an amber toast says what to do.
                        toast = shown_toast(self.browser, 3)
                        self.assertIn("tone-warning", toast["classes"])
                        self.assertEqual(toast["text"], no_reply)
                    else:
                        self.assertFalse(self.browser.find_elements(By.CSS_SELECTOR, ".bdh-toast.tone-warning"))
                    # The form is usable again.
                    self.assertFalse(self.js("return document.querySelector('input[name=\"one__name\"]').disabled"))
                    self.assertFalse(self.js("return document.querySelector('[data-remove=\"two\"]').disabled"))
                self.js("BDHUi.clearToast && BDHUi.clearToast()")
                HAInstance.objects.all().delete()

    def test_ha_delete_greys_the_locked_fields(self):
        # While a Delete is on its way the form is locked, and its fields look it (UX): the
        # instance's Name, Site, Address, token and Default, on the wall and on a phone.
        faded = """
            const card = document.querySelector('[data-instance="one"]');
            const els = [...card.querySelectorAll('.hst-in')].concat(
                [...card.querySelectorAll('.hst-tog input')].map(i => i.nextElementSibling));
            return els.map(e => {
                let o = 1;
                for (let n = e; n && n !== card; n = n.parentElement) o *= parseFloat(getComputedStyle(n).opacity);
                return [e.name || e.previousElementSibling && e.previousElementSibling.name || e.className, o];
            });
        """
        for width, height in ((1920, 1080), (390, 844)):
            with self.subTest(width=width):
                self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
                    "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False})
                self.addCleanup(self.browser.execute_cdp_cmd, "Emulation.clearDeviceMetricsOverride", {})
                HAInstance = self.ha_pair()
                btn, x, y, ms = self.open(reverse("hub_settings_ha"), '[data-remove="one"]')
                before = self.js(faded)
                self.assertGreaterEqual(len(before), 4, before)
                self.assertTrue(all(o > 0.9 for _n, o in before), before)
                self.js(GATE)
                self.full_hold(x, y, ms)
                self.wait_state(btn, "pending")
                during = self.js(faded)
                self.assertTrue(all(o <= 0.5 for _n, o in during), f"a locked field doesn't look it: {during}")
                self.js("window.__gate.shift()(500, {ok: false})")
                self.wait_state(btn, "err")
                self.assertTrue(all(o > 0.9 for _n, o in self.js(faded)))
                HAInstance.objects.all().delete()

    def test_settings_uninstall_reports_each_outcome(self):
        from broker.models import AppInstall

        url = reverse("hub_settings_app_manage", args=["hello"])
        apps = reverse("hub_settings_apps")
        uninstall = self.patch("hub_settings.apps_views.services.uninstall")
        no_reply = "No reply from the hub. Go back to Apps to see whether Hello is still installed."
        unknown = "Hello was uninstalled, but the hub couldn\u2019t confirm its data was deleted."
        log = lambda: self.js("return JSON.parse(sessionStorage.getItem('holdlog'))")  # noqa: E731
        for case, purge, answer, want in (
            ("data kept", True, "hub", "kept"),
            ("the hub said no", True, "(502, {ok: false, error: 'Couldn\u2019t uninstall: supervisor is down'})", "err"),
            ("no reply", True, "wait", "maybe"),
            ("headers, then a body that never ends", True, "(200, null, true)", "maybe"),
            ("data deleted, it says", True, f"(200, {{ok: true, next: '{apps}', purged_data: true}})", "gone"),
            ("data deletion not reported", True, f"(200, {{ok: true, next: '{apps}'}})", "unknown"),
            ("no reply, but it went", True, "gone", "unknown"),
            ("no reply, but it went (data not asked about)", False, "gone", "gone"),
        ):
            with self.subTest(case):
                AppInstall.objects.create(app_id="hello", runtime="container", memory_mb=128,
                                          manifest={"id": "hello", "name": "Hello"})
                uninstall.side_effect = lambda app_id, purge=False, **kw: (
                    AppInstall.objects.filter(app_id=app_id).delete(), {"deleted": app_id, "purged_data": False})[1]
                self.prepare = None
                btn, x, y, ms = self.open(url, "#ap-uninstall-btn")
                self.js("sessionStorage.clear()")
                if purge:
                    self.js("document.querySelector('.ap-purge').click()")
                self.assertEqual(self.js("return document.querySelector('[name=purge]').checked"), purge)
                self.js(HOLD_LOG, btn)
                if answer != "hub":
                    self.js(GATE + "document.getElementById('ap-uninstall').dataset.waitMs = '600';")
                if answer == "gone":
                    AppInstall.objects.filter(app_id="hello").delete()
                self.full_hold(*self.js(CENTER, btn), ms)
                if answer.startswith("("):
                    self.wait_state(btn, "pending")
                    # From pending on, the data choice can't change.
                    self.assertTrue(self.js("return document.querySelector('[name=purge]').disabled"))
                    self.js(f"window.__gate.shift(){answer}")
                if want == "kept":
                    WebDriverWait(self.browser, 10).until(lambda d: d.current_url.endswith(apps))
                    self.assertTrue(any(e.startswith("maybe|Uninstalled") and "Its data is still on the hub" in e
                                        for e in log()), log())
                    banner = self.browser.find_element(By.CSS_SELECTOR, ".hst-note.warn")
                    self.assertEqual(banner.text.strip(), "Hello was uninstalled, but its data couldn\u2019t be "
                                                          "deleted, so it\u2019s still on the hub.")

                    self.assertNotIn("Uninstalled.", self.browser.find_element(By.TAG_NAME, "body").text)
                elif want == "unknown":
                    WebDriverWait(self.browser, 10).until(lambda d: d.current_url.endswith(apps))
                    self.assertTrue(any(e.startswith("maybe|Uninstalled") and "Couldn\u2019t confirm its data was deleted"
                                        in e for e in log()), log())
                    # The Apps page says so in the amber banner, like data kept (not a toast), and
                    # drops the ?data_unconfirmed= from the address so a reload doesn't repeat it.
                    banner = WebDriverWait(self.browser, 5).until(
                        lambda d: d.find_element(By.CSS_SELECTOR, ".hst-note.warn"))
                    self.assertEqual(banner.text.strip(), unknown)
                    self.assertFalse(self.browser.find_elements(By.CSS_SELECTOR, ".bdh-toast.tone-warning"))
                    self.assertNotIn("data_unconfirmed", self.browser.current_url)
                elif want == "gone":
                    WebDriverWait(self.browser, 10).until(lambda d: d.current_url.endswith(apps))
                    self.assertFalse([e for e in log() if e.startswith("maybe|")], log())
                    self.assertFalse(self.browser.find_elements(By.CSS_SELECTOR, ".bdh-toast.tone-warning"))
                else:
                    self.wait_state(btn, want)
                    note = self.browser.find_element(By.ID, "ap-uninstall-err")
                    if want == "err":
                        self.assertIn("Not uninstalled", btn.text)
                        self.assertEqual(note.text, "Couldn\u2019t uninstall: supervisor is down")
                        self.assertEqual(note.get_attribute("class"), "hst-note bad")
                        self.assertTrue(self.js("return document.querySelector('[name=purge]').disabled"))
                        # Back to idle, the box can be changed again.
                        WebDriverWait(self.browser, 8).until(
                            lambda d: not d.execute_script("return document.querySelector('[name=purge]').disabled"))
                        self.wait_state(btn, "idle")
                    else:
                        self.assertIn("No reply", btn.text)
                        self.assertIn("Check the Apps list", btn.text)
                        self.assertEqual(note.text, no_reply)
                        self.assertEqual(note.get_attribute("class"), "hst-note warn")
                AppInstall.objects.filter(app_id="hello").delete()

    def test_settings_warning_banner_keeps_contrast(self):
        # The amber banner (data kept, no reply) keeps 4.5:1 on the Settings surface, measured
        # as rendered.
        from broker.models import AppInstall

        AppInstall.objects.create(app_id="hello", runtime="container", memory_mb=128,
                                  manifest={"id": "hello", "name": "Hello"})
        self.prepare = None
        self.open(reverse("hub_settings_app_manage", args=["hello"]), "#ap-uninstall-btn")
        note = self.js("""
            const n = document.getElementById('ap-uninstall-err');
            n.className = 'hst-note warn'; n.hidden = false;
            n.textContent = 'No reply from the hub. Go back to Apps to see whether Hello is still installed.';
            return n;
        """)
        got = self.js(SURFACE, note)
        self.assertEqual(got["fg"][:3], [252, 211, 77], got)
        surfaces = _surfaces(got["layers"])
        ratio = min(_contrast(_over(got["fg"], s), s) for s in surfaces)
        print(f"\nSettings warning banner contrast: {ratio:.2f}")
        self.assertGreaterEqual(ratio, 4.5, got)

    def test_compact_holds_fill_a_phone_row_and_keep_their_wall_width(self):
        # UX (#503 r6): a compact hold's label and second line wrap (never "…"); under 600 px it
        # fills its row in every state; on the wall its idle width is its least and its right
        # edge stays put.
        from tests.phone_layout import check_layout

        geom = """
            const b = arguments[0], p = b.parentElement, r = b.getBoundingClientRect();
            const pr = p.getBoundingClientRect(), s = getComputedStyle(p);
            // What else shares the hold's line (the wall-screen row's Edit beside Sign in), and the gaps.
            const others = [...p.children].filter(c => c !== b && c.getClientRects().length
                && Math.abs(c.getBoundingClientRect().top - r.top) < r.height);
            const gap = parseFloat(s.columnGap) || 0;
            return {left: r.left, right: r.right, width: r.width, height: r.height,
                    rowLeft: pr.left + p.clientLeft + parseFloat(s.paddingLeft),
                    rowRight: pr.left + p.clientLeft + p.clientWidth - parseFloat(s.paddingRight)
                              - others.reduce((w, c) => w + c.getBoundingClientRect().width + gap, 0),
                    lblBottom: (b.querySelector('.lbl') || b).getBoundingClientRect().bottom,
                    subTop: (b.querySelector('.sub') || b).getBoundingClientRect().top};
        """
        long_sub = "Open this page again to see whether it went"
        results = [(s, {"label": "No reply from the hub at all", "sub": long_sub, "reset": 0})
                   for s in ("ok", "maybe", "err")]

        def states(btn, x, y):
            yield "idle"
            self.touch("touchStart", x, y)
            self.assert_holding(btn)
            yield "holding"
            self.touch("touchCancel")
            self.wait_state(btn, "idle", timeout=3)
            self.js("bdh.hold.state(arguments[0], 'pending')", btn)
            # The spinner mid-turn, every run (#528): it must be there and really turned 45 degrees.
            turn = self.js(TURN_SPINNER, btn)
            self.assertEqual(turn["found"], 1, f"pending spinner animation: {turn}")
            self.assertTrue(turn["transform"].startswith("matrix("), f"spinner not turned: {turn}")
            m = [float(v) for v in turn["transform"][len("matrix("):-1].split(",")]
            self.assertEqual(len(m), 6, f"spinner not turned: {turn}")
            for got, want in zip(m, (0.7071, 0.7071, -0.7071, 0.7071, 0, 0)):
                self.assertAlmostEqual(got, want, delta=0.01, msg=f"spinner not at 45 degrees: {turn}")
            yield "pending"
            for state, spec in results:
                self.js("bdh.hold.state(arguments[0], arguments[1], arguments[2])", btn, state, spec)
                yield state

        def check(name, path, selector, acted):
            if name in ("home_edit", "confirm_sheet"):
                # The bar variant (the SDK's wraps already). The S14 sheet's hold is the full-width bar,
                # 96 px on the wall and 76 px on phones (UI rule 11; sized in test_h2_shots).
                if name == "confirm_sheet":
                    btn, *_rest = self.open(path, selector)
                    self.assertIsNone(btn.get_attribute("data-hold-variant"))
                return
            for width, height in ((390, 844), (1920, 1080)):
                with self.subTest(width=width):
                    self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
                        "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False})
                    btn, x, y, _ms = self.open(path, selector)
                    self.assertEqual(btn.get_attribute("data-hold-variant"), "compact")
                    idle = None
                    for state in states(btn, x, y):
                        g = self.js(geom, btn)
                        idle = idle or g
                        # (While held, only the button's own text: the full check scrolls the page.)
                        cut = self.js(HOLD_TEXT_CUT, btn) if state == "holding" else check_layout(self.browser)["cut"]
                        self.assertEqual(cut, [], f"{name} {width} {state}: hold text cut")
                        if width < 600:
                            self.assertGreaterEqual(g["width"], g["rowRight"] - g["rowLeft"] - 1,
                                                    f"{name} {state}: doesn't fill its row {g}")
                        else:
                            self.assertGreaterEqual(g["width"], idle["width"] - 0.5,
                                                    f"{name} {state}: narrower than idle {g} {idle}")
                            self.assertAlmostEqual(g["right"], idle["right"], delta=1,
                                                   msg=f"{name} {state}: moved off the right {g} {idle}")
                    if width < 600:
                        # The longest one doesn't fit on one line: its second line went under the label.
                        self.assertGreaterEqual(g["subTop"], g["lblBottom"] - 1, f"{name}: the result didn't wrap {g}")

        self.addCleanup(self.browser.execute_cdp_cmd, "Emulation.clearDeviceMetricsOverride", {})
        self.each_page(check)

    # -- M5 H2 S14: what the hub's confirm sheet answers the app frame ------------------------------

    def s14_open(self):
        from appliances.tests import h2_rig

        user = get_user_model().objects.get(username="testuser")
        _install, feeder, path = h2_rig.s14_stage(self, user)
        self.prepare = lambda: h2_rig.open_sheet(self)
        return feeder, path

    def s14_commands(self, feeder):
        from appliances.models import Command

        return Command.objects.filter(appliance_id=feeder.pk, via="screen").count()

    def s14_replies(self, n=1):
        from appliances.tests import h2_rig

        return WebDriverWait(self.browser, 15).until(
            lambda d: (lambda r: r if r and len(r) >= n else None)(h2_rig.frame_replies(self)))

    def test_s14_a_full_hold_sends_once_and_tells_the_frame(self):
        feeder, path = self.s14_open()
        btn, x, y, ms = self.open(path, "#bdh-confirm .bdh-cf-hold")
        self.touch("touchStart", x, y)
        time.sleep(ms / 1000 + 0.4)
        self.touch("touchEnd")
        replies = self.s14_replies()
        self.assertEqual(len(replies), 1)
        self.assertTrue(replies[0]["ok"])
        self.assertIsInstance(replies[0]["command_id"], str)
        self.assertEqual(self.s14_commands(feeder), 1)

    def test_s14_cancel_and_escape_send_nothing(self):
        feeder, path = self.s14_open()
        for how in ("button", "escape"):
            with self.subTest(how=how):
                self.open(path, "#bdh-confirm .bdh-cf-hold")
                if how == "button":
                    self.browser.find_element(By.CSS_SELECTOR, "#bdh-confirm .bdh-cf-cancel").click()
                else:
                    ActionChains(self.browser).send_keys("\ue00c").perform()
                WebDriverWait(self.browser, 5).until(lambda d: d.execute_script(
                    "return document.getElementById('bdh-confirm').hidden"))
                last = self.s14_replies()[-1]
                self.assertEqual((last["ok"], last["error"], last["request_id"]), (False, "cancelled", "r1"))
                self.assertEqual(self.s14_commands(feeder), 0)

    def test_s14_paused_opens_no_sheet(self):
        from appliances.control import quiesce

        feeder, path = self.s14_open()
        quiesce.pause("test")
        self.addCleanup(quiesce.resume)
        b = self.browser
        b.get(self.live_server_url + path)
        frame = WebDriverWait(b, 15).until(lambda d: d.find_element(By.ID, "bdh-app-frame"))
        b.switch_to.frame(frame)
        WebDriverWait(b, 15).until(lambda d: d.execute_script("return !!window.ask"))
        b.execute_script("window.ask('r1', 1)")
        b.switch_to.default_content()
        reply = self.s14_replies()[0]
        self.assertEqual((reply["ok"], reply["error"]), (False, "paused"))
        self.assertTrue(b.execute_script("return document.getElementById('bdh-confirm').hidden"))
        self.assertEqual(self.s14_commands(feeder), 0)

    def test_a_full_hold_acts(self):
        # The control: the same press, held to the end, does act.
        def check(name, path, selector, acted):
            btn, x, y, ms = self.open(path, selector)
            self.touch("touchStart", x, y)
            time.sleep(ms / 1000 + 0.4)
            self.touch("touchEnd")
            WebDriverWait(self.browser, 15).until(lambda d: acted(), f"{name}: a full hold didn't act")
        self.each_page(check)

    # -- a hold's success is the hub's own JSON "ok", never just a 2xx (hubReply) ----------------

    # Holds that post a plain form: signed out, the browser itself goes to the sign-in page.
    FORM_POST_HOLDS = {"leftover", "connectors", "connectors_no_connector"}
    # Records how a hold posts: a form submitted, or a fetch (with its method).
    POST_SPY = """
        window.__posted = [];
        const F = HTMLFormElement.prototype;
        F.requestSubmit = function () { window.__posted.push('form'); };
        F.submit = function () { window.__posted.push('form'); };
        const realFetch = window.fetch;
        window.fetch = function (url, opts) {
            window.__posted.push('fetch:' + String((opts && opts.method) || 'GET').toUpperCase());
            return realFetch.apply(this, arguments);
        };
    """

    def test_every_fetch_hold_signed_out_says_sign_in_again(self):
        # Each hold that posts by fetch and reads the reply with hubReply: the session ended while the
        # page was open, so the post is redirected to the sign-in page. The hold says so, and nothing acts.
        # Each hold is checked by what it does, not by its file (a page can have both kinds): a listed
        # form hold submits its form and fetches nothing; every other hold posts by fetch.
        from pathlib import Path

        from django.conf import settings

        fetch_files = {c for f, cases in HOLD_PAGES.items()
                       if "hubReply" in (Path(settings.BASE_DIR) / f).read_text(encoding="utf-8") for c in cases}
        every = {c for cases in HOLD_PAGES.values() for c in cases}
        self.assertEqual((every - self.FORM_POST_HOLDS) - fetch_files, set(),
                         "a hold neither reads hubReply nor posts a form")

        def check(name, path, selector, acted):
            # Each page starts signed in (the previous one ended its session), with touch off so the
            # hub's on-screen keyboard doesn't cover the sign-in button (as in setUp).
            self.browser.delete_cookie("sessionid")
            self.set_touch(False)
            login_via_browser(self.browser, self.live_server_url)
            if name in self.FORM_POST_HOLDS:
                btn, x, y, ms = self.open(path, selector)
                self.js(self.POST_SPY)
                self.full_hold(x, y, ms)
                WebDriverWait(self.browser, 10).until(lambda d: self.js("return window.__posted.length"),
                                                      f"{name}: a full hold posted nothing")
                time.sleep(0.3)
                posted = self.js("return window.__posted")
                self.assertIn("form", posted, f"{name}: listed as a form hold but posted {posted}")
                self.assertEqual([p for p in posted if p.startswith("fetch:") and p != "fetch:GET"], [],
                                 f"{name}: listed as a form hold but posts by fetch")
                return
            btn, x, y, ms = self.open(path, selector)
            self.js(self.POST_SPY)
            self.browser.delete_cookie("sessionid")
            self.full_hold(x, y, ms)
            WebDriverWait(self.browser, 15).until(
                lambda d: "Sign in again." in d.find_element(By.TAG_NAME, "body").text,
                f"{name}: a signed-out hold didn't say 'Sign in again.': {btn.text!r}")
            self.assertNotIn("Try again in a minute.", btn.text, name)
            self.assertFalse(acted(), f"{name}: acted while signed out")
            self.assertNotIn("form", self.js("return window.__posted"), f"{name}: a fetch hold submitted its form")
        self.each_page(check)

    def test_allow_control_hold_shows_each_answer(self):
        # Settings -> Connectors, "Allow control of <name>" (a fetch hold read with hubReply).
        from appliances.control import policy
        from appliances.models import Appliance

        path, selector, acted = self.case_connectors_allow_control()
        self.prepare = None
        heater_pk = Appliance.objects.get(key="hold-ctl").pk
        admin = get_user_model().objects.filter(is_staff=True).first()

        # Allowed: the page it names comes back saying so.
        btn, x, y, ms = self.open(path, selector)
        self.full_hold(x, y, ms)
        WebDriverWait(self.browser, 15).until(
            lambda d: "Control of Hold heater is on." in d.find_element(By.TAG_NAME, "body").text)
        self.assertTrue(acted())
        policy.revoke(heater_pk, admin)

        # The hub refused (it said why, on the page it names): that page shows the reason.
        with mock.patch("appliances.control.policy.approve", side_effect=policy.NotApprovable("the mapping changed")):
            btn, x, y, ms = self.open(path, selector)
            self.full_hold(x, y, ms)
            WebDriverWait(self.browser, 15).until(
                lambda d: "the mapping changed" in d.find_element(By.TAG_NAME, "body").text)
        self.assertIsNone(policy.live_approval(heater_pk))

        # Not signed out, and no answer the page can use: "Try again in a minute.", nothing allowed.
        for case, answer, want in (
            ("the hub said no, naming no page", "(200, {ok: false})", "err"),
            ("a 200 that isn't the hub's ok", "(200, {saved: true})", "err"),
            ("a 200 with HTML", "(200, '<html>Sign in</html>')", "err"),
            ("a page that isn't the hub's", "(200, {ok: true, next: 'https://example.com/'})", "err"),
            ("the network broke", "(0)", "maybe"),
        ):
            with self.subTest(case):
                btn, x, y, ms = self.open(path, selector)
                self.js(GATE)
                self.full_hold(x, y, ms)
                self.wait_state(btn, "pending")
                self.js(f"window.__gate.shift(){answer}")
                self.wait_state(btn, want)
                self.assertIn("Try again in a minute.", btn.text)
                self.assertNotIn("Sign in again.", btn.text)
                self.assertIsNone(policy.live_approval(heater_pk))

    def test_ha_off_hold_signed_out_says_not_turned_off(self):
        # The session expired while the page was open: the post lands on the sign-in page,
        # a 200 with HTML. That is not "turned off".
        from broker import ha_policy

        path, selector, acted, open_fold = self.case_ha_limits_off()
        self.prepare = open_fold
        btn, x, y, ms = self.open(path, selector)
        self.browser.delete_cookie("sessionid")
        self.full_hold(x, y, ms)
        self.wait_state(btn, "err")
        self.assertIn("Not turned off", btn.text)
        self.assertIn("Sign in again.", btn.text)
        self.assertNotIn("Try again in a minute.", btn.text)
        self.assertEqual(ha_policy.mode(), "log")
        time.sleep(1)  # and no reload pretends it worked
        self.assertIn("Not turned off", btn.text)

    def test_ha_off_hold_shows_each_answer(self):
        from broker import ha_policy

        # Not signed out (no redirect): the hub said no, or no reply at all, is "Try again in a minute."
        for case, answer, want in (
            ("the hub said no", "(409, {ok: false})", "err"),
            ("a 200 that isn't the hub's ok", "(200, {saved: true})", "err"),
            ("a 200 with HTML", "(200, '<html>Sign in</html>')", "err"),
            ("the network broke", "(0)", "err"),
        ):
            with self.subTest(case):
                path, selector, acted, open_fold = self.case_ha_limits_off()
                self.prepare = open_fold
                btn, x, y, ms = self.open(path, selector)
                self.js(GATE)
                self.full_hold(x, y, ms)
                self.wait_state(btn, "pending")
                self.js(f"window.__gate.shift(){answer}")
                self.wait_state(btn, want)
                self.assertIn("Not turned off", btn.text)
                self.assertIn("Try again in a minute.", btn.text)
                self.assertEqual(ha_policy.mode(), "log")

    def test_hub_reply_counts_only_the_hubs_own_ok(self):
        self.browser.get(self.live_server_url + reverse("hub_settings_ha"))
        got = self.browser.execute_async_script("""
            const done = arguments[arguments.length - 1];
            const json = {'Content-Type': 'application/json'};
            const cases = {
                ok: new Response('{"ok": true}', {status: 200, headers: json}),
                said_no: new Response('{"ok": false}', {status: 200, headers: json}),
                no_ok_field: new Response('{"saved": true}', {status: 200, headers: json}),
                ok_but_500: new Response('{"ok": true}', {status: 500, headers: json}),
                html_200: new Response('<html>Sign in</html>', {status: 200, headers: {'Content-Type': 'text/html'}}),
                json_typed_html: new Response('<html>', {status: 200, headers: json}),
                array: new Response('[1]', {status: 200, headers: json}),
                signed_out_403: new Response('{"ok": false, "signed_in": false}', {status: 403, headers: json}),
                guest_403: new Response('{"ok": false, "signed_in": true}', {status: 403, headers: json}),
                redirected: (function () {
                    const r = new Response('{"ok": true}', {status: 200, headers: json});
                    Object.defineProperty(r, 'redirected', {value: true});
                    return r;
                })(),
            };
            const names = Object.keys(cases);
            Promise.all(names.map(n => hubReply(cases[n]))).then(rs => {
                const out = {};
                names.forEach((n, i) => { out[n] = [rs[i].ok, rs[i].d === null ? null : 'd', rs[i].sub]; });
                done(out);
            });
        """)
        retry, sign_in = "Try again in a minute.", "Sign in again."
        self.assertEqual(got, {
            "ok": [True, "d", ""], "said_no": [False, "d", retry], "no_ok_field": [False, "d", retry],
            "ok_but_500": [False, "d", retry], "html_200": [False, None, retry],
            "json_typed_html": [False, None, retry], "array": [False, None, retry],
            "signed_out_403": [False, "d", sign_in], "guest_403": [False, "d", retry],
            "redirected": [False, None, sign_in],
        })
