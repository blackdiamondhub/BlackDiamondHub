"""The Talks to card and the Apps-list marker in a browser (UX spec section 5).

A width sweep with real-length data (a 63-character label, 40 names under one
domain) checks that nothing leaves the card, that every button and chip is a
48 px touch target and that short words stay on one line. Each state the spec
lists is drawn at 1920x1080, 1440x900 and 390x844.

Set BDH_SHOTS to a directory to save the screenshots (for review).
"""
import base64
import os
import time
from datetime import timedelta

from django.test import override_settings, tag
from django.urls import reverse
from django.utils import timezone
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from broker.tests.test_supervisor import SUPERVISOR
from egress import baseline, notices
from egress.models import EgressState, GatewayReport
from tests.selenium_helpers import SeleniumTestCase, login_via_browser

from .test_pages import CardMixin

WIDTHS = (390, 601, 760, 761, 1024, 1100, 1101, 1280, 1440, 1680, 1920)
SHOT_SIZES = ((1920, 1080), (1440, 900), (390, 844))
TOUCH_PX = 48
LABEL = "northwest-regional-weather-observations-and-forecast-data-feeds"  # 63 characters
assert len(LABEL) == 63

# Everything inside the card that sticks out past its right edge, and every
# touch target smaller than 48 px.
CHECK = """
const card = document.querySelector(arguments[0]);
if (!card) return null;
const cr = card.getBoundingClientRect(), out = [], small = [], wrapped = [];
card.querySelectorAll('*').forEach(e => {
  const r = e.getBoundingClientRect(), cs = getComputedStyle(e);
  if (r.width === 0 || cs.display === 'none' || cs.visibility === 'hidden') return;
  if (r.right > cr.right + 0.5 || r.left < cr.left - 0.5)
    out.push(e.tagName + '.' + e.className + ' ' + Math.round(r.left) + '-' + Math.round(r.right));
});
card.querySelectorAll(arguments[1]).forEach(e => {
  const r = e.getBoundingClientRect(), cs = getComputedStyle(e);
  if (r.width === 0 || cs.display === 'none' || cs.visibility === 'hidden') return;
  if (Math.min(r.width, r.height) < 48)
    small.push(e.textContent.trim() + ' ' + Math.round(r.width) + 'x' + Math.round(r.height));
});
card.querySelectorAll(arguments[2]).forEach(e => {
  // The text's own line boxes (an icon beside it sits on its own baseline).
  const walker = document.createTreeWalker(e, NodeFilter.SHOW_TEXT), tops = [];
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    if (!n.textContent.trim()) continue;
    const range = document.createRange(); range.selectNodeContents(n);
    Array.from(range.getClientRects()).filter(x => x.width > 0).forEach(x => tops.push(x.top));
  }
  const em = parseFloat(getComputedStyle(e).fontSize);
  if (tops.length && Math.max(...tops) - Math.min(...tops) > em * 0.6) wrapped.push(e.textContent.trim());
});
// Text squeezed into a narrow column (a long name must get the row's width).
const squeezed = [];
card.querySelectorAll('.tt-row .l1, .tt-row .tt-line').forEach(e => {
  const r = e.getBoundingClientRect(), row = e.closest('.tt-row'), rs = getComputedStyle(row);
  const inner = row.clientWidth - parseFloat(rs.paddingLeft) - parseFloat(rs.paddingRight);
  const button = row.querySelector('.tt-act');
  // Above 760 px the row is two columns (16 px apart); the second holds the button, if any.
  const room = inner - (innerWidth > 760 ? (button ? button.offsetWidth : 0) + 16 : 0);
  if (r.width > 0 && r.width < room - 2)
    squeezed.push(e.textContent.trim().slice(0, 30) + ' ' + Math.round(r.width) + '/' + Math.round(room));
});
return {out, small, wrapped, squeezed, vw: innerWidth, page: document.documentElement.scrollWidth,
        card: [Math.round(cr.left), Math.round(cr.right)]};
"""
TARGETS = "button, a.hst-btn, summary, .ap-tabs a"
SHORT = ".tt-facts span, .tt-fine, .tt-fresh, .ap-tabs a, .tt-badge, .tt-dc .n, .tt-more"


