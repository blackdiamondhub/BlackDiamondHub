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
TEMPLATE_TAG = re.compile(r"\{%.*?%\}|\{\{.*?\}\}|\{#.*?#\}", re.S)
# The scanner is bdh_sdk.lint's (bdh-sdk 0.65.0b2), copied until the hub's pinned
# bdh-sdk has it; WIDTH_CASES is the same list as bdh-sdk tests/test_lint.py.
MARKUP_COMMENT = re.compile(r"/\*.*?\*/|<!--.*?-->", re.S)
STYLE_BLOCK = re.compile(r"(<style\b[^>]*>)(.*?)</style>", re.S | re.I)
# A quoted CSS string: its contents are blanked before parsing, so a brace,
# comma, semicolon or space inside one never splits anything.
CSS_STRING = re.compile(r""""(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'""", re.S)
# A CSS comment is nothing at all (`.a/**/.b` is the one compound `.a.b`), so
# it's filled with NULs, which are dropped before a selector or property name
# is read; a markup comment becomes spaces. Either way offsets don't move.
GONE = "\0"
# The four pseudo-elements CSS 2 wrote with one colon.
LEGACY_PSEUDO = re.compile(r"(?<!:):(?:before|after|first-line|first-letter)(?![\w-])", re.I)
HTML_TAG = re.compile(r"""<[a-zA-Z](?:"[^"]*"|'[^']*'|[^'">])*>""")
HTML_ATTR = re.compile(r"""([^\s=/>"']+)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s"'>]+))?""")
CLASS_NAME = re.compile(r"\.(-?[_a-zA-Z][\w-]*)")
PSEUDO_NAME = re.compile(r":([-\w]+)$")
WIDTH_CLASSES = {"hst-main", "hst-wide"}
WIDTH_PROPERTIES = {"max-width", "max-inline-size"}
# Functional pseudo-classes that match the element itself when an argument
# does: `:is(.hst-main)` is the column, `:has(.hst-main)` and `:not(.hst-main)`
# are some other element.
SAME_ELEMENT = {"is", "where", "matches", "-webkit-any", "-moz-any"}


def _blank(pattern, text):
    return pattern.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), text)


def _hide_comments(text):
    return MARKUP_COMMENT.sub(
        lambda m: re.sub(r".", GONE, m.group(), flags=re.S) if m.group().startswith("/*")
        else re.sub(r"[^\n]", " ", m.group()), text)


def _blank_strings(css):
    """Strings keep their quotes and lose their contents (newlines kept)."""
    return CSS_STRING.sub(lambda m: m.group()[0] + re.sub(r"[^\n]", " ", m.group()[1:-1]) + m.group()[-1], css)


def _split_top(text, seps):
    """(offset, part) for each piece of ``text`` split at ``seps`` outside () and []."""
    depth, start = 0, 0
    for i, ch in enumerate(text):
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(depth - 1, 0)
        elif not depth and ch in seps:
            yield start, text[start:i]
            start = i + 1
    yield start, text[start:]


def _close(text, i):
    """Index of the bracket closing the one at ``i``."""
    depth = 0
    for j in range(i, len(text)):
        if text[j] in "([":
            depth += 1
        elif text[j] in ")]":
            depth -= 1
            if not depth:
                return j
    return len(text)


def _styles_column(selector):
    """True when ``selector`` styles the Settings column itself: its last
    compound names .hst-main or .hst-wide (directly or in :is()/:where()),
    not an element inside it, an ancestor (:has) or another element (:not)."""
    sel, depth, cut = selector.strip(), 0, 0
    for i, ch in enumerate(sel):
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(depth - 1, 0)
        elif not depth and (ch.isspace() or ch in ">+~"):
            cut = i + 1
    compound, own, args, i = sel[cut:], [], [], 0
    while i < len(compound):
        ch = compound[i]
        if ch in "([":
            j = _close(compound, i)
            if ch == "(":
                args.append(("".join(own), compound[i + 1:j]))
            i = j + 1
            continue
        own.append(ch)
        i += 1
    own = "".join(own)
    if "::" in own or LEGACY_PSEUDO.search(own):
        return False  # a pseudo-element, not the column
    if WIDTH_CLASSES.intersection(CLASS_NAME.findall(own)):
        return True
    for before, inner in args:
        name = PSEUDO_NAME.search(before)
        if name and name.group(1).lower() in SAME_ELEMENT and any(
                _styles_column(s) for _, s in _split_top(inner, ",")):
            return True
    return False


