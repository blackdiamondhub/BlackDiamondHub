"""Settings pages have two widths (UI rule 45, bdh-sdk#100).

Forms stay at 900 px. A table-heavy page fills the ``hst_main_class`` block
with `` hst-wide`` and gets the shell's full width at 1920 (up to 1864 px),
left-aligned, with its heading paragraph and notes still at most 900 px. No
page sets its own ``max-width`` on ``.hst-main``. bdh-sdk's runtime copy of
the layout has the same rules, and ``python -m bdh_sdk.lint`` enforces them
for apps.
"""
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, tag
from django.urls import reverse
from selenium.webdriver.support.ui import WebDriverWait

from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint

ROOT = Path(settings.BASE_DIR)
LAYOUT = ROOT / "hub_settings" / "templates" / "hub_settings" / "_layout.html"
SKIP_DIRS = {".git", "node_modules", "staticfiles", "static_root", "venv", ".venv", "tests", "e2e", "vendor", "__pycache__"}
COMMENT = re.compile(r"/\*.*?\*/|<!--.*?-->|\{#.*?#\}|\{%.*?%\}|\{\{.*?\}\}", re.S)
RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")
INLINE_MAIN = re.compile(r"<[^>]*class=\"[^\"]*\bhst-main\b[^>]*style=\"[^\"]*max-width|"
                         r"<[^>]*style=\"[^\"]*max-width[^>]*class=\"[^\"]*\bhst-main\b", re.S)


def _sources():
    for path in ROOT.rglob("*"):
        if path.suffix not in (".html", ".css") or SKIP_DIRS.intersection(path.relative_to(ROOT).parts):
            continue
        yield path


def width_overrides():
    """Every place outside the layout that sets max-width on the Settings column."""
    found = []
    for path in _sources():
        if path == LAYOUT:
            continue
        text = COMMENT.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), path.read_text(encoding="utf-8", errors="replace"))
        for m in RULE.finditer(text):
            selectors, body = m.group(1), m.group(2)
            # The last compound of a selector is the element styled: `.hst-main p` is fine.
            if re.search(r"\bmax-width\s*:", body) and any(
                    re.search(r"\.hst-(main|wide)\b[^\s>+~]*$", s.strip()) for s in selectors.split(",")):
                found.append(f"{path.relative_to(ROOT)}:{text.count(chr(10), 0, m.start()) + 1}")
        for m in INLINE_MAIN.finditer(text):
            found.append(f"{path.relative_to(ROOT)}:{text.count(chr(10), 0, m.start()) + 1} (inline)")
    return found


class SettingsWidthSourceTest(SimpleTestCase):
    def test_layout_has_the_two_widths_and_the_hook(self):
        css = LAYOUT.read_text(encoding="utf-8")
        self.assertRegex(css, r"\.hst-main \{[^}]*max-width: 900px;")
        self.assertRegex(css, r"\.hst-main\.hst-wide \{ max-width: 1864px; \}")
        self.assertRegex(css, r"\.hst-wide \.hst-head p, \.hst-wide \.hst-note, \.hst-wide \.hst-prose \{ max-width: 900px; \}")
        self.assertIn('<main class="hst-main{% block hst_main_class %}{% endblock %}">', css)
        self.assertNotRegex(css, r"\.hst-main[^{]*\{[^}]*margin[^}]*auto", "left-aligned, never centred")

    def test_no_page_sets_its_own_width(self):
        self.assertEqual(width_overrides(), [])

    def test_the_scan_finds_an_override(self):
        # The scan above would find the Display page's old 1560 px override.
        old = "<style>\n    .hst-main { max-width: 1560px; }\n</style>"
        text = COMMENT.sub("", old)
        self.assertTrue(any(re.search(r"\.hst-(main|wide)\b[^\s>+~]*$", m.group(1).strip()) and "max-width" in m.group(2)
                            for m in RULE.finditer(text)))
        self.assertFalse(any(re.search(r"\.hst-(main|wide)\b[^\s>+~]*$", m.group(1).strip())
                             for m in RULE.finditer(".hst-main table { max-width: 100%; }")))
        self.assertTrue(INLINE_MAIN.search('<main class="hst-main" style="max-width:1200px">'))

    def test_disabled_button_is_not_just_faded(self):
        # bdh-sdk#95: 40 % opacity read as "loading", and over a dark card it
        # looked like a ghost button. A disabled button has no fill, grey text
        # and a grey outline.
        css = LAYOUT.read_text(encoding="utf-8")
        rule = re.search(r"\.hst-btn:disabled, \.hst-btn\[aria-disabled=\"true\"\] \{([^}]*)\}", css)
        self.assertIsNotNone(rule)
        self.assertNotIn("opacity", rule.group(1))
        for decl in ("background: transparent", "color: var(--dim)", "box-shadow: inset 0 0 0 1px var(--dim)"):
            self.assertIn(decl, rule.group(1))
        self.assertNotRegex(css, r"\.hst-btn[^{]*:disabled[^{]*\{[^}]*opacity")
        self.assertRegex(css, r"\.hst-btn\.ghost \{[^}]*color: var\(--fg\)")


