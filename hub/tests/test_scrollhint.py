from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase, tag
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

# hitControls(hint): the controls painted under a hint, found by hit-testing
# points across its box (the hint itself takes no pointer events), every
# layer at each, down to a fixture marked data-test-cover (an opaque test page
# laid over the login form). Nothing else ends the search: an opaque-looking
# layer can be see-through (an opacity:.25 parent). This checks what the
# browser paints, not the geometry scrollhint.js works from (#105).
HIT = """
const HIT_CONTROL = 'a[href], button, summary, input, select, textarea, label, audio[controls], '
    + 'video[controls], [role=button], [role=link], [role=switch], [role=checkbox], '
    + '[tabindex]:not([tabindex="-1"])';
const hitControls = (hint) => {
    const h = hint.getBoundingClientRect(), out = [];
    for (let x = h.left + 2; x < h.right; x += 12) for (let y = h.top + 2; y < h.bottom; y += 8) {
        if (x >= innerWidth || y >= innerHeight) continue;
        // Every layer under the point, not only the topmost (#105 review).
        for (const e of document.elementsFromPoint(x, y)) {
            const c = e.closest(HIT_CONTROL);
            if (c && !out.includes(c)) out.push(c);
            if (e.hasAttribute('data-test-cover')) break;
        }
    }
    return out.map(c => c.id || c.getAttribute('aria-label') || c.textContent.trim() || c.tagName);
};
"""


# Phones turned sideways: iPhone 14, iPhone SE/8, iPhone 14 Pro Max.
LANDSCAPE_PHONES = ((844, 390), (667, 375), (932, 430))