def _width_declarations(block):
    """Offsets in a declaration block of each max-width (custom properties such
    as --max-width aren't one)."""
    for start, decl in _split_top(block, ";"):
        name, colon, _ = decl.partition(":")
        if colon and name.replace(GONE, "").strip().lower() in WIDTH_PROPERTIES:
            yield start + len(name) - len(name.lstrip(" \t\r\n\f" + GONE))


def _resolve(prelude, parents):
    """The selectors a rule's prelude names. A nested rule is relative to its
    parent: `&` is the parent (as :is() would be), and with no `&` the rule is
    a descendant of it."""
    parts = [p.strip() for _, p in _split_top(prelude, ",")]
    if parents is None:
        return parts
    return [p.replace("&", f":is({parent})") if "&" in p else f"{parent} {p}" for p in parts for parent in parents]


def _declarations(css):
    """(selectors, offset, text) for each declaration in a style sheet, nested
    rules (CSS nesting, at-rules inside a rule) included. A rule's own
    declarations are the ones outside its nested blocks, before or after them.
    selectors is None outside any style rule."""
    stack, start = [None], 0
    for i, ch in enumerate(css):
        if ch == "{":
            prelude, parents = css[start:i].replace(GONE, "").strip(), stack[-1]
            stack.append(parents if prelude.startswith("@") else _resolve(prelude, parents))
            start = i + 1
        elif ch in ";}":
            if stack[-1] is not None:
                yield stack[-1], start, css[start:i]
            if ch == "}" and len(stack) > 1:
                stack.pop()
            start = i + 1


def css_width_overrides(css):
    """Offsets in a style sheet (comments hidden and template tags blanked) of
    each max-width that applies to the Settings column."""
    css = _blank_strings(css)
    for selectors, start, decl in _declarations(css):
        if any(_styles_column(s) for s in selectors):
            for at in _width_declarations(decl):
                yield start + at


def inline_width_overrides(html):
    """Offsets in markup (comments and template tags already blanked) of each
    tag whose class list has hst-main or hst-wide and whose style attribute
    sets a max-width."""
    for tag in HTML_TAG.finditer(html):
        attrs = {}
        for a in HTML_ATTR.finditer(tag.group(), re.match(r"<[a-zA-Z][\w-]*", tag.group()).end()):
            attrs.setdefault(a.group(1).lower(), (a.group(2) or "").strip("\"'"))
        if WIDTH_CLASSES.intersection(attrs.get("class", "").split()) and \
                any(True for _ in _width_declarations(_blank_strings(attrs.get("style", "")))):
            yield tag.start()


def _sources():
    for path in ROOT.rglob("*"):
        if path.suffix not in (".html", ".css") or SKIP_DIRS.intersection(path.relative_to(ROOT).parts):
            continue
        yield path


def scan(text, css=False):
    """Line numbers in one file's text that set the Settings column's width."""
    clean = _blank(TEMPLATE_TAG, _hide_comments(text))
    sheets = [(0, clean)] if css else [(m.start(2), m.group(2)) for m in STYLE_BLOCK.finditer(clean)]
    hits = {text.count("\n", 0, off + at) + 1 for off, sheet in sheets for at in css_width_overrides(sheet)}
    if not css:
        hits |= {text.count("\n", 0, at) + 1 for at in inline_width_overrides(clean)}
    return sorted(hits)


def width_overrides():
    """Every place outside the layout that sets max-width on the Settings column."""
    found = []
    for path in _sources():
        if path == LAYOUT:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        found += [f"{path.relative_to(ROOT)}:{n}" for n in scan(text, path.suffix == ".css")]
    return found


# A button label with a {{ value }} in it can be any length, so it carries
# .wrap (bdh-sdk#100), unless the value is one of these: a count or a version,
# short whatever the data.
SHORT_LABEL_VALUES = {"updates", "a.update", "app.update", "row.more", "talks.total"}
BUTTON = re.compile(r"""<(a|button)\b((?:"[^"]*"|'[^']*'|[^'">])*)>(.*?)</\1\s*>""", re.S | re.I)
CLASS_ATTR = re.compile(r"""\bclass\s*=\s*("[^"]*"|'[^']*'|[^\s"'>]+)""", re.I)


