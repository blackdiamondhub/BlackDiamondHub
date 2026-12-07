"""Home tile rows in a real browser (#542, speakers #22).

Every button an app declares on a row it shows (its actions, and the two
buttons of a stepper such as a group's volume) must be drawn whole, at least
48 px and on top, in every tile size and on the wall, desktops and phones.
Speakers' Skip went missing on phones because narrow screens shrank a medium
tile to the small summary, which has room for one button.

Presses wait for the status that shows them: by revision, ignoring polls that
answer out of order or started before the press came back. The page's fetch is
replaced here, so the test answers each request when and how it likes.

With BDH_SHOTS set to a directory, the layout tests save screenshots there.
"""
import copy
import json
import os
import time
from unittest import mock

from django.test import tag
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.support.ui import WebDriverWait

from BlackDiamondHub import views as hub_views
from hub.tests import test_home_edit_ui as edit_ui  # the module, so its tests don't run twice
from tests.selenium_helpers import SeleniumTestCase, wait_for_paint

# Viewport sizes (not window sizes: headless Chrome's window is taller than its page).
# "laptop-browser" is a laptop browser under its toolbars: the shortest tiles.
SIZES = {"wall": (1920, 1080), "desktop": (1440, 900), "laptop": (1280, 800),
         "laptop-browser": (1280, 680), "narrow": (1100, 800), "phone": (390, 844), "phone-small": (360, 800)}
PHONES = ("phone", "phone-small")

PAUSE = {"id": "pause", "icon": "fa-solid fa-pause", "label": "Pause", "primary": True}
PLAY = {"id": "play", "icon": "fa-solid fa-play", "label": "Play", "primary": True}
NEXT = {"id": "next", "icon": "fa-solid fa-forward-step", "label": "Next", "primary": False}


# Inline pictures, so the screenshots show real-looking art without a network.
def _svg(a, b):
    return ("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'>"
            "<defs><linearGradient id='g' x2='1' y2='1'><stop offset='0' stop-color='%23" + a + "'/>"
            "<stop offset='1' stop-color='%23" + b + "'/></linearGradient></defs>"
            "<rect width='64' height='64' rx='12' fill='url(%23g)'/></svg>")


ART = {"Kitchen + Dining": _svg("c0712f", "5b2a5e"), "Living room": _svg("2f7fc0", "1d3a5e"),
       "Den": _svg("6a8f3a", "2c4a2a")}
# A tile icon the hub "has" (broker_tags._static_file is patched to serve it).
ICON = "tests/tile-icon.svg"
ICON_SVG = (b"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'><rect width='64' height='64' rx='16' "
            b"fill='#d9822b'/><path d='M24 22v20M32 16v32M40 24v16' stroke='#fff' stroke-width='5' "
            b"stroke-linecap='round'/></svg>")


def stepper(text, up_off=False, down_off=False):
    down = {"id": "vol_down", "icon": "fa-solid fa-minus", "label": "Volume down", "primary": False}
    up = {"id": "vol_up", "icon": "fa-solid fa-plus", "label": "Volume up", "primary": False}
    if down_off:
        down["disabled"] = True
    if up_off:
        up["disabled"] = True
    return {"down": down, "up": up, "text": text, "icon": "fa-solid fa-volume-low"}


def playing(rid, title, detail, vol=None, **kw):
    row = {"id": rid, "title": title, "detail": detail, "image": ART.get(title, ""), "dimmed": False, "actions": [PAUSE, NEXT]}
    if vol is not None:
        row["stepper"] = stepper(vol, **kw)
    return row


def paused(rid, title, detail):
    return {"id": rid, "title": title, "detail": detail, "image": ART.get(title, ""), "dimmed": True, "actions": [PLAY, NEXT]}


def _tile(plugin, title, size):
    return {"kind": "app", "id": plugin, "plugin": plugin, "title": title, "subtitle": "",
            "url": "/", "icon": ICON, "size": size}


def status(text, rows, actions=(), rev=None):
    s = {"level": "on", "text": text, "rows": rows, "actions": list(actions), "refresh": 60,
         "action_url": "/hub/api/action/x/", "stale": False}
    if rev:
        s["rev"] = rev
    return s


