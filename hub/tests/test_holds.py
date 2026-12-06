"""Hold buttons on hub pages: one component, the SDK's bdh/hold.js (#474).

The browser behaviour (slide-off and pointercancel cancel) is in
test_holds_ui.py; these checks need no browser.
"""
import re
import subprocess
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles import finders
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from .hold_pages import HOLD_PAGES

ROOT = Path(settings.BASE_DIR)
LAYOUT = ROOT / "hub_settings" / "templates" / "hub_settings" / "_layout.html"
SKIP_DIRS = {"tests", "vendor", "node_modules", "staticfiles", ".venv", "venv"}
# Words a hold must not show: the press is the instruction (ui-surfaces rule 11).
# Accessible names may say "Press and hold to ...", so aria-label values are skipped.
BANNED_TEXT = re.compile(r"\b(?:Hold to\b|Keep holding|Tap again to\b)", re.I)
# Gesture tips that teach the home screen's press-and-hold (not a hold-to-confirm), so they may
# say "keep holding". Exact strings, so a new instruction on a hold still fails.
ALLOWED_TEXT = ("Tip: keep holding a tile to start moving tiles.",)
# Comments describe the code, they aren't shown; blanked keeping line numbers.
COMMENTS = re.compile(r"/\*.*?\*/|<!--.*?-->|(?<![:'\"\\])//[^\n]*", re.S)
# Hand-rolled holds the shared one replaced.
BANNED_CODE = re.compile(r"\bap-hold\b|\bnv-hold\b|\bBDHHold\b|hub/hold\.js")
# Hold text styles: innermost "selector { body }" rules (so rules inside @media count too),
# ways of cutting text to one line, and the visually-hidden pattern that may use nowrap.
CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)
CSS_RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")
CUTS_TEXT = re.compile(r"text-overflow\s*:\s*ellipsis|white-space\s*:\s*(?:nowrap|pre)(?![-\w])|line-clamp", re.I)
SR_ONLY = re.compile(r"\bclip\s*:\s*rect\(|clip-path\s*:\s*inset\(\s*50%", re.I)
ARIA_LABEL = re.compile(r"""aria-label\s*=\s*("[^"]*"|'[^']*')|setAttribute\(\s*['"]aria-label['"]\s*,\s*("[^"]*"|'[^']*')""")


def ui_files():
    """Hub templates and scripts (tracked files when git is there), not tests or vendored code."""
    try:
        out = subprocess.run(["git", "ls-files", "*.html", "*.js"], cwd=ROOT, capture_output=True,
                             text=True, check=True).stdout.split()
        paths = [ROOT / p for p in out]
    except (OSError, subprocess.CalledProcessError):
        paths = [p for ext in ("*.html", "*.js") for p in ROOT.rglob(ext)]
    for path in paths:
        rel = path.relative_to(ROOT)
        if SKIP_DIRS & set(rel.parts[:-1]) or path.name.endswith(".min.js") or not path.is_file():
            continue
        yield rel.as_posix(), path.read_text(encoding="utf-8", errors="replace")


STYLE_BLOCK = re.compile(r"<style\b[^>]*>(.*?)</style>", re.S | re.I)


def hold_style_files():
    """Hub stylesheets and template <style> blocks (tracked files) that mention a hold."""
    try:
        out = subprocess.run(["git", "ls-files", "*.css", "*.html"], cwd=ROOT, capture_output=True,
                             text=True, check=True).stdout.split()
        paths = [ROOT / p for p in out]
    except (OSError, subprocess.CalledProcessError):
        paths = [p for ext in ("*.css", "*.html") for p in ROOT.rglob(ext)]
    for path in paths:
        rel = path.relative_to(ROOT)
        if SKIP_DIRS & set(rel.parts[:-1]) or path.name.endswith(".min.css") or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if path.suffix == ".html":
            text = "\n".join(STYLE_BLOCK.findall(text))
        if "bdh-hold" in text:
            yield rel.as_posix(), text


def _rgb(text):
    """'#rrggbb' or 'rgba(r,g,b,a)' -> ((r, g, b), alpha)."""
    text = text.strip()
    if text.startswith("#"):
        return tuple(int(text[i:i + 2], 16) for i in (1, 3, 5)), 1.0
    parts = [p.strip() for p in text[text.index("(") + 1:text.rindex(")")].split(",")]
    return tuple(int(p) for p in parts[:3]), float(parts[3]) if len(parts) > 3 else 1.0