def labels_without_wrap(text):
    """Line numbers of .hst-btn elements whose label holds data and that aren't .wrap."""
    found = []
    for m in BUTTON.finditer(text):
        cls = CLASS_ATTR.search(m.group(2))
        classes = cls.group(1).strip("\"'").split() if cls else []
        if "hst-btn" not in classes or "wrap" in classes:
            continue
        label = re.sub(r"<[^>]*>", "", m.group(3))
        values = {v.split("|")[0].strip() for v in re.findall(r"\{\{(.*?)\}\}", label, re.S)}
        if values - SHORT_LABEL_VALUES:
            found.append(text.count("\n", 0, m.start()) + 1)
    return found


def data_labels_without_wrap():
    return [f"{path.relative_to(ROOT)}:{n}" for path in _sources() if path.suffix == ".html"
            for n in labels_without_wrap(path.read_text(encoding="utf-8", errors="replace"))]


WIDTH_CASES = [
    ("<style>.hst-main { max-width: 1200px }</style>", True),
    ("<style>main.hst-main{max-width:none}</style>", True),
    ("<style>.hst .hst-main,\n.other { max-width: 1560px; }</style>", True),
    ("<style>.hst-main.hst-wide { max-width: 100% }</style>", True),
    ("<style>@media (min-width: 761px) { .x { color: red } .hst-main { max-width: 1400px } }</style>", True),
    ('<style>.hst-main[data-x="a b"] { max-width: 1200px }</style>', True),
    ("<style>.hst-main[data-x='{a, b}'] { max-width: 1200px }</style>", True),
    ("<style>.x > :is(.y, .hst-main) { max-width: 1px }</style>", True),
    ("<style>:where(.hst-wide) { max-width: 1px }</style>", True),
    ("<style>.hst-main:not(.x) { max-width: 1px }</style>", True),
    ("<style>.hst-main { color: red; MAX-WIDTH : 1px !important }</style>", True),
    ("<style>.hst-main { max-inline-size: 1px }</style>", True),
    ('<main class="hst-main" style="max-width: 1400px">', True),
    ("<main style='color: red; max-width:1px' class='x hst-main'>", True),
    ("<main class=hst-main style=max-width:1px>", True),
    ('<main data-x="a > b" class="hst-main hst-wide" style="max-width:1px">', True),
    ("<style>.settings:has(.hst-main) { max-width: 1px }</style>", False),
    ("<style>.other:not(.hst-main) { max-width: 1px }</style>", False),
    ("<style>.hst-main .vd-tbl td { max-width: 280px }</style>", False),
    ("<style>.hst-main > p, .hst-wide .note { max-width: 900px }</style>", False),
    ("<style>.hst-main-x { max-width: 10px }</style>", False),
    ("<style>.hst-main { --max-width: 10px; min-width: 0 }</style>", False),
    ('<style>.hst-main { content: "max-width: 1px; x" }</style>', False),
    ("<style>.hst-main::before { max-width: 1px }</style>", False),
    ('<style>[data-x=".hst-main"] { max-width: 1px }</style>', False),
    ("<style>/* .hst-main { max-width: 1px } */</style>", False),
    ('<main class="hst-main" data-style="max-width:1px">', False),
    ('<div data-class="hst-main" style="max-width:1px">', False),
    ('<main class="hst-main" style="--max-width:1px">', False),
    ('<main class="hst-mainx" style="max-width:1px">', False),
    ('<main class="hst-main" title="style=max-width:1px">', False),
    # A comment is nothing: inside a selector it doesn't make a descendant.
    ("<style>.hst-main/* c */.page { max-width: 1200px; }</style>", True),
    ("<style>.hst-main/* a\nb */.page { max-width: 1px }</style>", True),
    ("<style>.hst-main { max-width/* x */: 1px }</style>", True),
    ("<style>.hst-main /* c */ .page { max-width: 1px }</style>", False),
    # CSS nesting: the parent's own declarations, before or after a nested
    # rule, and nested rules that resolve to the column through &.
    ("<style>.hst-main { max-width: 1200px; & > p { color: red; } }</style>", True),
    ("<style>.hst-main { & > p { color: red } max-width: 1px }</style>", True),
    ("<style>.hst-main { @media (min-width: 761px) { max-width: 1px } }</style>", True),
    ("<style>.page { & .hst-main { max-width: 1px } }</style>", True),
    ("<style>.hst-main { &.hst-wide { max-width: 1px } }</style>", True),
    ("<style>.a, .b { .hst-main { max-width: 1px } }</style>", True),
    ("<style>.hst-main { & > p { max-width: 900px } }</style>", False),
    ("<style>.hst-main { p { max-width: 900px } }</style>", False),
    ("<style>.hst-main { &::before { max-width: 1px } }</style>", False),
    # CSS 2's one-colon pseudo-elements are pseudo-elements; a pseudo-class
    # is still the column.
    ("<style>.hst-main:before { max-width: 1px }</style>", False),
    ("<style>.hst-main:AFTER { max-width: 1px }</style>", False),
    ("<style>.hst-main:first-line, .hst-main:first-letter { max-width: 1px }</style>", False),
    ("<style>.hst-main { &:before { max-width: 1px } }</style>", False),
    ("<style>.hst-main:hover { max-width: 1px }</style>", True),
    ("<style>.hst-main:first-child { max-width: 1px }</style>", True),
]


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
        # The Display page's old 1560 px override, and the layout's own two widths.
        self.assertEqual(scan("<style>\n    .hst-main { max-width: 1560px; }\n</style>"), [2])
        self.assertEqual(len(scan(LAYOUT.read_text(encoding="utf-8"))), 2)

    def test_selector_and_declaration_boundaries(self):
        for text, flagged in WIDTH_CASES:
            with self.subTest(text=text):
                self.assertEqual(bool(scan(text)), flagged)
                if text.startswith("<style>"):
                    self.assertEqual(bool(scan(text[len("<style>"):-len("</style>")], css=True)), flagged)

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

    def test_header_buttons_never_wrap_and_drop_below_on_a_phone(self):
        # bdh-sdk#100 UX review: "Download dataset" wrapped to two lines and
        # squeezed the paragraph to a sliver on a phone.
        css = LAYOUT.read_text(encoding="utf-8")
        self.assertRegex(css, r"\.hst-btn \{[^}]*white-space: nowrap")
        self.assertRegex(css, r"\.hst-head:has\(> div:first-child:not\(\.act\)\) \{ flex-wrap: wrap; \}")
        self.assertRegex(css, r"\.hst-head > div:first-child:not\(\.act\) \{ flex: 1 1 28rem; min-width: 0; \}")
        self.assertRegex(css, r"\.hst-head \.act \{[^}]*flex-wrap: wrap")

    def test_rows_wrap_rather_than_overflow_the_card(self):
        # bdh-sdk#100 review: .hst-card hides overflow, so a row of buttons wider
        # than the card was cut off on a phone with no sideways scroll to show it.
        css = LAYOUT.read_text(encoding="utf-8")
        self.assertRegex(css, r"\.hst-row \{[^}]*flex-wrap: wrap")
        self.assertRegex(css, r"\.hst-row \.ctl \{[^}]*flex-wrap: wrap[^}]*max-width: 100%")

    def test_a_label_built_from_data_wraps(self):
        # bdh-sdk#100 review: with every .hst-btn nowrap, "Connect <appliance
        # name> ›" ran 609 px wide in a 342 px column on a phone. A fixed label
        # stays on one line; one built from data carries .wrap.
        css = LAYOUT.read_text(encoding="utf-8")
        self.assertRegex(css, r"\.hst-btn \{[^}]*white-space: nowrap; max-width: 100%;")
        rule = re.search(r"\.hst-btn\.wrap \{([^}]*)\}", css)
        self.assertIsNotNone(rule)
        for decl in ("white-space: normal", "overflow-wrap: anywhere", "height: auto", "min-height: 48px"):
            self.assertIn(decl, rule.group(1))
        self.assertEqual(data_labels_without_wrap(), [])

    def test_the_label_scan_finds_a_data_label(self):
        self.assertEqual(labels_without_wrap('<a class="hst-btn ghost" href="x">Connect {{ appliance.name }} ›</a>'), [1])
        self.assertEqual(labels_without_wrap('<button\n class="x hst-btn">Connect to {{ name|default:"a" }}</button>'), [1])
        self.assertEqual(labels_without_wrap('<a class="hst-btn ghost wrap">Connect {{ appliance.name }}</a>'), [])
        self.assertEqual(labels_without_wrap('<a class="hst-btn">Update all ({{ updates }})</a>'), [])
        self.assertEqual(labels_without_wrap('<a class="hst-btn" title="{{ a.name }}">Open</a>'), [])
        self.assertEqual(labels_without_wrap('<a class="link">{{ a.name }}</a>'), [])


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

    def test_running_text_on_the_display_page_stays_at_900(self):
        # Every line of running text, wherever the page puts it (its own notes
        # and footers too, not just the heading): no line is longer than 900 px.
        lines = """
const out = [], range = document.createRange();
const w = document.createTreeWalker(document.querySelector('.hst-main'), NodeFilter.SHOW_TEXT);
for (let n = w.nextNode(); n; n = w.nextNode()) {
    const e = n.parentElement;
    if (n.nodeValue.trim().length < 20 || !e.checkVisibility() || e.closest('table, button, select, .hst-btn, dialog')) continue;
    range.selectNodeContents(n);
    const widest = Math.max(...Array.from(range.getClientRects(), r => r.width));
    if (widest > 900) out.push(`${e.className || e.tagName}: ${Math.round(widest)} "${n.nodeValue.trim().slice(0, 40)}"`);
}
return out;"""
        for width, height in ((1920, 1080), (2560, 1440)):
            with self.subTest(size=f"{width}x{height}"):
                got = self.measure("display_settings", width, height)
                self.assertGreater(got["width"], 1400)
                self.assertEqual(self.browser.execute_script(lines), [])
                self.assertEqual(self.browser.execute_script(
                    "return Array.from(document.querySelectorAll('.dsp-intro, .dsp-foot, .dsp-note, .dsp-shared, .dsp-for > p'),"
                    " e => e.classList.contains('hst-prose')).filter(x => !x).length"), 0, "notes use the shared prose cap")

    def test_header_actions_beside_the_title_or_below_it_on_a_phone(self):
        js = """const h = document.querySelector('.hst-head'), p = h.querySelector('p').getBoundingClientRect(),
                      a = h.querySelector('.act').getBoundingClientRect(), r = h.getBoundingClientRect();
                return {p: [p.width, p.bottom], act: [a.left, a.right, a.top], head: [r.left, r.right],
                        heights: Array.from(h.querySelectorAll('.act .hst-btn'), b => b.getBoundingClientRect().height)}"""
        self.measure("hub_settings_guests", 1920, 1080)
        wide = self.browser.execute_script(js)
        self.assertLess(wide["act"][2], wide["p"][1], "beside the title")
        self.assertLessEqual(abs(wide["act"][1] - wide["head"][1]), 1, "flush right")
        phone = self.measure("hub_settings_guests", 390, 844)
        got = self.browser.execute_script(js)
        self.assertGreaterEqual(got["p"][0], 300, "the paragraph keeps the row")
        self.assertGreaterEqual(got["act"][2], got["p"][1], "the actions drop below it")
        self.assertLessEqual(abs(got["act"][0] - got["head"][0]), 1, "left-aligned")
        self.assertTrue(got["heights"] and min(got["heights"]) >= 48, got["heights"])
        self.assertLessEqual(phone["scroll"], phone["inner"], "no sideways scroll")

    def test_no_card_cuts_anything_off(self):
        # .hst-card hides overflow, so a too-wide row is cut off with no sideways scroll.
        js = """const out = [];
                for (const c of document.querySelectorAll('.hst-card')) {
                    if (c.checkVisibility() && c.scrollWidth > c.clientWidth + 1)
                        out.push(`${(c.querySelector('h3') || c).textContent.trim().slice(0, 30)}: ${c.scrollWidth - c.clientWidth} px`);
                }
                return out;"""
        for name in ("hub_settings_guests", "hub_settings_location", "display_settings"):
            for width, height in ((390, 844), (761, 900), (1920, 1080)):
                with self.subTest(page=name, size=f"{width}x{height}"):
                    self.measure(name, width, height)
                    self.assertEqual(self.browser.execute_script(js), [])

    def test_phone_widths_match(self):
        for width, height in ((390, 844), (700, 1000)):
            with self.subTest(size=f"{width}x{height}"):
                form = self.measure("hub_settings_location", width, height)
                wide = self.measure("display_settings", width, height)
                self.assertEqual((wide["left"], wide["width"]), (form["left"], form["width"]))

