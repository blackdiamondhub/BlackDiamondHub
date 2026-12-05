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

    # #512: decorative art is not content. A page whose art is pinned along
    # the bottom (e.g. snow report's mountain silhouette: fixed, full width,
    # aria-hidden) still gets its chevron. Being fixed or aria-hidden does not
    # make text or controls art: they still count.
    #
    # In a 1280-wide window the rows leave a gutter either side and the chevron
    # takes the left one, centred near x 302; `extra` puts things there.
    PAGE = """
    const [art, bar, extra] = arguments;
    const wrap = document.createElement('div');
    wrap.id = 'sh-page';
    wrap.style.cssText = 'position:absolute;z-index:30;top:70px;left:calc(50% - 300px);width:600px';
    wrap.innerHTML = Array.from({length: 40}, (_, i) =>
        `<p class="sh-row" style="margin:0 0 20px;line-height:40px;background:#234;color:#fff">Line ${i}</p>`).join('');
    document.body.appendChild(wrap);
    if (art) {
        const ns = 'http://www.w3.org/2000/svg', svg = document.createElementNS(ns, 'svg');
        svg.id = 'sh-art';
        svg.setAttribute('viewBox', '0 0 1200 200');
        svg.setAttribute('preserveAspectRatio', 'none');
        svg.setAttribute('aria-hidden', 'true');
        svg.style.cssText = 'position:fixed;left:0;right:0;bottom:0;width:100%;height:160px;z-index:0;pointer-events:none';
        svg.innerHTML = '<path d="M0 200 L0 120 L300 40 L600 110 L900 20 L1200 90 L1200 200 Z" fill="#345"/>';
        document.body.appendChild(svg);
    }
    if (bar) {
        const b = document.createElement('div');
        b.id = 'sh-bar';
        b.style.cssText = 'position:fixed;left:0;right:0;bottom:0;height:56px;z-index:40';
        // Where the chevron would sit in the left gutter if the bar were skipped whole.
        b.innerHTML = '<button id="sh-bar-btn" style="position:absolute;left:200px;top:6px;width:120px;height:44px">Save</button>';
        document.body.appendChild(b);
    }
    if (extra) document.body.insertAdjacentHTML('beforeend', extra);
    window.hubScrollHint.refresh();
    """
    # The page's own hint and what it lies over: .sh-row and .sh-block boxes,
    # and #sh-bar-btn.
    PAGE_HINT = """
    const hints = Array.from(document.querySelectorAll('body > .hub-scroll-hint'));
    const hint = hints.find(h => h.classList.contains('on'));
    if (!hint) return {count: hints.length, on: false, over: []};
    const h = hint.getBoundingClientRect(), out = [];
    const meet = (r) => r.width > 0 && r.left < h.right && h.left < r.right && r.top < h.bottom && h.top < r.bottom;
    document.querySelectorAll('.sh-row, .sh-block, #sh-bar-btn').forEach(e => {
        if (meet(e.getBoundingClientRect())) out.push(e.textContent); });
    return {count: hints.length, on: true, over: out, gutter: hint.classList.contains('gutter'),
            box: [h.left, h.top, h.width, h.height].map(Math.round)};
    """

    def page_hint(self):
        return self.browser.execute_script(self.PAGE_HINT)

    def test_fixed_decorative_art_does_not_hide_the_page_chevron(self):
        b = self.browser
        b.execute_script(self.PAGE, True, False, None)
        WebDriverWait(b, 5).until(lambda d: self.page_hint()["on"], "chevron beside the rows, over the art")
        hint = self.page_hint()
        self.assertTrue(hint["gutter"], hint)
        self.assertEqual(hint["over"], [])
        # It still goes at the end of the page.
        b.execute_script("window.scrollTo(0, document.documentElement.scrollHeight)")
        WebDriverWait(b, 5).until(lambda d: not self.page_hint()["on"])

    def test_controls_pinned_along_the_bottom_still_count(self):
        # A fixed bar with a button is not art: the chevron goes beside the
        # rows and clear of the button, never over it.
        b = self.browser
        b.execute_script(self.PAGE, True, True, None)
        WebDriverWait(b, 5).until(lambda d: self.page_hint()["on"])
        hint = self.page_hint()
        self.assertTrue(hint["gutter"], hint)
        self.assertEqual(hint["over"], [])

    def assert_page_chevron_avoids(self, extra):
        b = self.browser
        b.execute_script(self.PAGE, True, False, extra)
        WebDriverWait(b, 5).until(lambda d: self.page_hint()["on"], "chevron in the other gutter")
        hint = self.page_hint()
        self.assertTrue(hint["gutter"], hint)
        self.assertEqual(hint["over"], [], hint)

    def test_text_in_a_fixed_footer_still_counts(self):
        self.assert_page_chevron_avoids(
            '<div style="position:fixed;left:0;right:0;bottom:0;height:56px;z-index:40">'
            '<span class="sh-block" style="position:absolute;left:200px;top:16px;width:120px;color:#fff">'
            'Lifts open</span></div>')

    def test_visible_aria_hidden_text_still_counts(self):
        self.assert_page_chevron_avoids(
            '<div class="sh-block" aria-hidden="true" style="position:absolute;z-index:40;left:200px;'
            'top:calc(100vh - 50px);width:120px;line-height:30px;color:#fff">12 cm new</div>')

    def test_control_inside_an_aria_hidden_wrapper_still_counts(self):
        self.assert_page_chevron_avoids(
            '<div aria-hidden="true" style="position:absolute;z-index:40;left:200px;top:calc(100vh - 50px);'
            'width:120px"><span><button class="sh-block" style="width:120px;height:40px">Go</button></span></div>')

    # Icon-only controls have no text to find, but a control is never art.
    ICON = '<path d="M2 2h20v20H2z" fill="#fff"/>'

    def test_fixed_icon_only_summary_still_counts(self):
        self.assert_page_chevron_avoids(
            '<details style="position:fixed;z-index:40;left:200px;bottom:10px;width:120px;margin:0">'
            '<summary class="sh-block" style="display:block;height:40px">'
            f'<svg width="24" height="24" viewBox="0 0 24 24">{self.ICON}</svg></summary>'
            '<p>Details</p></details>')

    def test_fixed_svg_button_still_counts(self):
        self.assert_page_chevron_avoids(
            '<svg class="sh-block" role="button" tabindex="0" aria-label="Close" viewBox="0 0 24 24"'
            ' style="position:fixed;z-index:40;left:200px;bottom:10px;width:120px;height:40px">'
            f'{self.ICON}</svg>')

    def test_control_inside_an_aria_hidden_wrapper_counts_in_an_inner_scroller(self):
        # As the fade test below, but the strip along the bottom holds a button:
        # the full-width fade would cover it, so the chevron goes beside it.
        b = self.browser
        b.execute_script(
            "const box = document.createElement('div'); box.id = 'sh-box';"
            "box.style.cssText = 'position:fixed;z-index:50;left:100px;top:100px;width:600px;height:300px;"
            "overflow-y:auto;background:#123';"
            "box.innerHTML = '<p class=\"sh-row\" style=\"margin:0;line-height:40px;color:#fff\">Line 0</p>'"
            " + '<div style=\"height:1200px\"></div>'"
            " + '<div aria-hidden=\"true\" style=\"position:sticky;bottom:0;height:60px\"><span>'"
            " + '<button class=\"sh-row\" style=\"margin:10px 0 0 240px;width:120px;height:40px\">Go</button>'"
            " + '</span></div>';"
            "document.body.appendChild(box); window.hubScrollHint.refresh();")
        WebDriverWait(b, 5).until(lambda d: self.hint_on() is True)
        self.assertTrue(self.hint_box()[3], self.hint_box())
        self.assertEqual(b.execute_script(self.PAINTED_OVER), [])

    def test_decorative_element_does_not_suppress_the_fade(self):
        # One line at the top and art stuck along the bottom of the scroller:
        # the band holds only art, so the full-width fade shows. The same art
        # without aria-hidden counts as content (an image) and takes the band.
        b = self.browser
        b.execute_script(
            "const box = document.createElement('div'); box.id = 'sh-box';"
            "box.style.cssText = 'position:fixed;z-index:50;left:100px;top:100px;width:600px;height:300px;"
            "overflow-y:auto;background:#123';"
            "box.innerHTML = '<p class=\"sh-row\" style=\"margin:0;line-height:40px;color:#fff\">Line 0</p>'"
            " + '<div style=\"height:1200px\"></div>'"
            " + '<svg id=\"sh-art\" aria-hidden=\"true\" viewBox=\"0 0 600 60\" preserveAspectRatio=\"none\"'"
            " + ' style=\"position:sticky;bottom:0;display:block;width:100%;height:60px\">'"
            " + '<path d=\"M0 60 L300 0 L600 60 Z\" fill=\"#456\"/></svg>';"
            "document.body.appendChild(box); window.hubScrollHint.refresh();")
        WebDriverWait(b, 5).until(lambda d: self.hint_on() is True)
        self.assertEqual(self.hint_box()[1:], [600, 80, False])
        b.execute_script("document.getElementById('sh-art').removeAttribute('aria-hidden')")
        WebDriverWait(b, 5).until(lambda d: self.hint_on() is False)
