"""Settings > Home layout: dragging a row by its grip, in a real browser (#587).

The class of bug: the drag listened only on the grip it had captured, then moved
the grip's own row in the DOM, which releases the capture. No move or release
reached the grip after that, so the row stuck where it was, its autoscroll timer
ran on and the next press started a second drag on top. Every drag here moves a
row between groups (so it changes place in the DOM), is made with the mouse, the
pen or a finger, follows the pointer all the way, ends clean (no lifted row, no
transform, no timer left running) and is followed by another drag.

Presses go through HomeEditUiTest's guarded helpers (test_selenium_hold_lint).
"""
from django.contrib.auth import get_user_model
from django.test import tag
from django.urls import reverse
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from BlackDiamondHub.tests import FULL_HOMEPAGE
from hub.modes import tiles_for_mode
from hub.tests import test_home_edit_ui as home_edit_ui
from hub_settings.models import AppSetting
from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint

ROWS = """
return Object.fromEntries([...document.querySelectorAll('.hl-group')].map(g =>
    [g.dataset.key, [...g.querySelectorAll('.hl-row')].map(r => r.dataset.id).filter(id => id !== 'hub:lodge')]));
"""
# Intervals the page starts from now on and hasn't cleared; the pointer each press used.
SPY = """
window.__live = new Set();
const si = window.setInterval, ci = window.clearInterval;
window.setInterval = function () { const id = si.apply(this, arguments); window.__live.add(id); return id; };
window.clearInterval = function (id) { window.__live.delete(id); return ci.apply(this, arguments); };
window.__errs = [];
window.addEventListener('error', e => window.__errs.push(String(e.message)));
document.addEventListener('pointerdown', e => { window.__pid = e.pointerId; window.__ptype = e.pointerType; }, true);
"""
# Where a row is and what a drag left on it.
ROW_STATE = """
const r = document.querySelector('.hl-row[data-id="' + arguments[0] + '"]'), b = r.getBoundingClientRect();
return {top: b.top, left: b.left, width: b.width, lifted: r.classList.contains('is-drag'),
        transform: r.style.transform, style: r.getAttribute('style') || '',
        drags: document.querySelectorAll('.hl-row.is-drag').length,
        holders: document.querySelectorAll('.hl-ph').length, live: window.__live.size};
"""
# The middle of a row's grip, scrolled so the row is well clear of the autoscroll edges.
GRIP = """
const r = document.querySelector('.hl-row[data-id="' + arguments[0] + '"]');
const g = r.querySelector('.hl-grip').getBoundingClientRect();
const x = g.left + g.width / 2, y = g.top + g.height / 2;
const hit = document.elementFromPoint(x, y);
return [x, y, !!(hit && hit.closest('.hl-grip') === r.querySelector('.hl-grip'))];
"""
ROW_BOX = """
const b = document.querySelector('.hl-row[data-id="' + arguments[0] + '"]').getBoundingClientRect();
return [b.left, b.top, b.width, b.height];
"""
# Scroll the page's scroller (the body on Settings pages) by arguments[0]; returns where it is.
SCROLL_BY = """
const b = document.body, o = getComputedStyle(b).overflowY;
const s = (o === 'auto' || o === 'scroll') && b.scrollHeight > b.clientHeight ? b : document.scrollingElement;
s.scrollTop += arguments[0];
return s.scrollTop;
"""