# A label built from data inside its column (bdh-sdk#100 review): the button,
# and the text in it, sit within .hst-main; the button is at least 48 px tall.
DATA_LABEL = """
const b = document.querySelector('.ap-nc a.hst-btn'), col = document.querySelector('.hst-main').getBoundingClientRect();
const r = b.getBoundingClientRect(), range = document.createRange();
range.selectNodeContents(b);
const t = Array.from(range.getClientRects()).filter(x => x.width > 0);
return {btn: [r.left, r.right, r.height], text: [Math.min(...t.map(x => x.left)), Math.max(...t.map(x => x.right))],
        col: [col.left, col.right], lines: new Set(t.map(x => Math.round(x.top))).size, label: b.textContent.trim(),
        scroll: document.documentElement.scrollWidth, inner: innerWidth};
"""
LONG_NAMES = ("Rheem ProTerra hybrid heat pump water heater, upstairs plant rm.",
              "RheemProTerraHybridHeatPumpWaterHeaterUpstairsMechanicalRoomUnit")


@tag("selenium")
class DataLabelBrowserTest(SeleniumTestCase):
    databases = {"default", "history"}

    def setUp(self):
        super().setUp()
        from unittest import mock

        from appliances import bindings
        from appliances.models import Binding
        from appliances.tests.base import appliance, approved_mapping, connector_install, supervisor_runs_admitted
        from appliances.tests.test_views import KEY, REGISTRY
        from hub_settings import vault

        vault.set_provider(vault.StaticKeyProvider(("k1", KEY)))
        self.addCleanup(vault.set_provider, None)
        for target, value in (("bdh_sdk.ha.get_registry", REGISTRY),
                              ("hub_settings.ha.instances", [{"id": "ha", "name": "Home Assistant"}]),
                              ("hub_settings.ha.default_id", "ha"),
                              ("appliances.worker.nudge", None)):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        supervisor_runs_admitted(self)
        install = connector_install(app_id="label_gone")
        for n, name in enumerate(LONG_NAMES):
            approved_mapping(appliance(install, key=f"long-{n}", name=name))
        bindings.unbind_all(install, Binding.UNINSTALL)
        get_user_model().objects.create_user("testuser", password="testpassword", is_staff=True)
        login_via_browser(self.browser, self.live_server_url)

    def test_connect_with_a_long_appliance_name_stays_in_its_column(self):
        b = self.browser
        for n, name in enumerate(LONG_NAMES):
            self.assertEqual(len(name), 64)
            for width, height in ((390, 844), (1920, 1080)):
                with self.subTest(name=name, size=f"{width}x{height}"):
                    b.execute_cdp_cmd("Emulation.setDeviceMetricsOverride",
                                      {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": width <= 600})
                    self.addCleanup(b.execute_cdp_cmd, "Emulation.clearDeviceMetricsOverride", {})
                    b.get(self.live_server_url + reverse("appliances_mapping", args=[f"long-{n}"]))
                    wait_for_paint(b)
                    WebDriverWait(b, 10).until(lambda d: d.execute_script("return !!document.querySelector('.ap-nc a.hst-btn')"))
                    got = b.execute_script(DATA_LABEL)
                    self.assertIn(name, got["label"])
                    left, right = got["col"]
                    self.assertGreaterEqual(got["btn"][0], left - 1, got)
                    self.assertLessEqual(got["btn"][1], right + 1, got)
                    self.assertGreaterEqual(got["text"][0], got["btn"][0], got)
                    self.assertLessEqual(got["text"][1], got["btn"][1], got)
                    self.assertGreaterEqual(got["btn"][2], 48, got)
                    self.assertLessEqual(got["scroll"], got["inner"], "no sideways scroll")
                    if width == 390:
                        self.assertGreater(got["lines"], 1, "wraps on a phone")