class DisplayIsWideTest(TestCase):
    def test_display_settings_uses_the_wide_layout(self):
        staff = get_user_model().objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(staff)
        page = self.client.get(reverse("display_settings"))
        self.assertContains(page, '<main class="hst-main hst-wide">')
        self.client.force_login(staff)
        form = self.client.get(reverse("hub_settings_location"))
        self.assertContains(form, '<main class="hst-main">')


# Widths measured in the browser: the form page stays 900, the wide page fills
# the shell (everything right of the 290 px nav and its gap), and both start
# at the same left edge.
MEASURE = """
const m = document.querySelector('.hst-main'), r = m.getBoundingClientRect();
const shell = m.parentElement.getBoundingClientRect(), pad = parseFloat(getComputedStyle(m.parentElement).paddingRight);
const p = document.querySelector('.hst-head p');
return {left: r.left, width: r.width, shellRight: shell.right - pad, inner: innerWidth,
        scroll: document.documentElement.scrollWidth, para: p ? p.getBoundingClientRect().width : 0};
"""


@tag("selenium")
class SettingsWidthBrowserTest(SeleniumTestCase):
    def setUp(self):
        super().setUp()
        get_user_model().objects.create_user("testuser", password="testpassword", is_staff=True)
        login_via_browser(self.browser, self.live_server_url)

    def measure(self, name, width, height):
        b = self.browser
        b.execute_cdp_cmd("Emulation.setDeviceMetricsOverride",
                          {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": width <= 600})
        self.addCleanup(b.execute_cdp_cmd, "Emulation.clearDeviceMetricsOverride", {})
        b.get(self.live_server_url + reverse(name))
        wait_for_paint(b)
        WebDriverWait(b, 10).until(lambda d: d.execute_script("return !!document.querySelector('.hst-main')"))
        return b.execute_script(MEASURE)

    def test_form_page_stays_900_and_wide_page_fills_the_shell(self):
        form = self.measure("hub_settings_location", 1920, 1080)
        wide = self.measure("display_settings", 1920, 1080)
        self.assertEqual(form["width"], 900)
        self.assertEqual(wide["left"], form["left"], "same left edge")
        self.assertGreater(wide["width"], 1400)
        self.assertLessEqual(wide["width"], 1864)
        self.assertLessEqual(abs(wide["shellRight"] - (wide["left"] + wide["width"])), 1, "fills the shell")
        self.assertLessEqual(wide["para"], 900, "prose stays readable")
        self.assertLessEqual(wide["scroll"], wide["inner"], "no sideways scroll")

    def test_phone_widths_match(self):
        for width, height in ((390, 844), (700, 1000)):
            with self.subTest(size=f"{width}x{height}"):
                form = self.measure("hub_settings_location", width, height)
                wide = self.measure("display_settings", width, height)
                self.assertEqual((wide["left"], wide["width"]), (form["left"], form["width"]))