@tag("selenium")
@FULL_HOMEPAGE
class HomeLayoutDragTest(SeleniumTestCase):
    # The guarded press helpers, borrowed (a test may only press through them).
    _ui = home_edit_ui.HomeEditUiTest
    js = _ui.js
    arm_if_hold = _ui.arm_if_hold
    wait_armed = _ui.wait_armed
    press_down = _ui.press_down
    pointer = _ui.pointer
    move_to = _ui.move_to
    lift = _ui.lift
    touch = _ui.touch

    def setUp(self):
        super().setUp()
        self.browser.delete_all_cookies()
        get_user_model().objects.create_user("staff", password="pw-12345", is_staff=True, is_superuser=True)
        # Stefan's case: tiles in "More", dragged up into "In the lodge".
        groups = {key: [t["id"] for t in tiles]
                  for key, _title, tiles in tiles_for_mode(None, include_empty=True, layout={})}
        lodge = [t for t in groups["lodge"] if t != "hub:lodge"]
        self.assertGreaterEqual(len(lodge), 5, groups)
        self.lodge, self.more = lodge[:-3], lodge[-3:]
        AppSetting.objects.update_or_create(app_id="hub", key="home_layout", defaults={"value": {"groups": [
            {"key": "mountain", "title": "Outside", "tiles": [{"id": t, "size": "m"} for t in groups["mountain"]]},
            {"key": "lodge", "title": "In the lodge", "tiles": [{"id": t, "size": "m"} for t in ["hub:lodge"] + self.lodge]},
            {"key": "more", "title": "More", "tiles": [{"id": t, "size": "m"} for t in self.more]},
        ]}})
        self.addCleanup(self.browser.execute_cdp_cmd, "Emulation.setDeviceMetricsOverride",
                        {"width": 1920, "height": 1080, "deviceScaleFactor": 1, "mobile": False})

    def open(self, width=1920, height=1080, mobile=False):
        self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": height, "deviceScaleFactor": 1, "mobile": mobile})
        if mobile:
            # A touch screen from the start, like a phone.
            self.browser.execute_cdp_cmd("Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 5})
            self.addCleanup(self.browser.execute_cdp_cmd, "Emulation.setTouchEmulationEnabled", {"enabled": False})
        login_via_browser(self.browser, self.live_server_url, "staff", "pw-12345")
        self.browser.get(self.live_server_url + reverse("hub_settings_home"))
        wait_for_paint(self.browser)
        self.js(SPY)
        # The last row of "In the lodge" near the top, so it and "More" are both on screen, clear
        # of the autoscroll edges. (Settings pages scroll the body, not the window.)
        self.js(SCROLL_BY, self.js(ROW_BOX, self.lodge[-1])[1] - 200)
        wait_for_paint(self.browser)

    def rows(self):
        return self.js(ROWS)

    def state(self, row):
        return self.js(ROW_STATE, row)

    def grip(self, row):
        x, y, hit = self.js(GRIP, row)
        self.assertTrue(hit, f"{row}'s grip is covered at ({x:.0f}, {y:.0f})")
        self.assertTrue(90 < y < self.js("return innerHeight") - 90, f"{row}'s grip is near an edge at y={y:.0f}")
        return x, y

    # One pointer, whatever kind: down, move, up and cancel.
    def down(self, kind, x, y):
        if kind == "touch":
            self.touch("touchStart", x, y)
        else:
            self.press_down((x, y), kind)

    def go(self, kind, x, y):
        if kind == "touch":
            self.touch("touchMove", round(x), round(y))
        else:
            self.move_to(x, y, kind)
        wait_for_paint(self.browser)  # Chrome hands a touch's later moves over on the next frame

    def up(self, kind):
        if kind == "touch":
            self.touch("touchEnd")
        else:
            self.lift(kind)

    def drag(self, kind, row, onto, steps=8):
        """Drag ``row`` by its grip onto the top half of row ``onto`` (so it lands just above
        it), checking it follows the pointer the whole way, and let go."""
        x0, y0 = self.grip(row)
        top0 = self.state(row)["top"]
        grab = y0 - top0
        self.down(kind, x0, y0)
        try:
            self.assertEqual(self.js("return window.__ptype"), kind, "the press is the pointer it says")
            self.assertTrue(self.state(row)["lifted"], f"{kind}: the row lifts")
            left, top, _w, h = self.js(ROW_BOX, onto)
            x1, y1 = x0, top + h * 0.3
            for i in range(1, steps + 1):
                x, y = x0 + (x1 - x0) * i / steps, y0 + (y1 - y0) * i / steps
                self.go(kind, x, y)
                s = self.state(row)
                self.assertTrue(s["lifted"], f"{kind}: the row is still held at step {i}")
                self.assertAlmostEqual(s["top"], y - grab, delta=3,
                                       msg=f"{kind}: the row follows the pointer at step {i} ({s})")
                self.assertEqual(s["drags"], 1, f"{kind}: one row held at step {i}")
            # Settle on the target so the drop place catches up with the last move.
            self.go(kind, x1, y1 + 1)
            self.go(kind, x1, y1)
        finally:
            self.up(kind)
        WebDriverWait(self.browser, 3).until(lambda d: not self.state(row)["lifted"], f"{kind}: the drag never ended")
        self.assert_clean(kind, row)

    def assert_clean(self, what, row):
        s = self.state(row)
        self.assertEqual((s["lifted"], s["drags"], s["holders"], s["transform"], s["style"]),
                         (False, 0, 0, "", ""), f"{what}: the drag left something behind ({s})")
        self.assertEqual(s["live"], 0, f"{what}: the drag left its autoscroll timer running")
        self.assertEqual(self.js("return window.__errs"), [], what)

    def assert_before(self, row, onto, group):
        rows = self.rows()
        self.assertIn(row, rows[group], rows)
        self.assertEqual(rows[group].index(row) + 1, rows[group].index(onto), rows)

    def drag_up_and_back(self, kind):
        a, b = self.more[0], self.more[1]
        last = self.lodge[-1]
        self.drag(kind, a, last)
        self.assert_before(a, last, "lodge")
        # The next drag works too: a second row the same way, then the first one back down.
        self.drag(kind, b, a)
        self.assert_before(b, a, "lodge")
        self.drag(kind, a, self.more[2])
        self.assert_before(a, self.more[2], "more")
        self.assertEqual(self.rows()["lodge"], self.lodge[:-1] + [b, last])

    def test_mouse_drags_a_row_into_another_group_and_again_and_saves(self):
        self.open()
        self.drag_up_and_back("mouse")
        want = self.rows()
        self.js(SCROLL_BY, -100000)  # back up, clear of the page header
        wait_for_paint(self.browser)
        self.browser.find_element(By.CSS_SELECTOR, "button[data-save]").click()

        def saved():
            groups = AppSetting.objects.get(app_id="hub", key="home_layout").value["groups"]
            return {g["key"]: [t["id"] for t in g["tiles"] if t["id"] != "hub:lodge"] for g in groups if g["key"] in want}

        WebDriverWait(self.browser, 10).until(lambda d: saved() == want, "the new order was never saved")

    def test_pen_drags_a_row_into_another_group_and_again(self):
        self.open()
        self.drag_up_and_back("pen")

    def test_holding_a_row_at_the_edge_scrolls_the_page_to_another_group(self):
        # Settings pages scroll the body: a drag that scrolled the window never got there.
        self.open()
        self.js(SCROLL_BY, -100000)
        row, onto = self.lodge[0], self.more[2]
        x, y = self.grip(row)
        self.assertGreater(self.js(ROW_BOX, onto)[1], self.js("return innerHeight"), "the target starts off the screen")
        self.press_down((x, y))
        try:
            bottom = self.js("return innerHeight") - 10
            self.move_to(x, y + 20)
            self.move_to(x, bottom)
            clear = bottom - 80  # above the autoscroll edge
            WebDriverWait(self.browser, 5, poll_frequency=0.05).until(
                lambda d: sum(self.js(ROW_BOX, onto)[1::2]) < clear,
                "holding the row at the bottom edge never scrolled the target into view")
            _l, top, _w, h = self.js(ROW_BOX, onto)
            self.move_to(x, top + h * 0.3)
            self.move_to(x, top + h * 0.3 + 1)
        finally:
            self.lift()
        WebDriverWait(self.browser, 3).until(lambda d: not self.state(row)["lifted"], "the drag never ended")
        self.assert_clean("autoscroll", row)
        self.assert_before(row, onto, "more")

    def test_a_finger_drags_a_row_into_another_group_and_again_on_a_phone(self):
        self.open(390, 844, True)
        self.drag_up_and_back("touch")

    def test_a_cancelled_touch_or_a_lost_capture_ends_the_drag(self):
        self.open(390, 844, True)
        row = self.more[0]
        x, y = self.grip(row)
        self.touch("touchStart", x, y)
        self.touch("touchMove", round(x), round(y - 40))
        self.assertTrue(self.state(row)["lifted"])
        self.touch("touchCancel")
        WebDriverWait(self.browser, 3).until(lambda d: not self.state(row)["lifted"], "cancel never ended it")
        self.assert_clean("touchcancel", row)
        # The page loses the pen's capture (as when the browser takes the pointer over).
        row = self.more[1]
        x, y = self.grip(row)
        self.press_down((x, y), "pen")
        try:
            self.move_to(x, y - 30, "pen")
            self.assertTrue(self.state(row)["lifted"])
            self.js("const g = document.querySelector('.hl-row.is-drag .hl-grip');"
                    "if (g.hasPointerCapture(window.__pid)) g.releasePointerCapture(window.__pid);")
            self.move_to(x, y - 40, "pen")  # the loss is reported with the pointer's next event
            WebDriverWait(self.browser, 3).until(lambda d: not self.state(row)["lifted"], "lost capture never ended it")
            self.assert_clean("lostpointercapture", row)
        finally:
            self.lift("pen")
        # And a drag after both works.
        self.drag("touch", self.more[2], self.lodge[-1])
        self.assert_before(self.more[2], self.lodge[-1], "lodge")

    def test_a_second_pointer_does_not_start_a_second_drag(self):
        self.open(390, 844, True)
        a, b = self.more[0], self.more[1]
        x, y = self.grip(a)
        bx, by = self.grip(b)
        self.touch("touchStart", x, y)
        self.touch("touchMove", round(x), round(y - 20))
        # The mouse presses another row's grip while the finger holds the first.
        self.press_down((bx, by))
        try:
            self.move_to(bx, by - 30)
            s = self.state(b)
            self.assertEqual((s["lifted"], s["drags"]), (False, 1), s)
        finally:
            self.lift()
        self.assertTrue(self.state(a)["lifted"], "the finger still holds its row")
        self.touch("touchEnd")
        WebDriverWait(self.browser, 3).until(lambda d: not self.state(a)["lifted"])
        self.assert_clean("two pointers", a)
