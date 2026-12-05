from django.test import tag
from selenium.webdriver.support.ui import WebDriverWait

from tests.selenium_helpers import SeleniumTestCase, wait_for_paint

LIST = """
const box = document.createElement('div');
box.id = 'sh-box';
box.style.cssText = 'position:fixed;left:100px;top:100px;width:400px;height:300px;overflow-y:auto';
if (arguments[0]) box.dataset.scrollHint = arguments[0];
box.innerHTML = '<div style="height:1200px"></div>';
document.body.appendChild(box);
window.hubScrollHint.refresh();
"""


@tag("selenium")
class ScrollHintTest(SeleniumTestCase):
    """base.html's shared chevron on scroll containers it finds by itself."""

    def setUp(self):
        super().setUp()
        self.browser.set_window_size(1280, 800)
        self.browser.get(f"{self.live_server_url}/accounts/login/")
        wait_for_paint(self.browser)

    def hint_on(self):
        return self.browser.execute_script(
            "const h = document.getElementById('sh-box').parentNode.querySelector(':scope > .hub-scroll-hint');"
            "return h ? h.classList.contains('on') : null")

    def test_inner_scroller_gets_a_chevron_until_the_end(self):
        b = self.browser
        b.execute_script(LIST, None)
        self.assertEqual(b.execute_script("const e = document.getElementById('sh-box'); return e.offsetWidth - e.clientWidth"), 0)
        WebDriverWait(b, 5).until(lambda d: self.hint_on() is True)
        # Nothing under it: the full-width fade, as before.
        self.assertEqual(self.hint_box()[1:], [400, 80, False])
        b.execute_script("const e = document.getElementById('sh-box'); e.scrollTop = e.scrollHeight")
        WebDriverWait(b, 5).until(lambda d: self.hint_on() is False)

    def test_chevron_hides_while_something_covers_the_scroller(self):
        b = self.browser
        b.execute_script(LIST, None)
        WebDriverWait(b, 5).until(lambda d: self.hint_on() is True)
        b.execute_script(
            "const o = document.createElement('div'); o.id = 'sh-cover';"
            "o.style.cssText = 'position:fixed;inset:0;z-index:999;background:#000';"
            "document.body.appendChild(o)")
        WebDriverWait(b, 5).until(lambda d: self.hint_on() is False)
        b.execute_script("document.getElementById('sh-cover').remove()")
        WebDriverWait(b, 5).until(lambda d: self.hint_on() is True)

    def test_opt_out(self):
        self.browser.execute_script(LIST, "off")
        self.assertIsNone(self.hint_on())

    # #484: the hint never lies over text, a control or a row, even one the
    # edge of the scroller cuts off. Rows are [width, left margin, height, gap after].
    ROWS = """
    const box = document.createElement('div');
    box.id = 'sh-box';
    // Above the login card, so nothing on the page covers it.
box.style.cssText = 'position:fixed;z-index:50;left:100px;top:100px;width:600px;height:300px;overflow-y:auto;background:#123';
    box.innerHTML = arguments[0].map(([w, l, h, g, tag], i) => tag === 'p'
        ? `<p class="sh-row" style="margin:0 0 ${g}px ${l}px;width:${w}px;line-height:${h}px;color:#fff">Line ${i}</p>`
        : `<button class="sh-row" style="display:block;margin:0 0 ${g}px ${l}px;height:${h}px;width:${w}px">Row ${i}</button>`
    ).join('');
    document.body.appendChild(box);
    window.hubScrollHint.refresh();
    """
    # What the hint paints over now: rows and text boxes inside the scroller's
    # visible area that meet the hint while it is painted at all.
    PAINTED_OVER = """
    const box = document.getElementById('sh-box'), b = box.getBoundingClientRect();
    const hint = box.parentNode.querySelector(':scope > .hub-scroll-hint');
    if (!hint || parseFloat(getComputedStyle(hint).opacity) === 0) return [];
    const h = hint.getBoundingClientRect(), out = [];
    const meet = (r) => {
        const t = Math.max(r.top, b.top), btm = Math.min(r.bottom, b.bottom);
        return btm > t && r.left < h.right && h.left < r.right && t < h.bottom && h.top < btm;
    };
    box.querySelectorAll('.sh-row').forEach(e => { if (meet(e.getBoundingClientRect())) out.push(e.textContent); });
    const w = document.createTreeWalker(box, NodeFilter.SHOW_TEXT), range = document.createRange();
    for (let n = w.nextNode(); n; n = w.nextNode()) {
        range.selectNodeContents(n);
        for (const r of range.getClientRects()) if (meet(r)) out.push('text: ' + n.nodeValue);
    }
    return out;
    """

    def hint_box(self):
        return self.browser.execute_script(
            "const h = document.getElementById('sh-box').parentNode.querySelector(':scope > .hub-scroll-hint');"
            "const r = h.getBoundingClientRect(); return [Math.round(r.left), Math.round(r.width), Math.round(r.height),"
            " h.classList.contains('gutter')]")

    def frames(self, n=2):
        self.browser.execute_async_script(
            "const done = arguments[arguments.length - 1]; let n = arguments[0];"
            "const f = () => (--n > 0 ? requestAnimationFrame(f) : done()); requestAnimationFrame(f)", n)

    def assert_never_paints_over(self, upto=900):
        """Step through the list, then sweep it with smooth scrolls, checking
        every frame the hint is painted in (a capture listener's frame runs
        after scrollhint.js has placed it, just before the paint)."""
        b = self.browser
        shown = 0
        for top in range(0, upto, 7):
            b.execute_script("document.getElementById('sh-box').scrollTop = arguments[0]", top)
            self.frames()
            self.assertEqual(b.execute_script(self.PAINTED_OVER), [], f"scrolled to {top}")
            shown += bool(self.hint_on())
        b.execute_script(
            "const check = new Function(arguments[0]); window.__shBad = [];"
            "const box = document.getElementById('sh-box');"
            "box.addEventListener('scroll', () => requestAnimationFrame(() => {"
            "  const o = check(); if (o.length) window.__shBad.push([box.scrollTop, o]); }));", self.PAINTED_OVER)
        for target in (upto, 0, upto // 2, upto):
            b.execute_script("document.getElementById('sh-box').scrollTo({top: arguments[0], behavior: 'smooth'})", target)
            self.frames(40)
        self.assertEqual(b.execute_script("return window.__shBad"), [], "painted over a row mid-scroll")
        return shown

    def test_chevron_moves_beside_rows_it_would_cover(self):
        # Rows down the left half; the right half is empty: a bare chevron there.
        b = self.browser
        b.execute_script(self.ROWS, [[300, 0, 40, 30, "button"]] * 14)
        WebDriverWait(b, 5).until(lambda d: self.hint_on() is True)
        left, width, height, gutter = self.hint_box()
        self.assertTrue(gutter)
        self.assertGreaterEqual(left, 100 + 300)
        self.assertEqual(b.execute_script(self.PAINTED_OVER), [])
        self.assertGreater(self.assert_never_paints_over(), 50, "the chevron stays up beside the rows")

    def test_staggered_rows_keep_it_clear_of_each_row(self):
        # Rows and lines of text left, right and full width in turn: the chevron
        # finds the gap beside whichever is at the bottom, or goes.
        b = self.browser
        rows = []
        for i in range(8):
            rows += [[260, 0, 40, 24, "button"], [260, 340, 40, 24, "p"], [600, 0, 40, 24, "button"]]
        b.execute_script(self.ROWS, rows)
        self.frames(3)
        self.assert_never_paints_over(1500)

    def test_chevron_shrinks_under_full_width_rows_or_goes(self):
        # Full-width rows with 60 px between them: no gutter. Under the last
        # whole row there is room for a short fade; a row cut off by the bottom
        # edge leaves no room, so no chevron (the cut-off row says "more").
        b = self.browser
        b.execute_script(self.ROWS, [[600, 0, 40, 60, "button"]] * 12)
        WebDriverWait(b, 5).until(lambda d: self.hint_on() is True)
        left, width, height, gutter = self.hint_box()
        self.assertFalse(gutter)
        self.assertEqual(width, 600)
        self.assertLess(height, 60)
        self.assertEqual(b.execute_script(self.PAINTED_OVER), [])
        b.execute_script("document.getElementById('sh-box').scrollTop = 20")  # a row cut off at 280-300
        WebDriverWait(b, 5).until(lambda d: self.hint_on() is False)
        self.assertEqual(float(b.execute_script(
            "return getComputedStyle(document.getElementById('sh-box').parentNode"
            ".querySelector(':scope > .hub-scroll-hint')).opacity")), 0, "gone at once, no fade over the row")
        self.assert_never_paints_over()

    def test_no_chevron_on_a_phone(self):
        b = self.browser
        b.execute_cdp_cmd("Emulation.setDeviceMetricsOverride",
                          {"width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True})
        self.addCleanup(b.execute_cdp_cmd, "Emulation.clearDeviceMetricsOverride", {})
        b.execute_script(LIST.replace("left:100px", "left:0").replace("width:400px", "width:390px"), None)
        self.frames(3)
        self.assertFalse(self.hint_on())
        b.execute_cdp_cmd("Emulation.clearDeviceMetricsOverride", {})
        WebDriverWait(b, 5).until(lambda d: self.hint_on() is True)
