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

    # #484: a row or control wholly on screen never sits under the fade.
    ROWS = """
    const box = document.createElement('div');
    box.id = 'sh-box';
    box.style.cssText = 'position:fixed;left:100px;top:100px;width:600px;height:300px;overflow-y:auto;background:#123';
    let html = '';
    for (let i = 0; i < 12; i++) html += '<button class="sh-row" style="display:block;margin:0 0 30px;height:40px;width:' + arguments[0] + '">Row ' + i + '</button>';
    box.innerHTML = html;
    document.body.appendChild(box);
    window.hubScrollHint.refresh();
    """
    OVERLAP = """
    const h = document.getElementById('sh-box').parentNode.querySelector(':scope > .hub-scroll-hint').getBoundingClientRect();
    const box = document.getElementById('sh-box').getBoundingClientRect();
    return [...document.querySelectorAll('.sh-row')].filter(b => {
        const r = b.getBoundingClientRect();
        const whole = r.top >= box.top && r.bottom <= box.bottom;
        return whole && r.left < h.right && h.left < r.right && r.top < h.bottom && h.top < r.bottom;
    }).map(b => b.textContent);
    """

    def hint_box(self):
        return self.browser.execute_script(
            "const h = document.getElementById('sh-box').parentNode.querySelector(':scope > .hub-scroll-hint');"
            "const r = h.getBoundingClientRect(); return [Math.round(r.left), Math.round(r.width), Math.round(r.height),"
            " h.classList.contains('gutter')]")

    def test_chevron_moves_beside_rows_it_would_cover(self):
        # Rows down the left half; the right half is empty: a bare chevron there.
        b = self.browser
        b.execute_script(self.ROWS, "300px")
        WebDriverWait(b, 5).until(lambda d: self.hint_on() is True)
        self.assertEqual(b.execute_script(self.OVERLAP), [])
        left, width, height, gutter = self.hint_box()
        self.assertTrue(gutter)
        self.assertGreaterEqual(left, 100 + 300)
        self.assert_never_covers()

    def assert_never_covers(self):
        b = self.browser
        for top in range(0, 600, 10):
            b.execute_script("document.getElementById('sh-box').scrollTop = arguments[0]", top)
            b.execute_async_script("const done = arguments[arguments.length - 1];"
                                   "requestAnimationFrame(() => requestAnimationFrame(() => done()))")
            if self.hint_on():
                self.assertEqual(b.execute_script(self.OVERLAP), [], f"scrolled to {top}")

    def test_chevron_shrinks_under_full_width_rows(self):
        # Rows 0-40, 70-110, ... 210-250 whole; the fade fits in the 50 px under the last.
        b = self.browser
        b.execute_script(self.ROWS, "100%")
        WebDriverWait(b, 5).until(lambda d: self.hint_on() is True)
        self.assertEqual(b.execute_script(self.OVERLAP), [])
        left, width, height, gutter = self.hint_box()
        self.assertFalse(gutter)
        self.assertEqual((width, height), (600, 50))
        # A whole row reaches the bottom: no room, no chevron (the cut-off row below says "more").
        b.execute_script("document.getElementById('sh-box').scrollTop = 50")
        WebDriverWait(b, 5).until(lambda d: self.hint_on() is False)
        self.assert_never_covers()

