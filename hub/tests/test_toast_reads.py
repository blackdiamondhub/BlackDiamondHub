"""Selenium tests read hub toasts with tests.selenium_helpers.shown_toast (#520).

ui.js inserts a toast at opacity 0 and fades it in from the next animation
frame. WebDriver counts opacity 0 as hidden, so a test that waits for the
toast element to exist and then reads its ``.text`` gets '' whenever it wins
the race with that frame (a loaded CI runner). shown_toast waits until the
toast is on screen and reads it in the same step. This scan fails on a test
that picks out a single toast with find_element or a *_located condition.
Plural ``find_elements`` (counting toasts, checking there is none) and
``textContent`` reads in JS are fine: neither depends on the fade.
"""

import re
from pathlib import Path

from django.test import SimpleTestCase

REPO = Path(__file__).resolve().parents[2]
SKIP = {"venv", ".venv", "node_modules", "staticfiles", "media", "build", "dist", ".git"}
# find_element(By.X, "...bdh-toast...") or EC.*_element_located((By.X, "...bdh-toast...")),
# over line breaks; bdh-toast-text and the .bdh-toasts stack fade with it, so they count too.
SINGLE_TOAST = re.compile(
    r"""(find_element|_element_located)\s*\(\s*\(?\s*By\.\w+\s*,\s*(?P<q>["'])[^"']*bdh-toast[^"']*(?P=q)""")


def _found(source):
    return [source.count("\n", 0, m.start()) + 1 for m in SINGLE_TOAST.finditer(source)]


class ToastReadTests(SimpleTestCase):
    def test_tests_read_toasts_with_shown_toast(self):
        bad = []
        files = [p for p in REPO.rglob("*.py")
                 if "tests" in p.relative_to(REPO).parts[:-1] or p.name.startswith("test_")]
        files = [p for p in files if not set(p.relative_to(REPO).parts) & SKIP and p != Path(__file__).resolve()]
        self.assertGreater(len(files), 50, "the scan found almost no test files")
        for path in files:
            for line in _found(path.read_text(encoding="utf-8")):
                bad.append(f"{path.relative_to(REPO).as_posix()}:{line}")
        self.assertEqual(
            bad, [],
            "A toast is at opacity 0 for its first frame and WebDriver reads hidden text as ''. "
            "Use tests.selenium_helpers.shown_toast(driver) to read a toast:\n  " + "\n  ".join(bad))

    def test_the_scan_catches_the_patterns(self):
        # The read #520 failed on, and its variants; and reads that are fine.
        for src in (
            'WebDriverWait(b, 3).until(\n    lambda d: d.find_element(By.CSS_SELECTOR, ".bdh-toast"))',
            "self.browser.find_element(By.CSS_SELECTOR, '.bdh-toast.tone-warning').text",
            'EC.visibility_of_element_located((By.CLASS_NAME, "bdh-toast"))',
            'EC.presence_of_element_located(\n    (By.CSS_SELECTOR, ".bdh-toasts .bdh-toast-text"))',
        ):
            with self.subTest(src=src):
                self.assertEqual(len(_found(src)), 1)
        for src in (
            'self.assertFalse(self.browser.find_elements(By.CSS_SELECTOR, ".bdh-toast.tone-warning"))',
            "self.js(\"return document.querySelector('.bdh-toast').textContent\")",
            'b.find_element(By.CSS_SELECTOR, ".bdh-sheet")',
        ):
            with self.subTest(src=src):
                self.assertEqual(_found(src), [])