@tag("selenium")
@override_settings(**SUPERVISOR)
class TalksToBrowserCase(CardMixin, SeleniumTestCase):
    def setUp(self):
        super().setUp()
        # The shots use Mercer Island's zone (UX: times and the footer in the hub's zone).
        from unittest.mock import patch
        from zoneinfo import ZoneInfo

        p = patch("hub.quiet_hours.site_tz", return_value=ZoneInfo("America/Los_Angeles"))
        p.start()
        self.addCleanup(p.stop)
        login_via_browser(self.browser, self.live_server_url, "stefan", "pw")
        self.addCleanup(self.browser.execute_cdp_cmd, "Emulation.clearDeviceMetricsOverride", {})

    def resize(self, size):
        self.browser.set_window_size(*size)
        self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
            "width": size[0], "height": size[1], "deviceScaleFactor": 1, "mobile": size[0] < 600})

    def open(self, size, name="hub_settings_app_manage", args=("hello",), query="?show=talks-to", wait="#talks-to"):
        self.resize(size)
        self.browser.get(self.live_server_url + reverse(name, args=args) + query)
        WebDriverWait(self.browser, 15).until(EC.visibility_of_element_located((By.CSS_SELECTOR, wait)))

    def shot(self, name, size, at=None, card=False):
        folder = os.environ.get("BDH_SHOTS")
        if not folder:
            return
        os.makedirs(folder, exist_ok=True)
        if at:
            self.browser.execute_script("document.querySelector(arguments[0]).scrollIntoView({block: 'center'})", at)
        self.browser.save_screenshot(os.path.join(folder, f"{name}-{size[0]}x{size[1]}.png"))
        if card:  # the whole card, however tall: a viewport taller than the card, then back
            tall = self.browser.execute_script("return document.querySelector('#talks-to').offsetHeight")
            self.resize((size[0], size[1] + tall))
            box = self.browser.execute_script(
                "const c = document.querySelector('#talks-to'); c.scrollIntoView({block: 'start'});"
                "const r = c.getBoundingClientRect();"
                "return {x: r.left + scrollX, y: r.top + scrollY, width: r.width, height: r.height, scale: 1};")
            png = self.browser.execute_cdp_cmd("Page.captureScreenshot", {"format": "png", "clip": box})["data"]
            self.resize(size)
            with open(os.path.join(folder, f"{name}-card-{size[0]}x{size[1]}.png"), "wb") as f:
                f.write(base64.b64decode(png))

    def click(self, selector):
        element = self.browser.find_element(By.CSS_SELECTOR, selector)
        self.browser.execute_script("arguments[0].scrollIntoView({block: 'center'})", element)
        element.click()

    def check(self, selector="#talks-to", targets=TARGETS, short=SHORT):
        got = self.browser.execute_script(CHECK, selector, targets, short)
        self.assertIsNotNone(got, selector)
        self.assertEqual(got["out"], [], f"inside the card at {got['vw']} px")
        self.assertEqual(got["small"], [], f"touch targets at {got['vw']} px")
        self.assertEqual(got["wrapped"], [], f"short words on one line at {got['vw']} px")
        self.assertEqual(got["squeezed"], [], f"long names get the row's width at {got['vw']} px")
        self.assertLessEqual(got["page"], got["vw"], "the page doesn't scroll sideways")
        return got

    def full(self, seeded=True):
        """New, Doesn't match, ordinary and long rows, 40 names, a refusal and a slowed-down count."""
        if seeded:
            baseline.apply({"hello": frozenset({"openweathermap.org", "example.org", "bigcdn.net",
                                                f"{LABEL}.com"})})
        self.report(
            {"host": "tracker.example.net", "sni": "tracker.example.net", "conns": 4, "down": 9_100},
            {"host": "cdn.example.org", "sni": "other.example.com", "mismatch": True},
            {"host": "api.openweathermap.org", "sni": "api.openweathermap.org", "conns": 1440, "down": 4_200_000},
            {"host": "tile.openweathermap.org", "sni": "tile.openweathermap.org", "down": 48_000},
            {"host": f"images.{LABEL}.com", "sni": f"images.{LABEL}.com", "down": 2_100},
            {"host": f"api.{LABEL}.com", "sni": f"api.{LABEL}.com"},
            *({"host": f"edge-{i:02d}.static-assets.bigcdn.net", "sni": f"edge-{i:02d}.static-assets.bigcdn.net"}
              for i in range(40)),
            {"host": "203.0.113.9", "sni": ""},
            {"host": "x.example.io", "sni": "", "outcome": "private_addr", "addrs": [], "up": 0, "down": 0},
            {"host": f"{LABEL}.example.io", "sni": "", "outcome": "unresolved", "addrs": [], "up": 0, "down": 0},
            {"kind": "proxy", "host": "(other)", "sni": "(other)", "port": 0, "outcome": "throttled", "addrs": [],
             "up": 0, "down": 0, "conns": 12},
        )