# Production-shaped group ids (Sonos and Home Assistant), as on the Mercer Island hub.
KITCHEN = "rincon_48a6b8e0a1b201400_g2"
LIVING = "media_player_living_room"
DEN = "rincon_5caafd1a2b3c01400_g7"

PAUSE_ALL = {"id": "pause_all", "icon": "fa-solid fa-pause", "label": "Pause everything", "primary": False}

# Without steppers: what Speakers 3.3 sends. Every size must show Pause and Skip.
PLAIN_TILES = [("main", "In the home", [
    _tile("speakers", "Speakers", "l"),
    _tile("music", "Music", "m"),
    _tile("radio", "Radio", "m"),
    _tile("doors", "Doors", "s"),
    _tile("solo", "Solo", "l"),
])]
PLAIN = {
    "speakers": status("2 playing", [
        playing(KITCHEN, "Kitchen + Dining", "Holocene · Bon Iver"),
        playing(LIVING, "Living room", "Re: Stacks · Bon Iver"),
        paused(DEN, "Den", "Paused · Skinny Love")]),
    "music": status("1 playing", [playing(KITCHEN, "Kitchen + Dining", "Holocene · Bon Iver"),
                                  paused(DEN, "Den", "Paused")]),
    "radio": status("1 paused", [paused(DEN, "Den", "Paused · Skinny Love")]),
    "doors": status("2 playing", [playing(KITCHEN, "Kitchen", "Holocene")], actions=[PAUSE_ALL]),
    "solo": status("1 playing", [playing(LIVING, "Living room", "Re: Stacks · Bon Iver")]),
}

# With steppers (Speakers 3.4): the living room is at its quiet-hours limit.
STEP_TILES = PLAIN_TILES
STEPS = {
    "speakers": status("2 playing", [
        playing(KITCHEN, "Kitchen + Dining", "Holocene · Bon Iver", "35%"),
        playing(LIVING, "Living room", "Re: Stacks · Bon Iver", "Max 60%", up_off=True),
        paused(DEN, "Den", "Paused · Skinny Love")]),
    # At the quiet-hours cap: + is off.
    "music": status("1 playing", [playing(KITCHEN, "Kitchen + Dining", "Holocene · Bon Iver", "Max 40%", up_off=True),
                                  paused(DEN, "Den", "Paused")]),
    "radio": status("1 paused", [paused(DEN, "Den", "Paused · Skinny Love")]),
    "doors": status("2 playing", [playing(KITCHEN, "Kitchen", "Holocene", "35%")], actions=[PAUSE_ALL]),
    "solo": status("1 playing", [playing(LIVING, "Living room", "Re: Stacks · Bon Iver", "0%", down_off=True)]),
}

# A controllable fetch: requests queue up until the test answers them.
SHIM = """
    window.__polls = []; window.__posts = [];
    window.fetch = function (url, opts) {
        return new Promise(function (resolve, reject) {
            var rec = {url: String(url), body: null, answered: false,
                answer: function (code, data) {
                    rec.answered = true;
                    resolve(new Response(JSON.stringify(data), {status: code, headers: {'Content-Type': 'application/json'}}));
                },
                fail: function () { rec.answered = true; reject(new TypeError('network')); }};
            if (opts && opts.method === 'POST') {
                rec.body = {}; opts.body.forEach(function (v, k) { rec.body[k] = v; });
                window.__posts.push(rec);
            } else {
                window.__polls.push(rec);
            }
        });
    };
"""