class ScrollHintSourceTest(SimpleTestCase):
    def test_a_phone_is_narrow_or_short(self):
        # UI rule 23: at most 600 px wide or at most 500 px tall, so a phone
        # turned sideways counts. bdh-sdk's bdh/scrollhint.js is a byte-for-byte
        # copy of this file; its tests check the same line.
        js = (Path(settings.BASE_DIR) / "hub" / "static" / "hub" / "scrollhint.js").read_text(encoding="utf-8")
        self.assertIn("var PHONE = window.matchMedia ? window.matchMedia('(max-width: 600px), (max-height: 500px)')"
                      " : { matches: false };", js)
        self.assertEqual(js.count("matchMedia("), 1, "one phone test")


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
    box.dataset.testCover = '';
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
    # The same, by hit-testing (HIT): controls painted under the box's hint.
    BOX_HIT = HIT + """
    const hint = document.getElementById('sh-box').parentNode.querySelector(':scope > .hub-scroll-hint');
    return hint && parseFloat(getComputedStyle(hint).opacity) > 0 ? hitControls(hint) : [];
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

    def scroll_page(self, y):
        """Put the page at scrollTop `y` now. The hub's Bootstrap sets
        `scroll-behavior: smooth` on <html>, so a plain window.scrollTo only
        starts an animation; on a slow runner the next sample then reads the
        chevron mid-scroll (#527). Jump instantly and check it landed."""
        b = self.browser
        b.execute_script("window.scrollTo({top: arguments[0], behavior: 'instant'})", y)
        self.assertEqual(b.execute_script("return Math.round(document.scrollingElement.scrollTop)"), round(y),
                         "the page is where the test put it")
        self.frames()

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
            self.assertEqual(b.execute_script(self.BOX_HIT), [], f"scrolled to {top}")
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

    def test_no_chevron_on_a_phone_turned_sideways(self):
        # A phone is at most 600 px wide or at most 500 px tall (UI rule 23,
        # bdh-sdk#111). The box leaves a gutter either side, so without the
        # height check the chevron would show in it. The login form is hidden:
        # at these widths it fills the gutter, and the chevron would stay off
        # for that reason alone.
        b = self.browser
        self.addCleanup(b.execute_cdp_cmd, "Emulation.clearDeviceMetricsOverride", {})
        b.execute_script("for (const e of document.body.children) e.style.display = 'none';")
        b.execute_script(LIST.replace("top:100px", "top:40px"), None)
        for width, height in LANDSCAPE_PHONES:
            with self.subTest(size=f"{width}x{height}"):
                b.execute_cdp_cmd("Emulation.setDeviceMetricsOverride",
                                  {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": True})
                b.execute_script("document.getElementById('sh-box').scrollTop = 0; window.hubScrollHint.refresh()")
                self.frames(3)
                self.assertFalse(self.hint_on())
                b.execute_script("document.getElementById('sh-box').scrollTop = 100")
                self.frames(3)
                self.assertFalse(self.hint_on(), "after scrolling")
                # One pixel taller than a phone: the same box gets its chevron.
                b.execute_cdp_cmd("Emulation.setDeviceMetricsOverride",
                                  {"width": width, "height": 501, "deviceScaleFactor": 1, "mobile": True})
                b.execute_script("document.getElementById('sh-box').scrollTop = 0; window.hubScrollHint.refresh()")
                WebDriverWait(b, 5).until(lambda d: self.hint_on() is True)

    # #512: decorative art is not content. A page whose art is pinned along
    # the bottom (e.g. snow report's mountain silhouette: fixed, full width,
    # aria-hidden) still gets its chevron. Being fixed or aria-hidden does not
    # make text or controls art: they still count.
    #
    # In a 1280-wide window the rows leave a gutter either side and the chevron
    # takes the right one (#105), its box at 946-1010; `extra` puts things
    # there (EXTRA_LEFT).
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
        // Where the chevron would sit in the right gutter if the bar were skipped whole.
        b.innerHTML = '<button id="sh-bar-btn" style="position:absolute;left:calc(50% + 290px);top:6px;width:120px;height:44px">Save</button>';
        document.body.appendChild(b);
    }
    if (extra) document.body.insertAdjacentHTML('beforeend', extra);
    window.hubScrollHint.refresh();
    """
    # The page's own hint and what it lies over: .sh-row and .sh-block boxes,
    # and #sh-bar-btn. `hit` is what is painted under it, found by hit-testing
    # (HIT), not by the geometry scrollhint.js itself uses.
    PAGE_HINT = HIT + """
    const hints = Array.from(document.querySelectorAll('body > .hub-scroll-hint'));
    const hint = hints.find(h => h.classList.contains('on'));
    if (!hint) return {count: hints.length, on: false, over: [], hit: []};
    const h = hint.getBoundingClientRect(), out = [];
    const meet = (r) => r.width > 0 && r.left < h.right && h.left < r.right && r.top < h.bottom && h.top < r.bottom;
    document.querySelectorAll('.sh-row, .sh-block, #sh-bar-btn').forEach(e => {
        if (meet(e.getBoundingClientRect())) out.push(e.textContent); });
    return {count: hints.length, on: true, over: out, gutter: hint.classList.contains('gutter'),
            box: [h.left, h.top, h.width, h.height].map(Math.round), hit: hitControls(hint)};
    """
    # Left edge of an `extra` that covers the chevron's right-gutter spot.
    EXTRA_LEFT = "left:calc(50% + 290px)"

    def page_hint(self):
        return self.browser.execute_script(self.PAGE_HINT)

    def test_fixed_decorative_art_does_not_hide_the_page_chevron(self):
        b = self.browser
        b.execute_script(self.PAGE, True, False, None)
        WebDriverWait(b, 5).until(lambda d: self.page_hint()["on"], "chevron beside the rows, over the art")
        hint = self.page_hint()
        self.assertTrue(hint["gutter"], hint)
        self.assertEqual(hint["over"], [])
        # Right of the rows, where the `extra` tests below put things.
        width = b.execute_script("return innerWidth")
        self.assertGreaterEqual(hint["box"][0], width // 2 + 300, hint)
        self.assertLess(hint["box"][0], width // 2 + 410, hint)
        # It still goes at the end of the page.
        self.scroll_page(b.execute_script("const e = document.scrollingElement; return e.scrollHeight - e.clientHeight"))
        WebDriverWait(b, 5).until(lambda d: not self.page_hint()["on"])

    def assert_page_chevron_avoids(self, show=True):
        """The chevron is up (if `show`), and over neither the rows nor the
        thing in its spot, by geometry or by hit-testing. A fixed thing there
        keeps it from the gutter (it stays on its side), so it may go."""
        b = self.browser
        if show:
            WebDriverWait(b, 5).until(lambda d: self.page_hint()["on"], "chevron beside the rows")
        else:
            self.frames(5)
        hint = self.page_hint()
        self.assertEqual(hint["over"], [], hint)
        self.assertEqual(hint["hit"], [], hint)
        return hint

    def test_controls_pinned_along_the_bottom_still_count(self):
        # A fixed bar with a button is not art: the chevron never lies over the button.
        self.browser.execute_script(self.PAGE, True, True, None)
        self.assert_page_chevron_avoids(show=False)

    def test_text_in_a_fixed_footer_still_counts(self):
        self.browser.execute_script(self.PAGE, True, False,
            '<div style="position:fixed;left:0;right:0;bottom:0;height:56px;z-index:40">'
            f'<span class="sh-block" style="position:absolute;{self.EXTRA_LEFT};top:16px;width:120px;color:#fff">'
            'Lifts open</span></div>')
        self.assert_page_chevron_avoids(show=False)

    def test_visible_aria_hidden_text_still_counts(self):
        self.browser.execute_script(self.PAGE, True, False,
            f'<div class="sh-block" aria-hidden="true" style="position:absolute;z-index:40;{self.EXTRA_LEFT};'
            'top:calc(100vh - 50px);width:max-content;line-height:30px;color:#fff">12 cm new</div>')
        self.assert_page_chevron_avoids()

    def test_control_inside_an_aria_hidden_wrapper_still_counts(self):
        self.browser.execute_script(self.PAGE, True, False,
            f'<div aria-hidden="true" style="position:absolute;z-index:40;{self.EXTRA_LEFT};top:calc(100vh - 50px);'
            'width:120px"><span><button class="sh-block" style="width:120px;height:40px">Go</button></span></div>')
        self.assert_page_chevron_avoids()

    # Icon-only controls have no text to find, but a control is never art.
    ICON = '<path d="M2 2h20v20H2z" fill="#fff"/>'

    def test_fixed_icon_only_summary_still_counts(self):
        self.browser.execute_script(self.PAGE, True, False,
            f'<details style="position:fixed;z-index:40;{self.EXTRA_LEFT};bottom:10px;width:120px;margin:0">'
            '<summary class="sh-block" style="display:block;height:40px">'
            f'<svg width="24" height="24" viewBox="0 0 24 24">{self.ICON}</svg></summary>'
            '<p>Details</p></details>')
        self.assert_page_chevron_avoids(show=False)

    def test_fixed_svg_button_still_counts(self):
        self.browser.execute_script(self.PAGE, True, False,
            '<svg class="sh-block" role="button" tabindex="0" aria-label="Close" viewBox="0 0 24 24"'
            f' style="position:fixed;z-index:40;{self.EXTRA_LEFT};bottom:10px;width:120px;height:40px">'
            f'{self.ICON}</svg>')
        self.assert_page_chevron_avoids(show=False)

    # #105 (reviewer): a fixed control is painted outside a plain
    # overflow:hidden wrapper (only a transformed one holds it), so it counts.
    # Put where the chevron goes in either gutter, so the check doesn't
    # depend on the side.
    def test_fixed_control_in_a_clipping_wrapper_still_counts(self):
        b = self.browser
        btn = ('<button class="sh-block" style="position:fixed;z-index:40;left:{};bottom:10px;width:120px;'
               'height:44px">{}</button>')
        b.execute_script(self.PAGE, True, False,
            '<div style="overflow:hidden;width:10px;height:10px">'
            + btn.format("calc(50% - 420px)", "Left") + btn.format("calc(50% + 290px)", "Right") + '</div>')
        self.assertEqual(b.execute_script(
            "return document.elementFromPoint(innerWidth / 2 + 350, innerHeight - 30).textContent"), "Right",
            "the button is painted outside its wrapper")
        self.assert_page_chevron_avoids(show=False)

    def test_a_query_container_wrapper_does_not_hold_a_fixed_control(self):
        # container-type is not a containing block for fixed boxes (unlike
        # transform, filter, contain: paint...): the button still escapes the
        # clipping wrapper and is painted, so it counts (#105 review).
        b = self.browser
        for kind in ("inline-size", "size"):
            with self.subTest(container_type=kind):
                b.get(f"{self.live_server_url}/accounts/login/")
                wait_for_paint(b)
                btn = ('<button class="sh-block" style="position:fixed;z-index:40;left:{};bottom:10px;'
                       'width:120px;height:44px">{}</button>')
                b.execute_script(self.PAGE, True, False,
                    f'<div style="overflow:hidden;width:10px;height:10px;container-type:{kind}">'
                    + btn.format("calc(50% - 420px)", "Left") + btn.format("calc(50% + 290px)", "Right") + '</div>')
                self.assertEqual(b.execute_script(
                    "return document.elementFromPoint(innerWidth / 2 + 350, innerHeight - 30).textContent"), "Right",
                    "the button is painted outside its wrapper")
                self.assert_page_chevron_avoids(show=False)

    def test_a_transformed_wrapper_does_clip_a_fixed_control(self):
        # The same wrapper with a transform holds the fixed button (it is
        # clipped away, not painted), so the chevron keeps its gutter.
        b = self.browser
        b.execute_script(self.PAGE, True, False,
            '<div style="overflow:hidden;width:10px;height:10px;transform:translateZ(0)">'
            '<button class="sh-gone" style="position:fixed;left:calc(50% + 290px);bottom:10px;width:120px;'
            'height:44px">Hidden</button></div>')
        hint = self.assert_page_chevron_avoids()
        self.assertTrue(hint["gutter"], hint)

    def test_control_inside_an_aria_hidden_wrapper_counts_in_an_inner_scroller(self):
        # As the fade test below, but the strip along the bottom holds a button:
        # the full-width fade would cover it, so the chevron goes beside it.
        b = self.browser
        b.execute_script(
            "const box = document.createElement('div'); box.id = 'sh-box'; box.dataset.testCover = '';"
            "box.style.cssText = 'position:fixed;z-index:50;left:100px;top:100px;width:600px;height:300px;"
            "overflow-y:auto;background:#123';"
            "box.innerHTML = '<p class=\"sh-row\" style=\"margin:0;line-height:40px;color:#fff\">Line 0</p>'"
            " + '<div style=\"height:1200px\"></div>'"
            " + '<div aria-hidden=\"true\" style=\"position:sticky;bottom:0;height:60px\"><span>'"
            " + '<button class=\"sh-row\" style=\"margin:10px 0 0 40px;width:120px;height:40px\">Go</button>'"
            " + '</span></div>';"
            "document.body.appendChild(box); window.hubScrollHint.refresh();")
        WebDriverWait(b, 5).until(lambda d: self.hint_on() is True)
        self.assertTrue(self.hint_box()[3], self.hint_box())
        self.assertEqual(b.execute_script(self.PAINTED_OVER), [])

    def test_decorative_element_does_not_suppress_the_fade(self):
        # One full-width row at the top (no gutter) and art stuck along the
        # bottom of the scroller: the band holds only art, so the full-width
        # fade shows. The same art without aria-hidden counts as content (an
        # image) and takes the band.
        b = self.browser
        b.execute_script(
            "const box = document.createElement('div'); box.id = 'sh-box'; box.dataset.testCover = '';"
            "box.style.cssText = 'position:fixed;z-index:50;left:100px;top:100px;width:600px;height:300px;"
            "overflow-y:auto;background:#123';"
            "box.innerHTML = '<button class=\"sh-row\" style=\"display:block;width:100%;height:40px\">Row 0</button>'"
            " + '<div style=\"height:1200px\"></div>'"
            " + '<svg id=\"sh-art\" aria-hidden=\"true\" viewBox=\"0 0 600 60\" preserveAspectRatio=\"none\"'"
            " + ' style=\"position:sticky;bottom:0;display:block;width:100%;height:60px\">'"
            " + '<path d=\"M0 60 L300 0 L600 60 Z\" fill=\"#456\"/></svg>';"
            "document.body.appendChild(box); window.hubScrollHint.refresh();")
        WebDriverWait(b, 5).until(lambda d: self.hint_on() is True)
        self.assertEqual(self.hint_box()[1:], [600, 80, False])
        b.execute_script("document.getElementById('sh-art').removeAttribute('aria-hidden')")
        WebDriverWait(b, 5).until(lambda d: self.hint_on() is False)

    # #105 (reviewer): a media player is a control, in a table or not. Rows
    # down the left, a player beside each: the chevron goes right of the players.
    def assert_players_count(self, player):
        b = self.browser
        b.execute_script(
            "const box = document.createElement('div'); box.id = 'sh-box'; box.dataset.testCover = '';"
            "box.style.cssText = 'position:fixed;z-index:50;left:100px;top:100px;width:600px;height:300px;"
            "overflow-y:auto;background:#123';"
            "box.innerHTML = Array.from({length: 10}, (_, i) => '<button class=\"sh-row\" style=\"display:block;"
            "margin:0 0 12px;width:300px;height:40px\">Row ' + i + '</button>' + arguments[0]).join('');"
            "document.body.appendChild(box); window.hubScrollHint.refresh();", player)
        WebDriverWait(b, 5).until(lambda d: self.hint_on() is True)
        self.assertGreaterEqual(self.hint_box()[0], 100 + 510, self.hint_box())
        self.assertGreater(self.assert_never_paints_over(700), 20, "the chevron stays up beside the players")

    def test_an_audio_player_outside_a_table_counts(self):
        self.assert_players_count('<audio controls class="sh-row" aria-label="Clip" style="display:block;'
                                  'margin:0 0 12px 310px;width:200px;height:40px"></audio>')

    def test_a_video_player_outside_a_table_counts(self):
        self.assert_players_count('<video controls class="sh-row" aria-label="Clip" style="display:block;'
                                  'margin:0 0 12px 310px;width:200px;height:112px;background:#000"></video>')

    def test_the_hit_check_sees_through_a_faded_layer(self):
        # #105 review: a solid child of an opacity:.25 parent lets the button
        # under it show through, so hit-testing reports the button. Only a
        # fixture marked data-test-cover ends the search.
        found = self.browser.execute_script(HIT + """
        const at = (l) => `position:fixed;z-index:60;left:${l}px;top:200px;width:120px;height:44px`;
        document.body.insertAdjacentHTML('beforeend',
            `<button id="sh-faded" style="${at(20)}">Faded</button>`
            + `<div style="${at(10)};z-index:61;width:140px;height:64px;top:190px;opacity:.25">`
            + '<div style="width:100%;height:100%;background:#123"></div></div>'
            + `<button id="sh-covered" style="${at(180)}">Covered</button>`
            + `<div data-test-cover style="${at(170)};z-index:61;width:140px;height:64px;top:190px;background:#123"></div>`);
        const probe = (l) => {
            const p = document.createElement('div');
            p.style.cssText = at(l) + ';z-index:62;width:64px;pointer-events:none';
            document.body.appendChild(p);
            return hitControls(p);
        };
        return [probe(30), probe(190)];
        """)
        self.assertIn("sh-faded", found[0])
        self.assertNotIn("sh-covered", found[1])

    # #105 (ux): a page laid out like the snow report: a centred column of
    # cards (max 1460 px, 40 px side padding) on a full-width background,
    # cards across the full column, tiles in them, a short footer line.
    SNOW = """
    const [pad, height, toolbar] = arguments;
    const card = (body, flex) => `<div class="sh-card" style="flex:${flex || 1};min-width:0;background:#1c2633;`
        + `border:1px solid #2c3a4a;border-radius:16px;padding:24px">${body}</div>`;
    const icon = '<svg width="40" height="40" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9" fill="#7bf"/></svg>';
    const tile = (t) => `<div class="sh-tile" style="flex:1;min-width:0;background:#2a3544;border-radius:12px;`
        + `padding:12px;text-align:center;line-height:24px">${t}</div>`;
    const line = (t) => `<p style="margin:0 0 8px;line-height:24px">${t}</p>`;
    const tiles = (ts) => `<div style="display:flex;gap:16px">${ts.map(tile).join('')}</div>`;
    const row = (inner) => `<div style="display:flex;gap:20px;margin-bottom:20px">${inner}</div>`;
    const day = (d) => `${d}<br>Dec 5<br>${icon}<br>Light snow<br>2° / -5°<br>-4° / -11° alpine<br>0 cm snow`;
    const hour = (h) => `${h}:00<br>${icon}<br>-3°<br>10 km/h`;
    const wrap = document.createElement('div');
    wrap.id = 'sh-page';
    wrap.dataset.testCover = '';
    wrap.style.cssText = `position:absolute;z-index:30;top:62px;left:0;right:0;padding:14px ${pad}px 40px;`
        + 'background:#0b1520;color:#e8eef5;font:16px/1.5 Arial, sans-serif';
    // The SDK runtime's in-flow top toolbar (navbar_extras), its switch
    // right-aligned 22 px from the edge, inside the right gutter.
    const switches = ['°C · m', '°F · ft'].map(t => `<a href="#" style="display:inline-block;padding:6px 13px;`
        + `border-radius:999px;background:#2a3544;color:#fff;text-decoration:none">${t}</a>`).join('');
    wrap.innerHTML = (toolbar ? `<div class="sh-toolbar" style="display:flex;justify-content:flex-end;`
            + `margin:-14px -${pad}px 14px;padding:6px 22px">${switches}</div>` : '')
        + '<div style="max-width:1460px;margin:0 auto">'
        + row(card(line('TODAY') + line('Cloudy with sunny breaks developing this afternoon.')
              + `<div style="height:${height}px"></div>` + line('2°C village high · -4°C alpine high'), 1.4)
              + card(line('RIGHT NOW ON THE MOUNTAIN') + `<div style="height:${height}px"></div>` + line('Valley · 1,255 m')))
        + row(card(line('SNOWFALL') + tiles(['0 cm<br>NEW SNOW', '0 cm<br>24 HR', '0 cm<br>48 HR', '41 cm<br>7 DAYS'])
              + line('Updated December 5th at 4:04pm'), 2)
              + card(line('SNOW BASE') + tiles(['55 cm<br>MID MOUNTAIN', '63 cm<br>ALPINE'])))
        + row(card(line('5-DAY FORECAST') + tiles(['Today', 'Sun', 'Mon', 'Tue', 'Wed'].map(day))))
        + row(card(line('HOURLY') + tiles(['9', '10', '11', '12', '13', '14', '15', '16'].map(hour))))
        + row(card(line('WIND') + '<div style="display:flex;justify-content:space-around">'
              + ['Top of the World', 'Sunburst Express, Tower 18', 'Morrisey Express, Tower 10']
                  .map(t => `<div>${line(t)}${line('18 km/h')}</div>`).join('') + '</div>'))
        + '<p style="text-align:center;color:#99a;margin:0;line-height:24px">'
        + 'Sun Peaks Resort conditions · forecast by Open-Meteo</p></div>';
    document.body.appendChild(wrap);
    window.hubScrollHint.refresh();
    """
    # The page's hint: where it is, the text it lies over, the cards and tiles
    # it meets, the cards' right edge, and the controls hit-testing finds under it.
    SNOW_HINT = HIT + """
    const hint = Array.from(document.querySelectorAll('body > .hub-scroll-hint')).find(h => h.classList.contains('on'));
    if (!hint) return {on: false};
    const h = hint.getBoundingClientRect(), page = document.getElementById('sh-page');
    const meet = (r) => r.width > 0 && r.left < h.right && h.left < r.right && r.top < h.bottom && h.top < r.bottom;
    const over = [], cards = [];
    const w = document.createTreeWalker(page, NodeFilter.SHOW_TEXT), range = document.createRange();
    for (let n = w.nextNode(); n; n = w.nextNode()) {
        if (!n.nodeValue.trim()) continue;
        range.selectNodeContents(n);
        for (const r of range.getClientRects()) if (meet(r)) over.push(n.nodeValue.trim());
    }
    let right = 0;
    page.querySelectorAll('.sh-card, .sh-tile').forEach(c => {
        const r = c.getBoundingClientRect();
        right = Math.max(right, r.right);
        if (meet(r)) cards.push(c.className + ' ' + [r.left, r.top, r.right, r.bottom].map(Math.round));
    });
    return {on: true, gutter: hint.classList.contains('gutter'), box: [h.left, h.top, h.width, h.height].map(Math.round),
            x: Math.round(h.left + h.width / 2), over: over, cards: cards, cardsRight: Math.round(right),
            hit: hitControls(hint)};
    """

    def snow(self, width, height, pad=40, card=200, script=None, toolbar=False):
        b = self.browser
        b.set_window_size(width, height)
        b.get(f"{self.live_server_url}/accounts/login/")
        wait_for_paint(b)
        b.execute_script(script or self.SNOW, pad, card, toolbar)
        self.frames(3)

    def snow_sweep(self, step=15):
        """The hint at every `step` px down the page, each checked: never over
        text, never over a control by hit-testing, and gone at the end."""
        b = self.browser
        # The end is read live: the layout can still settle after a resize.
        end = "const e = document.scrollingElement; return e.scrollHeight - e.clientHeight"
        self.assertGreater(b.execute_script(end), 100, "the page scrolls")
        out, y = [], 0
        while True:
            last = y >= b.execute_script(end)
            self.scroll_page(y)
            hint = b.execute_script(self.SNOW_HINT)
            if hint["on"]:
                self.assertEqual(hint["over"], [], (y, hint))
                self.assertEqual(hint["hit"], [], (y, hint))
            out.append((y, hint))
            if last:
                break
            y = min(y + step, b.execute_script(end))
        self.assertFalse(out[-1][1]["on"], ("gone at the end", out[-3:], b.execute_script(
            "const e = document.scrollingElement; return [e.scrollTop, e.scrollHeight, e.clientHeight, innerHeight]")))
        return out

    def test_gutter_chevron_stays_outside_every_card(self):
        # Cards nearly as wide as the window leave a 40 px gutter: the chevron
        # sits there, never across a card's edge or in its padding.
        for w, h in ((1280, 800), (1366, 768), (1440, 900)):
            with self.subTest(width=w):
                self.snow(w, h)
                gutters = [(y, hint) for y, hint in self.snow_sweep() if hint["on"] and hint["gutter"]]
                self.assertTrue(gutters, "a gutter chevron somewhere")
                for y, hint in gutters:
                    self.assertEqual(hint["cards"], [], (y, hint))

    def test_chevron_keeps_the_right_side_all_the_way_down(self):
        # Right of the cards at every width, at one x all the way down: not
        # the left gutter, and not beside the footer line.
        for w, h in ((1280, 800), (1440, 900), (1680, 1050), (1920, 1080)):
            with self.subTest(width=w):
                self.snow(w, h)
                xs = set()
                for y, hint in self.snow_sweep():
                    if hint["on"] and hint["gutter"]:
                        self.assertGreaterEqual(hint["box"][0], hint["cardsRight"], (y, hint))
                        xs.add(hint["x"])
                self.assertEqual(len(xs), 1, xs)

    def test_a_top_toolbar_does_not_push_the_chevron_left(self):
        # #105 (ux): a switch in the right strip at the top of the page never
        # scrolls into the chevron's band, so it doesn't decide the side: the
        # chevron stays right of the cards, at one x, at every width.
        for w, h in ((1280, 800), (1366, 768), (1440, 900), (1680, 1050), (1920, 1080)):
            with self.subTest(width=w):
                self.snow(w, h, toolbar=True)
                self.assertGreater(self.browser.execute_script(
                    "return document.querySelector('.sh-toolbar a:last-child').getBoundingClientRect().right"),
                    w - 40, "the switch reaches into the right gutter")
                xs = set()
                for y, hint in self.snow_sweep():
                    if hint["on"] and hint["gutter"]:
                        self.assertGreaterEqual(hint["box"][0], hint["cardsRight"], (y, hint))
                        self.assertEqual(hint["cards"], [], (y, hint))
                        xs.add(hint["x"])
                self.assertEqual(len(xs), 1, xs)

    # Rows down the middle, both gutters free, and a Save button stuck to the
    # bottom of the window in the right gutter until its section (the first
    # 1500 px) scrolls away.
    STICKY = """
    const wrap = document.createElement('div');
    wrap.id = 'sh-page';
    wrap.style.cssText = 'position:absolute;z-index:30;top:70px;left:calc(50% - 300px);width:600px';
    wrap.innerHTML = Array.from({length: 40}, (_, i) =>
        `<p class="sh-row" style="margin:0 0 20px;line-height:40px;background:#234;color:#fff">Line ${i}</p>`).join('');
    const sec = document.createElement('div');
    sec.style.cssText = 'position:absolute;z-index:31;top:70px;left:0;right:0;height:1500px;pointer-events:none';
    sec.innerHTML = '<div style="height:1400px"></div><div style="position:sticky;bottom:0;display:flex;'
        + 'justify-content:flex-end;padding:6px 10px"><button class="sh-block" style="pointer-events:auto;'
        + 'width:120px;height:44px">Save</button></div>';
    document.body.append(wrap, sec);
    window.hubScrollHint.refresh();
    """

    def test_scrolling_and_rescans_never_move_the_chevron_to_the_other_side(self):
        # #105 review: the side is picked once per page and width. The sticky
        # button takes the right gutter at the top, so the chevron starts on
        # the left; once the button has scrolled away, a rescan (or turning
        # the hint off and on) keeps it there.
        b = self.browser
        b.execute_script(self.STICKY)
        self.frames(3)
        WebDriverWait(b, 5).until(lambda d: self.page_hint()["on"], "chevron at the top")
        width = b.execute_script("return innerWidth")
        sides = []

        def side(where):
            hint = self.page_hint()
            self.assertEqual((hint["over"], hint["hit"]), ([], []), (where, hint))
            if hint["on"] and hint["gutter"]:
                sides.append((where, "left" if hint["box"][0] + hint["box"][2] / 2 < width / 2 else "right"))
            return hint

        top = side("top")
        self.assertTrue(top["gutter"], top)
        for y in (300, 700, 1000, 1200):
            self.scroll_page(y)
            b.execute_script("window.hubScrollHint.refresh()")
            self.frames(3)
            side(f"rescan at {y}")
        self.assertGreater(b.execute_script(
            "return document.querySelector('.sh-block').getBoundingClientRect().bottom"), 0)
        self.assertLess(b.execute_script(
            "return document.querySelector('.sh-block').getBoundingClientRect().bottom"),
            b.execute_script("return innerHeight") - 200, "the button has scrolled up out of the band")
        # #105 review: turning the hint off and on again (a rescan each way)
        # keeps the side; the latch outlives the hint element.
        b.execute_script("document.body.setAttribute('data-scroll-hint', 'off'); window.hubScrollHint.refresh()")
        self.frames(3)
        self.assertEqual(b.execute_script("return document.querySelectorAll('.hub-scroll-hint').length"), 0)
        b.execute_script("document.body.removeAttribute('data-scroll-hint'); window.hubScrollHint.refresh()")
        self.frames(3)
        again = side("off and on again at 1200")
        self.assertTrue(again["on"] and again["gutter"], again)
        self.scroll_page(0)
        b.execute_script("window.hubScrollHint.refresh()")
        self.frames(3)
        side("back at the top")
        self.assertGreaterEqual(len(sides), 3, sides)
        self.assertEqual(len({s for _, s in sides}), 1, sides)

    def test_first_screen_gets_a_hint_when_cards_nearly_fill_the_width(self):
        # Content below the fold and tiles cut off by the bottom edge: no room
        # for a fade, but the 40 px gutter outside the cards takes the chevron.
        for w, h in ((1366, 768), (1440, 900)):
            with self.subTest(width=w):
                self.snow(w, h)
                b = self.browser
                WebDriverWait(b, 5).until(lambda d: d.execute_script(self.SNOW_HINT)["on"], "a hint at the top")
                hint = b.execute_script(self.SNOW_HINT)
                self.assertTrue(hint["gutter"], hint)
                self.assertEqual((hint["over"], hint["cards"], hint["hit"]), ([], [], []), hint)

    # A card across the whole width but 12 px either side (no gutter), ending
    # with a line just above the bottom of the window, more below.
    NO_GUTTER = """
    const [pad] = arguments;
    const wrap = document.createElement('div');
    wrap.id = 'sh-page';
    wrap.dataset.testCover = '';
    wrap.style.cssText = `position:absolute;z-index:30;top:70px;left:0;right:0;padding:0 ${pad}px 40px;`
        + 'background:#0b1520;color:#e8eef5;font:16px/1.5 Arial, sans-serif';
    const card = 'background:#1c2633;border:1px solid #2c3a4a;border-radius:16px';
    wrap.innerHTML = `<div class="sh-card" style="position:relative;height:calc(100vh - 130px);${card}">`
        + '<p style="position:absolute;left:24px;bottom:0;margin:0;line-height:24px">Updated 4:04pm</p></div>'
        + `<div style="height:240px"></div><div class="sh-card" style="height:600px;${card}"></div>`;
    document.body.appendChild(wrap);
    window.hubScrollHint.refresh();
    """

    def test_no_gutter_falls_back_to_the_fade(self):
        # Not a gap beside the line inside the card: the fade under the line.
        b = self.browser
        self.snow(1366, 768, pad=12, script=self.NO_GUTTER)
        WebDriverWait(b, 5).until(lambda d: d.execute_script(self.SNOW_HINT)["on"], "the fade")
        hint = b.execute_script(self.SNOW_HINT)
        self.assertFalse(hint["gutter"], hint)
        self.assertLessEqual(hint["box"][3], 60, hint)
        self.assertEqual((hint["over"], hint["hit"]), ([], []), hint)
        self.snow_sweep()