class TalksToBrowserTests(TalksToBrowserCase):
    def test_width_sweep(self):
        self.full()
        for width in WIDTHS:
            with self.subTest(width=width):
                self.open((width, 900))
                self.click(".tt-more")
                # The flagged local name opens Didn't connect on load.
                self.assertIsNotNone(self.browser.find_element(By.CSS_SELECTOR, ".tt-didnt").get_attribute("open"))
                self.check()

    def test_apps_list_marker_and_note(self):
        self.full()
        notices.dns_changed("leak")
        for width in WIDTHS:
            with self.subTest(width=width):
                self.open((width, 900), "hub_settings_apps", (), "", ".ap-check")
                self.check(".hst-card:has(.ap-check)", targets=".ap-item a.hst-btn", short=".ap-check")
                self.check("#ap-dns-note", targets="a", short="i")
        for size in SHOT_SIZES:
            self.open(size, "hub_settings_apps", (), "", ".ap-check")
            self.shot("apps-marker-dns", size, at=".ap-check")

    def test_rows_more_and_didnt_connect(self):
        self.full()
        for size in SHOT_SIZES:
            with self.subTest(size=size):
                self.open(size)
                self.shot("manage-rows", size, card=True)
                self.click(".tt-more")
                self.assertEqual(self.browser.find_element(By.CSS_SELECTOR, ".tt-more")
                                 .get_attribute("aria-expanded"), "true")
                # The rest of the names come before the button, and no
                # comma ever wraps onto a line of its own.
                lone = self.browser.execute_script(
                    "var r=document.querySelector('.tt-rest'),b=r.parentNode.querySelector('.tt-more');"
                    "var bad=[];document.querySelectorAll('#talks-to .tt-line').forEach(function(l){"
                    "l.childNodes.forEach(function(n){if(n.nodeType===3&&n.textContent.trim()===',')bad.push(l.textContent)})});"
                    "return [!!(r.compareDocumentPosition(b)&Node.DOCUMENT_POSITION_FOLLOWING), bad];")
                self.assertTrue(lone[0], "button should follow the expanded names")
                self.assertEqual(lone[1], [])
                more = self.browser.find_element(By.CSS_SELECTOR, ".tt-more")
                self.assertEqual(more.text, "Show fewer")
                self.assertEqual(more.get_attribute("aria-label"), "Show fewer names for bigcdn.net")
                self.shot("more-expanded", size, at=".tt-more")
                # Closing keeps the domain in view and puts the closed label back.
                self.browser.execute_script("window.scrollBy(0, 400)")
                self.click(".tt-more")
                self.assertEqual(more.text, "+ 37 more")
                self.assertEqual(more.get_attribute("aria-label"), "Show 37 more names for bigcdn.net")
                top = self.browser.execute_script(
                    "var r=document.querySelector('.tt-more').closest('.tt-row').getBoundingClientRect();"
                    "return [r.top, r.bottom, innerHeight];")
                self.assertGreaterEqual(top[0], 60, "the domain is under the navbar")
                self.assertLess(top[0], top[2], "the domain is off the bottom")
                self.shot("more-closed", size)
                self.click(".tt-more")
                time.sleep(0.3)
                self.shot("didnt-open", size, at=".tt-didnt")
                self.assertIn("was slowed down 12 times",
                              self.browser.find_element(By.CSS_SELECTOR, ".tt-foot").text)

    def test_looks_fine_and_undo(self):
        self.full()
        for size in SHOT_SIZES:
            with self.subTest(size=size):
                self.open(size)
                self.click(".tt-row .tt-fine")
                WebDriverWait(self.browser, 10).until(
                    EC.visibility_of_element_located((By.CSS_SELECTOR, "#tt-snack")))
                snack = self.browser.find_element(By.CSS_SELECTOR, "#tt-snack")
                self.assertIn("marked as fine.", snack.text)
                undo = self.browser.find_element(By.CSS_SELECTOR, "#tt-undo button")
                self.assertGreaterEqual(undo.size["height"], TOUCH_PX)
                self.assertGreaterEqual(undo.size["width"], TOUCH_PX)
                # The message keeps whole words on a line (it isn't squeezed).
                text = self.browser.find_element(By.CSS_SELECTOR, "#tt-snack-text")
                self.assertLessEqual(text.size["height"], 2 * 24,
                                     "snackbar message wraps word by word")
                self.shot("looks-fine-undo", size, at=".tt-row .tt-badge.ok")
                undo.click()
                WebDriverWait(self.browser, 10).until(
                    EC.invisibility_of_element_located((By.CSS_SELECTOR, "#tt-snack")))
                WebDriverWait(self.browser, 10).until(
                    lambda b: not [e for e in b.find_elements(By.CSS_SELECTOR, ".tt-badge.ok") if e.is_displayed()])

    def test_top_note_counts_down_and_back(self):
        self.full()
        for s in SHOT_SIZES[1:]:
            self.open(s, query="")
            self.shot("top-note", s, at="#tt-check")
        size = SHOT_SIZES[0]
        self.open(size, query="")
        self.shot("top-note", size, at="#tt-check")
        link = self.browser.find_element(By.CSS_SELECTOR, "#tt-check-link")
        self.assertEqual(link.text, "Check them \u203a")
        self.assertGreaterEqual(link.size["height"], TOUCH_PX)
        style = self.browser.execute_script(
            "var s=getComputedStyle(arguments[0]);return [s.textDecorationLine, s.color];", link)
        self.assertEqual(style[0], "none")
        fine = "#talks-to .tt-fine:not(.done)"

        def mark_one():
            before = len(self.browser.find_elements(By.CSS_SELECTOR, fine))
            self.click(fine)
            WebDriverWait(self.browser, 10).until(
                lambda b: len(b.find_elements(By.CSS_SELECTOR, fine)) == before - 1)
            WebDriverWait(self.browser, 10).until(
                EC.visibility_of_element_located((By.CSS_SELECTOR, "#tt-snack")))

        # Mark rows fine until one thing is left: the note counts down in place.
        while self.browser.find_element(By.CSS_SELECTOR, "#tt-check-link").text != "Check it \u203a":
            self.assertEqual(self.browser.find_element(By.CSS_SELECTOR, "#tt-check-link").text,
                             "Check them \u203a")
            mark_one()
        self.shot("top-note-one", size, at="#tt-check")
        mark_one()
        WebDriverWait(self.browser, 10).until(lambda b: not b.find_elements(By.CSS_SELECTOR, "#tt-check"))
        self.click("#tt-undo button")
        WebDriverWait(self.browser, 10).until(
            lambda b: b.find_elements(By.CSS_SELECTOR, "#tt-check-link")
            and b.find_element(By.CSS_SELECTOR, "#tt-check-link").text == "Check it \u203a")

    def test_range_chips_are_centred(self):
        self.full()
        for width in WIDTHS:
            with self.subTest(width=width):
                self.open((width, 900))
                gaps = self.browser.execute_script(
                    "var n=document.querySelector('#talks-to .ap-tabs'),r=n.getBoundingClientRect();"
                    "var c=[].map.call(n.querySelectorAll('a'),function(a){return a.getBoundingClientRect()});"
                    "var s=getComputedStyle(n);var l=r.left+parseFloat(s.paddingLeft),rt=r.right-parseFloat(s.paddingRight);"
                    "return [c[0].left-l, rt-c[c.length-1].right, c[1].left-c[0].right, c[2].left-c[1].right,"
                    " c[0].width, c[1].width, c[2].width];")
                self.assertAlmostEqual(gaps[0], gaps[1], delta=2, msg=f"centred in the band: {gaps}")
                self.assertAlmostEqual(gaps[2], gaps[3], delta=1, msg=f"even spacing: {gaps}")
                self.assertAlmostEqual(gaps[4], gaps[6], delta=1, msg=f"equal chips: {gaps}")
        for size in SHOT_SIZES:
            self.open(size)
            self.shot("range-chips", size, at="#talks-to .ap-tabs")

    def test_reports_switch(self):
        self.full()
        for size in SHOT_SIZES:
            with self.subTest(size=size):
                self.open(size, "hub_settings_apps", (), "", "#connection-reports")
                self.check("#connection-reports", targets="button:not([hidden]), .hst-tog", short="h3")
                self.shot("reports-switch-on", size, at="#connection-reports")
        self.open(SHOT_SIZES[0], "hub_settings_apps", (), "", "#connection-reports")
        self.click("#connection-reports .hst-tog")
        WebDriverWait(self.browser, 10).until(
            EC.visibility_of_element_located((By.CSS_SELECTOR, "#connection-reports .ap-reports-msg")))
        self.assertFalse(EgressState.get().reporting)
        self.assertFalse(self.browser.find_element(By.CSS_SELECTOR, "#ap-reports").is_selected())
        for size in SHOT_SIZES:
            self.open(size, "hub_settings_apps", (), "", "#connection-reports")
            self.shot("reports-switch-off", size, at="#connection-reports")

    def test_unavailable_state(self):
        from broker import supervisor

        from .base import gateway

        with gateway(error=supervisor.SupervisorUnavailable("asleep")):
            for size in SHOT_SIZES:
                with self.subTest(size=size):
                    self.open(size)
                    self.check()
                    self.assertIn("listed right now", self.browser.find_element(By.CSS_SELECTOR, "#talks-to").text)
                    self.shot("state-unavailable", size, at="#talks-to-h", card=True)

    def test_flagged_local_name(self):
        self.full()
        for size in SHOT_SIZES:
            with self.subTest(size=size):
                self.open(size)
                item = self.browser.find_element(By.CSS_SELECTOR, ".tt-dc.flag")
                self.assertIn("Pointed to your local network", item.text)
                self.assertTrue(self.browser.find_elements(By.CSS_SELECTOR, ".tt-didnt summary .flag-ic"))
                self.check()
                self.shot("flagged-didnt-connect", size, at=".tt-dc.flag")
        summary_flag = ".tt-didnt summary .tt-sum-flag"
        for size in ((1920, 1080), (900, 800), (390, 844)):
            with self.subTest(size=size):
                self.open(size)
                before = self.browser.find_element(By.CSS_SELECTOR, "#tt-check-link").text
                self.assertTrue(self.browser.find_element(By.CSS_SELECTOR, summary_flag).is_displayed())
                btn = self.browser.find_element(By.CSS_SELECTOR, ".tt-dc.flag .tt-fine").rect
                self.click(".tt-dc.flag .tt-fine")
                WebDriverWait(self.browser, 10).until(EC.visibility_of_element_located((By.CSS_SELECTOR, "#tt-snack")))
                self.assertIn("x.example.io marked as fine.",
                              self.browser.find_element(By.CSS_SELECTOR, "#tt-snack").text)
                # The same green "OK" pill the rows use, not a bare check: above 760 px in the
                # action column where the button was, at phone width inline with the reason.
                wide = size[0] > 760
                okpill = self.browser.find_element(By.CSS_SELECTOR, ".tt-dc.flag .tt-okpill")
                stamp = self.browser.find_element(By.CSS_SELECTOR, ".tt-dc.flag [data-tt-stamp]")
                self.assertEqual((okpill.is_displayed(), stamp.is_displayed()), (wide, not wide))
                self.assertEqual(stamp.get_attribute("class").split(), ["tt-badge", "tt-stamp", "ok"])
                shown = okpill if wide else stamp
                self.assertIn("ok", shown.get_attribute("class").split())
                self.assertEqual(shown.text.strip(), "OK")
                self.assertEqual(shown.get_attribute("aria-label"), "Marked fine")
                if wide:
                    centre = btn["x"] + btn["width"] / 2
                    r = okpill.rect
                    self.assertLess(abs(r["x"] + r["width"] / 2 - centre), btn["width"] / 2)  # the action column
                    self.assertEqual(self.browser.execute_script(
                        "return Array.from(document.querySelectorAll('.tt-dc.flag .why svg, .tt-dc.flag .why i'))"
                        ".filter(e => e.getBoundingClientRect().width > 0).length;"), 0)  # the reason: no icon
                    why = self.browser.find_element(By.CSS_SELECTOR, ".tt-dc.flag .why")
                    self.assertLessEqual(why.rect["height"], 30)  # one line
                # No flagged item is left, so the summary's warning goes in place (no reload).
                self.assertFalse(self.browser.find_element(By.CSS_SELECTOR, summary_flag).is_displayed())
                self.check()
                if size != (900, 800):
                    self.shot("flagged-looks-fine", size, at=".tt-dc.flag")
                self.click("#tt-undo button")
                WebDriverWait(self.browser, 10).until(
                    lambda b: not b.find_elements(By.CSS_SELECTOR, ".tt-dc.flag [data-tt-stamp].ok"))
                self.assertEqual(self.browser.find_element(By.CSS_SELECTOR, "#tt-check-link").text, before)
                # Negative control: Undo brings the warning back.
                self.assertTrue(self.browser.find_element(By.CSS_SELECTOR, summary_flag).is_displayed())

    def test_didnt_connect_columns_line_up(self):
        """Above 760 px flagged and plain items share one grid: each column starts at the same x
        whether or not the item has a button (UX spec 4.5)."""
        self.full()
        cols = """
        const items = Array.from(document.querySelectorAll('.tt-dc'));
        return items.map(i => ({flag: i.classList.contains('flag'), tracks: getComputedStyle(i).gridTemplateColumns,
            name: Math.round(i.querySelector('.tt-name').getBoundingClientRect().left),
            why: Math.round(i.querySelector('.why').getBoundingClientRect().left),
            n: Math.round(i.querySelector('.n').getBoundingClientRect().right)}));
        """
        for width in (800, 1024, 1440, 1920):
            with self.subTest(width=width):
                self.open((width, 900))
                got = self.browser.execute_script(cols)
                flagged = [g for g in got if g["flag"]]
                plain = [g for g in got if not g["flag"]]
                self.assertTrue(flagged and plain, got)
                for key in ("tracks", "name", "why", "n"):
                    self.assertEqual(len({g[key] for g in got}), 1, f"{key} at {width}: {got}")
                # The action column is there for everyone (plain items leave it empty); below 1024 px the facts stack.
                self.assertEqual(len(flagged[0]["tracks"].split()), 4 if width >= 1024 else 2, flagged[0]["tracks"])
                self.assertTrue(flagged[0]["tracks"].endswith("132px"), flagged[0]["tracks"])
                # Negative control: without the shared action column, the columns no longer line up.
                self.browser.execute_script("document.querySelector('.tt-dc-list').classList.remove('has-action');"
                                            "document.querySelectorAll('.tt-dc:not(.flag)').forEach("
                                            "e => e.style.setProperty('--dc-act', '0px'));"
                                            "document.querySelectorAll('.tt-dc.flag').forEach("
                                            "e => e.style.setProperty('--dc-act', '132px'));")
                moved = self.browser.execute_script(cols)
                self.assertGreater(len({g["tracks"] for g in moved}), 1, moved)
                if width >= 1024:
                    self.assertGreater(len({g["why"] for g in moved}), 1, moved)

    def test_card_top_spacing(self):
        """The first thing under the heading sits 12 px below it, as the chips do."""
        self.full()
        cases = [("range", "#talks-to .tt-top", None)]
        for name, first, step in cases:
            self.open(SHOT_SIZES[0])
            gap = self.browser.execute_script(
                "var h=document.querySelector('#talks-to-h'),t=document.querySelector(arguments[0]),"
                "n=t.querySelector('.ap-tabs');return [n.getBoundingClientRect().top-h.getBoundingClientRect().bottom,"
                "t.getBoundingClientRect().bottom-n.getBoundingClientRect().bottom];", first)
            self.assertAlmostEqual(gap[0], 12, delta=1, msg=f"{name}: {gap}")
            self.assertAlmostEqual(gap[1], 12, delta=1, msg=f"{name}: {gap}")
        EgressState.objects.filter(pk=1).update(reporting=False)
        self.open(SHOT_SIZES[0])
        gap = self.browser.execute_script(
            "var h=document.querySelector('#talks-to-h'),n=h.nextElementSibling;"
            "return n.getBoundingClientRect().top-h.getBoundingClientRect().bottom;")
        self.assertAlmostEqual(gap, 12, delta=1)

    def test_unsupported_state(self):
        from broker import supervisor

        from .base import gateway

        with gateway(error=supervisor.NotFound("no such endpoint", 404)):
            for size in SHOT_SIZES:
                with self.subTest(size=size):
                    self.open(size)
                    self.check()
                    text = self.browser.find_element(By.CSS_SELECTOR, "#talks-to").text
                    self.assertIn("Connections can't be listed on this hub yet.", text)
                    self.assertNotIn("Reload", text)
                    gap = self.browser.execute_script(
                        "var h=document.querySelector('#talks-to-h'),n=h.nextElementSibling;"
                        "return n.getBoundingClientRect().top-h.getBoundingClientRect().bottom;")
                    self.assertAlmostEqual(gap, 12, delta=1)
                    self.shot("state-unsupported", size, at="#talks-to-h", card=True)

    def test_states(self):
        cases = (
            ("empty", lambda: self.report()),
            ("no-baseline", lambda: self.full(seeded=False)),
            ("stale", lambda: GatewayReport.objects.update(received=timezone.now() - timedelta(minutes=40))),
            ("reports-off", lambda: EgressState.objects.filter(pk=1).update(reporting=False)),
        )
        for name, step in cases:
            step()
            for size in SHOT_SIZES:
                with self.subTest(state=name, size=size):
                    self.open(size)
                    self.check()
                    self.shot(f"state-{name}", size, at="#talks-to-h", card=True)


class NoneBrowserTests(TalksToBrowserCase):
    network = "none"

    def test_none_state(self):
        self.report({"host": "api.example.net", "sni": "", "outcome": "refused_none", "addrs": [], "up": 0,
                     "down": 0, "conns": 7})
        for size in SHOT_SIZES:
            with self.subTest(size=size):
                self.open(size)
                self.click(".tt-didnt summary")
                self.check()
                self.shot("state-none", size, at="#talks-to-h", card=True)


class LanBrowserTests(TalksToBrowserCase):
    network = "lan"

    def test_lan_state(self):
        for size in SHOT_SIZES:
            with self.subTest(size=size):
                self.open(size)
                self.check()
                self.assertIn("the hub can't list them", self.browser.find_element(By.CSS_SELECTOR, "#talks-to").text)
                self.shot("state-lan", size, at="#talks-to-h", card=True)