# For each tile with rows: what each drawn row declares versus what is drawn,
# with every button's box, whether it's clipped and whether it's on top.
AUDIT = """
    var declared = arguments[0], out = [];
    function clippedBy(n, r) {
        for (var a = n.parentElement; a && a !== document.documentElement; a = a.parentElement) {
            var c = getComputedStyle(a);
            if (c.overflowX === 'visible' && c.overflowY === 'visible') continue;
            var b = a.getBoundingClientRect();
            if (r.left < b.left - .5 || r.right > b.right + .5 || r.top < b.top - .5 || r.bottom > b.bottom + .5)
                return a.className || a.tagName;
            if (a.classList.contains('hub-cell')) break;
        }
        if (r.left < -.5 || r.right > innerWidth + .5) return 'viewport';
        return null;
    }
    document.querySelectorAll('.hub-tile[data-plugin]').forEach(function (tile) {
        var plugin = tile.getAttribute('data-plugin'), s = declared[plugin];
        if (!s) return;
        var box = tile.querySelector('.hub-rows');
        var item = {plugin: plugin, layout: box ? box.className : null, rows: [], small: null,
                    more: (tile.querySelector('.hub-rows-more') || {}).textContent || null,
                    badge: (tile.querySelector('.hub-rows-badge') || {}).textContent || null,
                    overflow: box ? box.scrollHeight - box.clientHeight : null};
        var buttons = [].slice.call(tile.querySelectorAll('.hub-act'));
        // Pages from before data-act named buttons by label only.
        var byLabel = {};
        (s.actions || []).concat.apply(s.actions || [], s.rows.map(function (r) {
            return r.actions.concat(r.stepper ? [r.stepper.down, r.stepper.up] : []);
        })).forEach(function (a) { byLabel[a.label] = a.id; });
        function audit(btn) {
            btn.scrollIntoView({block: 'center', inline: 'nearest'});
            var r = btn.getBoundingClientRect();
            var hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
            return {id: btn.getAttribute('data-act') || byLabel[btn.getAttribute('aria-label')], w: r.width, h: r.height,
                    clipped: clippedBy(btn, r), onTop: !!hit && hit.closest('.hub-act') === btn,
                    off: btn.classList.contains('is-off')};
        }
        if (box && box.classList.contains('hub-rows-s')) {
            item.small = buttons.map(audit);
        } else {
            var solo = box && box.classList.contains('hub-rows-solo');
            var nodes = solo ? [box] : [].slice.call(tile.querySelectorAll('.hub-row'));
            nodes.forEach(function (node, i) {
                var id = solo ? s.rows[0].id : node.getAttribute('data-row') || s.rows[i].id;
                var row = s.rows.filter(function (r) { return r.id === id; })[0];
                var want = row.actions.map(function (a) { return a.id; });
                if (row.stepper) want = want.concat([row.stepper.down.id, row.stepper.up.id]);
                item.rows.push({id: id, want: want.sort(),
                                got: [].slice.call(node.querySelectorAll('.hub-act')).map(audit)});
            });
        }
        out.push(item);
    });
    return out;
"""