def _luminance(rgb):
    def lin(c):
        c /= 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (lin(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a, b):
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def over(fill, alpha, bg):
    return tuple(alpha * f + (1 - alpha) * b for f, b in zip(fill, bg))


class SharedHoldStaticTests(SimpleTestCase):
    def test_sdk_hold_files_are_served_from_the_pinned_sdk(self):
        for name in ("sdk/bdh/hold.js", "sdk/bdh/hold.css"):
            with self.subTest(name=name):
                path = finders.find(name)
                self.assertTrue(path, f"{name} isn't found; is bdh-sdk >= 0.63 installed?")
                self.assertIn("bdh_sdk", Path(path).as_posix())

    def test_no_hold_text_style_cuts_text(self):
        # Hold text wraps, never "…" or one-line clipping (UX, #503). The compact hold used
        # to cut in the SDK's hold.css, and the hub carried an override until it pinned a
        # fixed SDK. Checks every hold rule the hub serves: the pinned SDK's hold.css and
        # any hub stylesheet or template style that targets a hold.
        sources = {"sdk/bdh/hold.css": Path(finders.find("sdk/bdh/hold.css")).read_text(encoding="utf-8")}
        for rel, text in hold_style_files():
            sources[rel] = text
        bad = []
        for rel, text in sources.items():
            css = CSS_COMMENT.sub("", text)
            for selector, body in CSS_RULE.findall(css):
                if rel != "sdk/bdh/hold.css" and "bdh-hold" not in selector:
                    continue
                if SR_ONLY.search(body):
                    continue  # visually hidden text (screen readers), not shown text
                if CUTS_TEXT.search(body):
                    bad.append(f"{rel}: {' '.join(selector.split())[:100]} {{{' '.join(body.split())[:120]}}}")
        self.assertEqual(bad, [], "hold text must wrap, not be cut")

    def test_the_cut_text_guard_sees_each_way_of_cutting(self):
        for body in ("text-overflow: ellipsis", "white-space:nowrap", "-webkit-line-clamp: 1",
                     "white-space: pre"):
            with self.subTest(body=body):
                self.assertTrue(CUTS_TEXT.search(body))
        for body in ("white-space: normal; text-overflow: clip", "white-space: pre-wrap", "white-space: pre-line"):
            with self.subTest(body=body):
                self.assertFalse(CUTS_TEXT.search(body))
        self.assertTrue(SR_ONLY.search("position:absolute; clip: rect(0 0 0 0); white-space: nowrap"))
        rules = CSS_RULE.findall("@media (max-width: 600px) { .bdh-hold .sub { white-space: nowrap } }")
        self.assertEqual([s.strip() for s, _ in rules], [".bdh-hold .sub"])

    def test_settings_danger_hold_keeps_contrast_on_its_cards(self):
        css = LAYOUT.read_text(encoding="utf-8")

        def prop(name):
            m = re.search(rf"{re.escape(name)}:\s*([^;]+);", css)
            self.assertTrue(m, f"{name} missing from {LAYOUT.name}")
            return _rgb(m.group(1))

        fg, _ = prop("--bdh-hold-danger-fg")
        fill, alpha = prop("--bdh-hold-danger-fill")
        for surface in ("--card", "--card2"):
            bg, _ = prop(surface)
            with self.subTest(surface=surface):
                self.assertGreaterEqual(round(contrast(fg, bg), 2), 4.5, "label over the card")
                self.assertGreaterEqual(round(contrast(fg, over(fill, alpha, bg)), 2), 4.5, "label over the full fill")

    def test_home_uninstall_hold_keeps_contrast_on_the_menu_day_and_night(self):
        # The popover surfaces: the home screen's tile menu (day and night).
        css = (ROOT / "hub" / "static" / "hub" / "home_edit.css").read_text(encoding="utf-8")
        menu = re.search(r"^\.he-menu\s*\{([^}]*--bdh-hold-danger-fg[^}]*)\}", css, re.M)
        self.assertTrue(menu, "home_edit.css sets no danger colours on .he-menu")
        fg, _ = _rgb(re.search(r"--bdh-hold-danger-fg:\s*([^;]+);", menu.group(1)).group(1))
        fill, alpha = _rgb(re.search(r"--bdh-hold-danger-fill:\s*([^;]+);", menu.group(1)).group(1))
        self.assertEqual(fg, (0xff, 0x9a, 0x9a))
        day = re.search(r"^\.he-menu\s*\{[^}]*?\bbackground:\s*(#[0-9a-f]{6})", css, re.M | re.I).group(1)
        night = re.search(r"body\.theme-night \.he-menu[^{]*\{[^}]*?\bbackground:\s*(#[0-9a-f]{6})", css, re.I).group(1)
        for name, surface in (("day", day), ("night", night)):
            bg, _ = _rgb(surface)
            with self.subTest(theme=name, surface=surface):
                self.assertGreaterEqual(round(contrast(fg, bg), 2), 4.5, "label over the menu")
                self.assertGreaterEqual(round(contrast(fg, over(fill, alpha, bg)), 2), 4.5, "label over the full fill")

    def test_night_quick_controls_popover_is_readable(self):
        # .hub-pop (home screen quick controls) at night: header and buttons on the warm surface.
        css = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")

        def rule(selector):
            m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
            self.assertTrue(m, f"no night rule for {selector}")
            return {k.strip(): v.strip() for k, v in (d.split(":", 1) for d in m.group(1).split(";") if ":" in d)}

        pop = _rgb(rule("body.theme-night .hub-pop")["background"])[0]
        head = _rgb(rule("body.theme-night .hub-pop-h")["color"])[0]
        btn = rule("body.theme-night .hub-pop .hub-quick-btn")
        self.assertGreaterEqual(round(contrast(head, pop), 2), 4.5, "header on the popover")
        self.assertGreaterEqual(round(contrast(_rgb(btn["color"])[0], _rgb(btn["background"])[0]), 2), 4.5,
                                "button text on the button")
        self.assertIn("outline", rule("body.theme-night .hub-pop .hub-quick-btn:focus-visible"))


class HoldGuardTests(SimpleTestCase):
    # A hold the file writes: the attribute on an element or set from script, not a selector
    # ('[data-bdh-hold]', ':not([data-bdh-hold])').
    HOLD_ATTR = re.compile(r"(?<!\[)data-bdh-hold(?![\]\w-])")

    def holds_in(self, text):
        return len(self.HOLD_ATTR.findall(COMMENTS.sub("", text)))

    def test_every_file_with_a_hold_has_a_browser_case(self):
        from . import test_holds_ui

        files = {rel: text for rel, text in ui_files() if self.holds_in(text)}
        found = set(files)
        self.assertTrue(found, "no holds found; is the scan looking in the right place?")
        missing = sorted(found - set(HOLD_PAGES))
        self.assertEqual(missing, [], "add these to hub/tests/hold_pages.py with a case in test_holds_ui.py")
        self.assertEqual(sorted(set(HOLD_PAGES) - found), [], "HOLD_PAGES lists files with no hold")
        for rel, cases in HOLD_PAGES.items():
            with self.subTest(file=rel):
                self.assertIsInstance(cases, tuple, "list the file's cases as a tuple")
                # A second hold in a file that already has one needs its own case (the wall
                # screen's sign-in hold shipped beside the tested Remove hold, untested).
                self.assertGreaterEqual(len(set(cases)), self.holds_in(files[rel]),
                                        f"{rel} renders more holds than it has cases in hold_pages.py")
                for name in cases:
                    self.assertTrue(hasattr(test_holds_ui.HoldCancelTests, f"case_{name}"), name)

    def test_the_hold_count_sees_each_hold_and_no_selector(self):
        text = ('<button data-bdh-hold data-hold-variant="compact">A</button>\n'
                "b.setAttribute('data-bdh-hold', '');\n"
                "document.querySelectorAll('.x [data-bdh-hold]'); /* data-bdh-hold in a comment */\n"
                "#f button:not([data-bdh-hold]) { opacity: .4 }")
        self.assertEqual(self.holds_in(text), 2)

    def test_no_hold_instructions_or_hand_rolled_holds(self):
        bad = []
        for rel, text in ui_files():
            visible = COMMENTS.sub(lambda m: "\n" * m.group(0).count("\n"), text)
            visible = ARIA_LABEL.sub('aria-label=""', visible)
            for allowed in ALLOWED_TEXT:
                visible = visible.replace(allowed, "")
            for n, line in enumerate(visible.splitlines(), 1):
                if BANNED_TEXT.search(line) or BANNED_CODE.search(line):
                    bad.append(f"{rel}:{n}: {line.strip()[:120]}")
        self.assertEqual(bad, [], "use the shared hold (data-bdh-hold) with no visible instruction")

    def test_the_instruction_guard_still_sees_shown_text(self):
        # The comment and allow-list carve-outs must not hide an instruction a page shows.
        shown = "b.textContent = 'Keep holding to remove'; // a comment\n<span>Hold to delete</span>"
        visible = COMMENTS.sub(lambda m: "\n" * m.group(0).count("\n"), shown)
        self.assertEqual(len([ln for ln in visible.splitlines() if BANNED_TEXT.search(ln)]), 2)
        self.assertFalse(BANNED_TEXT.search(COMMENTS.sub("", "/* Keep holding (12 px) */ x(); // Hold to x")))
        self.assertTrue(BANNED_TEXT.search("Tip: keep holding a tile to delete it."))


class SharedHoldPageTests(TestCase):
    def test_every_page_loads_the_shared_hold(self):
        # base.html carries it, so a hold works on any hub page without a per-page include.
        staff = get_user_model().objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(staff)
        page = self.client.get(reverse("hub_settings_ha"))
        self.assertContains(page, "/static/sdk/bdh/hold.js")
        self.assertContains(page, "/static/sdk/bdh/hold.css")
