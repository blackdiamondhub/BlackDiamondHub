"""A hold shows success only when the hub itself said ok.

A fetch follows redirects without a word: an expired session posts to the
sign-in page, which answers 200 with HTML. A hold that took any 2xx as
success said "done" for a change that never happened. So on every hub page
with a hold, each fetch's first step is ``.then(hubReply)`` (hub/reply.js:
success is a 2xx, not redirected, JSON with ``ok: true``), or the fetch is
marked as not deciding a hold's result, with the reason.
"""
import re

from django.test import SimpleTestCase

from .test_holds import ROOT, ui_files

HAS_HOLD = re.compile(r"\bbdh\.hold\(|data-bdh-hold\b|setAttribute\('data-bdh-hold'")
FETCH = re.compile(r"(?<![\w.])fetch\(")
THEN = re.compile(r"\.then\(\s*([^()\s,]*)")
EXEMPT = "Not a hold's result (hubReply guard):"


def unchecked_fetches(text):
    """Line numbers of fetches in ``text`` whose reply doesn't go through hubReply first."""
    if not HAS_HOLD.search(text):
        return []
    lines = text.splitlines()
    bad = []
    for m in FETCH.finditer(text):
        line = text.count("\n", 0, m.start())
        nearby = lines[max(0, line - 1):line + 1]
        if any(EXEMPT in s for s in nearby):
            continue
        then = THEN.search(text, m.end())
        if then is None or ";" in text[m.end():then.start()] or then.group(1) != "hubReply":
            bad.append(line + 1)
    return bad


class HoldRepliesTest(SimpleTestCase):
    def test_every_fetch_on_a_hold_page_goes_through_hubreply(self):
        found = {rel: lines for rel, text in ui_files() if (lines := unchecked_fetches(text))}
        self.assertEqual(found, {}, f"use .then(hubReply), or say why not with '// {EXEMPT} <reason>'")

    def test_reply_js_loads_before_any_page_script(self):
        base = (ROOT / "templates" / "base.html").read_text(encoding="utf-8")
        self.assertLess(base.index("hub/reply.js"), base.index("{% block extra_head %}"))
        self.assertLess(base.index("hub/reply.js"), base.index("{% block content %}"))

    def test_the_scan_sees_a_2xx_taken_for_success(self):
        hold = "<button data-bdh-hold></button><script>"
        self.assertEqual(unchecked_fetches(hold + "fetch(u, {method: 'POST'}).then(function (r) { if (r.ok) done(); });"), [1])
        self.assertEqual(unchecked_fetches(hold + "fetch(u).then(r => r.json()).then(d => d.ok);"), [1])
        self.assertEqual(unchecked_fetches(hold + "var p = fetch(u, opts);"), [1])
        self.assertEqual(unchecked_fetches(hold + "fetch(u, {\n  method: 'POST',\n}).then(hubReply).then(f);"), [])
        self.assertEqual(unchecked_fetches(hold + "\n// " + EXEMPT + " a poll\nfetch(u).then(f);"), [])
        # A page with no hold isn't this test's business.
        self.assertEqual(unchecked_fetches("<script>fetch(u).then(f);</script>"), [])