@tag("selenium")
class TileRowsTest(SeleniumTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(self.browser.set_window_size, *SIZES["wall"])
        self.addCleanup(self.browser.execute_cdp_cmd, "Emulation.clearDeviceMetricsOverride", {})
        self.shots = os.environ.get("BDH_SHOTS")

    def fixture(self, tiles, data):
        home = {"refreshing": False, "grouped": True, "shortcuts": [], "status": copy.deepcopy(data)}
        for target, value in ((hub_views, "tiles_for_mode"),):
            patcher = mock.patch.object(target, value, lambda mode, **kw: copy.deepcopy(tiles))
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch("hub.status.home_data", lambda mode, timeout=None: copy.deepcopy(home))
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch("broker.templatetags.broker_tags._static_file",
                             lambda name: (ICON_SVG, "image/svg+xml"))
        patcher.start()
        self.addCleanup(patcher.stop)
        for target in ("BlackDiamondHub.views", "hub.status"):
            patcher = mock.patch(target + ".lodge_card", lambda mode, **kw: None)
            patcher.start()
            self.addCleanup(patcher.stop)

    def open(self, size, shim=False):
        width, height = SIZES[size]
        self.browser.set_window_size(width, height + 200)
        self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False})
        self.browser.get(self.live_server_url + "/")
        wait_for_paint(self.browser)
        if shim:
            self.browser.execute_script(SHIM)
        # Fonts (the icons) in, so sizes are final.
        self.browser.execute_async_script("document.fonts.ready.then(arguments[0]);")

    def shot(self, name):
        if self.shots:
            os.makedirs(self.shots, exist_ok=True)
            self.browser.execute_script(
                "window.scrollTo(0, 0); document.querySelectorAll('*').forEach(function (n) {"
                " if (n.scrollTop) n.scrollTop = 0; });")
            self.unhover()
            self.browser.save_screenshot(os.path.join(self.shots, name + ".png"))

    def unhover(self):
        """The mouse off the tiles, so no hover tint is in the picture."""
        chain = ActionChains(self.browser)
        chain.w3c_actions.pointer_action.move_to_location(1, 1)
        chain.perform()

    # Touches go through the shared, guarded press helper (test_selenium_hold_lint).
    js = edit_ui.HomeEditUiTest.js
    wait_armed = edit_ui.HomeEditUiTest.wait_armed
    arm_if_hold = edit_ui.HomeEditUiTest.arm_if_hold
    touch = edit_ui.HomeEditUiTest.touch

    def shot_tile(self, plugin, name):
        if self.shots:
            os.makedirs(self.shots, exist_ok=True)
            tile = self.browser.execute_script(
                "var t = document.querySelector('.hub-tile[data-plugin=\"' + arguments[0] + '\"]');"
                "t.scrollIntoView({block: 'center'}); return t;", plugin)
            self.unhover()
            tile.screenshot(os.path.join(self.shots, name + ".png"))

    def check_all_drawn(self, data, size):
        audit = self.browser.execute_script(AUDIT, data)
        self.assertEqual({t["plugin"] for t in audit}, set(data), size)
        # Rows first: a declared row button that isn't drawn is the bug this guards.
        for tile in sorted(audit, key=lambda t: t["small"] is not None):
            where = f"{size} {tile['plugin']} ({tile['layout']})"
            if tile["small"] is not None:
                # The small summary: one 48 px corner button, the tile-wide one first.
                self.assertEqual(len(tile["small"]), 1, where)
                b = tile["small"][0]
                self.assertEqual((round(b["w"]), round(b["h"])), (48, 48), where)
                self.assertTrue(b["onTop"] and not b["clipped"], (where, b))
                continue
            self.assertTrue(tile["rows"], where)
            for row in tile["rows"]:
                # UI rule 52: a tile too narrow for [- NN% +] sheds the whole
                # stepper (never the number alone), and only in desktop browsers.
                shed = [b for b in row["got"] if b["id"] in ("vol_down", "vol_up") and not b["w"] and not b["h"]]
                if len(shed) == 2:
                    self.assertNotIn(size, ("wall",) + PHONES, (where, row["id"]))
                    row["got"] = [b for b in row["got"] if b not in shed]
                    row["want"] = [i for i in row["want"] if i not in ("vol_down", "vol_up")]
                self.assertEqual(sorted(str(b["id"]) for b in row["got"]), row["want"], (where, row["id"]))
                for b in row["got"]:
                    self.assertGreaterEqual(min(b["w"], b["h"]), 47.5, (where, row["id"], b))
                    self.assertIsNone(b["clipped"], (where, row["id"], b))
                    self.assertTrue(b["onTop"], (where, row["id"], b))
            rows = data[tile["plugin"]]["rows"]
            if "hub-rows-l" in tile["layout"]:
                drawn = len(tile["rows"])
                self.assertLessEqual(tile["overflow"], 1, where)
                self.assertEqual(tile["more"], f"+{len(rows) - drawn} more" if len(rows) > drawn else None, where)
        self.assertLessEqual(self.browser.execute_script(
            "return document.documentElement.scrollWidth - innerWidth;"), 0, size)
        # UX: row titles end in an ellipsis (no fade mask, no marquee), and a
        # disabled + (not just waiting) always sits next to "Max NN%".
        odd = self.browser.execute_script("""
            var out = [];
            document.querySelectorAll('.hub-row-title').forEach(function (n) {
                var cs = getComputedStyle(n);
                if (cs.textOverflow !== 'ellipsis' || (cs.maskImage || 'none') !== 'none'
                        || (cs.webkitMaskImage || 'none') !== 'none' || n.querySelector('.hub-mq'))
                    out.push('title ' + n.textContent);
            });
            document.querySelectorAll('.hub-step:not(.is-pending)').forEach(function (st) {
                var acts = st.querySelectorAll('.hub-act'), num = st.querySelector('.hub-step-num');
                if (acts.length && acts[acts.length - 1].disabled && !/^Max /.test(num.textContent))
                    out.push('bare ' + num.textContent);
            });
            return out;""")
        self.assertEqual(odd, [], size)
        return audit

    def test_every_declared_row_action_is_drawn(self):
        """Speakers 3.3's rows (Pause/Play and Skip) at every size: fails where
        a layout drops a declared button, as narrow screens did."""
        self.fixture(PLAIN_TILES, PLAIN)
        for size in SIZES:
            with self.subTest(size):
                self.open(size)
                layouts = {t["plugin"]: t["layout"] for t in self.browser.execute_script(AUDIT, PLAIN)}
                # A medium tile keeps listing its row (with both buttons) on phones;
                # a small summary shows one button by design.
                self.assertIn("hub-rows-m", layouts["music"], size)
                self.assertIn("hub-rows-s", layouts["doors"], size)
                self.check_all_drawn(PLAIN, size)

    def test_every_declared_stepper_is_drawn(self):
        self.fixture(STEP_TILES, STEPS)
        for size in SIZES:
            with self.subTest(size):
                self.open(size)
                audit = self.check_all_drawn(STEPS, size)
                tiles = {t["plugin"]: t for t in audit}
                if size == "wall":
                    # Two playing groups (two lines each) fit before "+1 more".
                    self.assertEqual([r["id"] for r in tiles["speakers"]["rows"]], [KITCHEN, LIVING])
                    self.assertEqual(tiles["speakers"]["more"], "+1 more")
                w, h = SIZES[size]
                self.shot(f"{size}-{w}x{h}")
                if size in PHONES:
                    for plugin in ("speakers", "music"):
                        self.shot_tile(plugin, f"{size}-{plugin}")
        self.open("laptop-browser")
        self.browser.execute_script("document.body.classList.remove('theme-night');")
        self.shot("laptop-browser-1280x680")
        self.browser.execute_script("document.body.classList.add('theme-night');")
        self.assertNotEqual(self.tile_paint(), self.browser.execute_script(
            "document.body.classList.remove('theme-night'); var p = getComputedStyle(document.querySelector("
            "'.hub-tile[data-plugin=\"speakers\"]')).backgroundColor; document.body.classList.add('theme-night');"
            "return p;"))
        self.shot("laptop-browser-1280x680-night")
        self.open("wall")
        self.shot_tile("music", "wall-M-music")
        self.shot_tile("speakers", "wall-L-speakers")
        self.shot_tile("solo", "wall-L-solo")

    def test_disabled_button_is_outlined_and_sends_nothing(self):
        self.fixture(STEP_TILES, STEPS)
        self.open("wall", shim=True)
        sel = f'.hub-tile[data-plugin="speakers"] [data-row="{LIVING}"] [data-act="vol_up"]'
        style = self.browser.execute_script("""
            var b = document.querySelector(arguments[0]), s = getComputedStyle(b);
            var busy = document.createElement('button'); busy.className = 'hub-act'; busy.disabled = true;
            b.parentNode.appendChild(busy);
            var out = {cls: b.className, aria: b.getAttribute('aria-disabled'), opacity: s.opacity,
                       shadow: s.boxShadow, bg: s.backgroundColor, busyOpacity: getComputedStyle(busy).opacity};
            busy.remove();
            return out;""", sel)
        self.assertIn("is-off", style["cls"])
        self.assertEqual(style["aria"], "true")
        self.assertEqual(style["opacity"], "1")
        self.assertIn("inset", style["shadow"])
        self.assertEqual(style["bg"], "rgba(0, 0, 0, 0)")
        # Distinct from a button waiting for the app (faded).
        self.assertEqual(style["busyOpacity"], "0.5")
        self.shot_tile("music", "wall-M-quiet-cap")
        self.shot_tile("speakers", "wall-L-quiet-cap")
        self.browser.execute_script("document.querySelector(arguments[0]).click();", sel)
        time.sleep(.3)
        self.assertEqual(self.browser.execute_script("return __posts.length"), 0)

    # --- presses and polls -------------------------------------------------

    def readout(self, plugin="speakers", row=KITCHEN):
        return self.browser.execute_script("""
            var st = document.querySelector('.hub-tile[data-plugin="' + arguments[0] + '"] [data-row="'
                + arguments[1] + '"] .hub-step');
            return st ? [st.querySelector('.hub-step-num').textContent, st.classList.contains('is-pending'),
                         [].map.call(st.querySelectorAll('.hub-act'), function (b) { return b.disabled; })] : null;
        """, plugin, row)

    def wait(self, js, *args, timeout=5):
        return WebDriverWait(self.browser, timeout).until(lambda d: d.execute_script(js, *args))

    def press(self, act, plugin="speakers", row=KITCHEN):
        self.browser.execute_script(
            "document.querySelector('.hub-tile[data-plugin=\"' + arguments[0] + '\"] [data-row=\"' + arguments[1]"
            " + '\"] [data-act=\"' + arguments[2] + '\"]').click();", plugin, row, act)
        self.wait("return __posts.length > 0 && !__posts[__posts.length - 1].answered")
        return self.browser.execute_script("return __posts.length - 1")

    def answer_post(self, i, code, body):
        self.browser.execute_script("__posts[arguments[0]].answer(arguments[1], arguments[2]);", i, code, body)

    def new_poll(self):
        """Index of a poll that starts now."""
        n = self.browser.execute_script("var n = __polls.length; hubHome.refresh(); return n;")
        self.wait("return __polls.length > arguments[0]", n)
        return n

    def answer_poll(self, i, data):
        home = {"refreshing": False, "grouped": True, "shortcuts": [], "status": data}
        self.browser.execute_script("__polls[arguments[0]].answer(200, arguments[1]);", i, home)
        time.sleep(.15)

    def with_vol(self, text, rev, up_off=False):
        data = copy.deepcopy(STEPS)
        data["speakers"]["rows"][0]["stepper"] = stepper(text, up_off=up_off)
        data["speakers"]["rev"] = rev
        return data

    def test_press_shows_its_value_until_a_later_status_confirms_it(self):
        self.fixture(STEP_TILES, STEPS)
        self.open("wall", shim=True)
        before = self.new_poll()          # started before the press came back
        post = self.press("vol_up")
        self.assertEqual(self.browser.execute_script("return __posts[arguments[0]].body", post),
                         {"row": KITCHEN, "action": "vol_up"})
        self.assertEqual(self.readout(), ["35%", True, [True, True]])
        n = self.browser.execute_script("return __polls.length")
        self.answer_post(post, 200, {"ok": True, "message": "", "rev": {"epoch": "e1", "n": 6}})
        self.wait("return __polls.length > arguments[0]", n)  # the press asks for a poll
        after = n
        # The poll from before the press: even at the press's revision it can't confirm it.
        self.answer_poll(before, self.with_vol("35%", {"epoch": "e1", "n": 6}))
        self.assertEqual(self.readout(), ["35%", True, [True, True]])
        # An earlier revision doesn't either.
        self.answer_poll(after, self.with_vol("35%", {"epoch": "e1", "n": 5}))
        self.assertEqual(self.readout(), ["35%", True, [True, True]])
        self.answer_poll(self.new_poll(), self.with_vol("40%", {"epoch": "e1", "n": 6}))
        self.assertEqual(self.readout(), ["40%", False, [False, False]])
        self.shot_tile("speakers", "after-confirm")

    def tile_paint(self, plugin="speakers"):
        return self.browser.execute_script(
            "var cs = getComputedStyle(document.querySelector('.hub-tile[data-plugin=\"' + arguments[0] + '\"]'));"
            "return [cs.backgroundColor, cs.backgroundImage, cs.boxShadow];", plugin)

    def test_pending_readout_screenshot(self):
        self.fixture(STEP_TILES, STEPS)
        self.open("wall", shim=True)
        self.press("vol_up")
        self.assertEqual(self.readout()[:2], ["35%", True])
        # Only the pressed control shows it's waiting: pointer on it, focused and
        # disabled, the tile paints as before (no tint).
        btn = self.browser.execute_script(
            "var b = document.querySelector('.hub-tile[data-plugin=\"speakers\"] .hub-step .hub-act:last-child');"
            "b.focus(); return b;")
        ActionChains(self.browser).move_to_element(btn).perform()
        time.sleep(0.4)  # past the tile's .15 s background transition
        # Against an untouched row tile at the same moment (a poll may flip day/night).
        self.assertEqual(self.tile_paint(), self.tile_paint("radio"))  # no disabled or focused buttons
        self.browser.execute_script("document.getAnimations().forEach(function (a) { a.pause(); a.currentTime = 0; });")
        self.shot_tile("speakers", "wall-L-pending")

    def test_out_of_order_polls_are_dropped(self):
        self.fixture(STEP_TILES, STEPS)
        self.open("wall", shim=True)
        a, b = self.new_poll(), self.new_poll()
        self.answer_poll(b, self.with_vol("50%", {"epoch": "e1", "n": 2}))
        self.answer_poll(a, self.with_vol("20%", {"epoch": "e1", "n": 1}))
        self.assertEqual(self.readout()[0], "50%")

    def test_held_status_is_the_newest(self):
        self.fixture(STEP_TILES, STEPS)
        self.open("wall", shim=True)
        self.browser.execute_script("hubHome.hold(true);")
        a, b = self.new_poll(), self.new_poll()
        self.answer_poll(b, self.with_vol("50%", {"epoch": "e1", "n": 2}))
        self.answer_poll(a, self.with_vol("20%", {"epoch": "e1", "n": 1}))
        self.assertEqual(self.readout()[0], "35%")
        self.browser.execute_script("hubHome.hold(false);")
        self.assertEqual(self.readout()[0], "50%")
        # A held status is still checked against newer ones.
        self.browser.execute_script("hubHome.hold(true);")
        c = self.new_poll()
        self.answer_poll(c, self.with_vol("55%", {"epoch": "e1", "n": 3}))
        self.browser.execute_script("hubHome.hold(false);")
        self.assertEqual(self.readout()[0], "55%")

    def test_a_hub_restart_confirms_with_its_new_process(self):
        self.fixture(STEP_TILES, STEPS)
        self.open("wall", shim=True)
        self.answer_poll(self.new_poll(), self.with_vol("35%", {"epoch": "old", "n": 9}))
        post = self.press("vol_up")
        self.answer_post(post, 200, {"ok": True, "rev": {"epoch": "old", "n": 11}})
        # Race A: the hub restarted after the press; a later poll from the new process confirms it.
        self.answer_poll(self.new_poll(), self.with_vol("40%", {"epoch": "new", "n": 0}))
        self.assertEqual(self.readout(), ["40%", False, [False, False]])
        # The old process's revisions never confirm anything again.
        post = self.press("vol_up")
        self.answer_post(post, 200, {"ok": True, "rev": {"epoch": "new", "n": 2}})
        self.answer_poll(self.new_poll(), self.with_vol("40%", {"epoch": "old", "n": 99}))
        self.assertEqual(self.readout()[1], True)
        self.answer_poll(self.new_poll(), self.with_vol("45%", {"epoch": "new", "n": 2}))
        self.assertEqual(self.readout(), ["45%", False, [False, False]])

    def test_a_press_answered_by_the_new_process(self):
        """Race B: the press itself landed on the restarted hub."""
        self.fixture(STEP_TILES, STEPS)
        self.open("wall", shim=True)
        self.answer_poll(self.new_poll(), self.with_vol("35%", {"epoch": "old", "n": 9}))
        stale = self.new_poll()
        post = self.press("vol_up")
        self.answer_post(post, 200, {"ok": True, "rev": {"epoch": "new", "n": 2}})
        self.answer_poll(stale, self.with_vol("35%", {"epoch": "old", "n": 12}))
        self.assertEqual(self.readout()[1], True)
        self.answer_poll(self.new_poll(), self.with_vol("40%", {"epoch": "new", "n": 2}))
        self.assertEqual(self.readout(), ["40%", False, [False, False]])

    def test_failure_flashes_the_pressed_button_only(self):
        self.fixture(STEP_TILES, STEPS)
        self.open("wall", shim=True)
        post = self.press("vol_down")
        self.answer_post(post, 502, {"ok": False, "error": "That didn't work", "rev": {"epoch": "e1", "n": 4}})
        time.sleep(.1)
        flashed = self.browser.execute_script(
            "return [].map.call(document.querySelectorAll('.hub-tile[data-plugin=\"speakers\"] .hub-act.is-error'),"
            " function (b) { return b.getAttribute('data-act'); });")
        self.assertEqual(flashed, ["vol_down"])
        self.assertEqual(self.readout()[:2], ["35%", False])
        self.wait("return !document.querySelector('.hub-act.is-error')", timeout=4)

    def test_no_answer_gives_up_after_six_seconds(self):
        self.fixture(STEP_TILES, STEPS)
        self.open("wall", shim=True)
        self.press("vol_up")
        polls = self.browser.execute_script("return __polls.length")
        self.assertEqual(self.readout()[1], True)
        time.sleep(5)
        self.assertEqual(self.readout()[1], True)
        self.wait("return __polls.length > arguments[0]", polls, timeout=3)
        self.assertEqual(self.readout(), ["35%", False, [False, False]])

    def test_partial_success_note(self):
        self.fixture(STEP_TILES, STEPS)
        self.open("wall", shim=True)
        post = self.press("vol_down")
        self.answer_post(post, 200, {"ok": True, "message": "Volume changed on 2 of 3 speakers",
                                     "rev": {"epoch": "e1", "n": 4}})
        note = self.wait("var n = document.querySelector('.hub-tile[data-plugin=\"speakers\"] .hub-tile-note');"
                         " return n && n.textContent;")
        self.assertEqual(note, "Volume changed on 2 of 3 speakers")
        self.shot_tile("speakers", "wall-L-partial")
        self.wait("return !document.querySelector('.hub-tile-note')", timeout=6)

    def test_nothing_moves_under_a_finger(self):
        """A status that changes the rows waits while a finger is down and for
        600 ms after; text changes still show."""
        self.fixture(STEP_TILES, STEPS)
        self.open("wall", shim=True)
        # Layout positions in the tile (a pressed tile is scaled; offsets ignore that).
        rects = """var tile = document.querySelector('.hub-tile[data-plugin="speakers"]');
            return [].map.call(tile.querySelectorAll('.hub-act'), function (b) {
                var x = 0, y = 0;
                for (var n = b; n && n !== tile; n = n.offsetParent) { x += n.offsetLeft; y += n.offsetTop; }
                return [b.getAttribute('data-act'), x, y];
            });"""
        # The finger lands on the readout; its tap would open the app (the tile is a link).
        self.browser.execute_script(
            "document.addEventListener('click', function (e) { e.preventDefault(); }, true);")
        self.browser.execute_cdp_cmd("Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 5})
        self.addCleanup(self.browser.execute_cdp_cmd, "Emulation.setTouchEmulationEnabled", {"enabled": False})
        before = self.browser.execute_script(rects)
        x, y = self.browser.execute_script(
            "var r = document.querySelector('.hub-tile[data-plugin=\"speakers\"] [data-row=\"" + LIVING
            + "\"] .hub-step-val').getBoundingClientRect(); return [r.x + r.width / 2, r.y + r.height / 2];")
        self.touch("touchStart", x, y)
        # The kitchen stops: its row goes away, and the living room's song changes.
        data = copy.deepcopy(STEPS)
        del data["speakers"]["rows"][0]
        data["speakers"]["rows"][0]["detail"] = "Towers · Bon Iver"
        self.answer_poll(self.new_poll(), data)
        self.assertEqual(self.browser.execute_script(rects), before)
        detail = ("return document.querySelector('.hub-tile[data-plugin=\"speakers\"] [data-row=\"" + LIVING
                  + "\"] .hub-row-detail').getAttribute('data-text');")
        self.assertEqual(self.browser.execute_script(detail), "Towers · Bon Iver")
        self.touch("touchEnd")
        time.sleep(.3)
        self.assertEqual(self.browser.execute_script(rects), before)
        time.sleep(.6)
        self.assertNotEqual(self.browser.execute_script(rects), before)
        self.assertIsNone(self.browser.execute_script(
            "return document.querySelector('.hub-tile[data-plugin=\"speakers\"] [data-row=\"" + KITCHEN + "\"]');"))
