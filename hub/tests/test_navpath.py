"""A navigation path in copy never breaks across lines and never uses "›" (UX rule; :mod:`hub.navpath`).

The class: any user-facing string (templates, scripts, and Python string literals other than docstrings)
with "›"/"&rsaquo;" between words, or an arrow with a plain space next to it, fails here. Comments and
docstrings are not copy. Build paths with :func:`hub.navpath.path` / ``{% navpath %}`` instead.
"""
import ast
import pathlib
import re

from django.template import Context, Template
from django.test import SimpleTestCase

from hub import navpath

ROOT = pathlib.Path(__file__).resolve().parents[2]
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "migrations", "tests", "docs", "h2run",
             "staticfiles", "static_root", "media", "backups"}
#: A navigation path: Settings or Apps, then one or more separated steps ("{x}" stands for an f-string value).
PATH = re.compile(r"\b(?:Settings|Apps)\b(?:[ \u00a0]*(?:→|›|&rsaquo;|&rarr;|>)[ \u00a0]*(?:\{[^}]*\}|<[^>]*>|[\w&;-]+))+")
#: A link's trailing arrow after a plain space ("Open PetKit →"): it can wrap onto a line of its own.
LOOSE_TAIL = re.compile(r"\S (?:→|&rarr;)[ \t]*$", re.M)
#: Template/script comments aren't copy.
HTML_COMMENTS = re.compile(r"{#.*?#}|{% comment %}.*?{% endcomment %}|<!--.*?-->", re.S)
JS_COMMENTS = re.compile(r"/\*.*?\*/|(?<![:\"'])//[^\n]*", re.S)


def _files(*suffixes):
    for p in ROOT.rglob("*"):
        if p.suffix in suffixes and not (set(p.relative_to(ROOT).parts[:-1]) & SKIP_DIRS) \
                and not p.name.startswith("test"):
            yield p


def bad(text):
    """The offending snippets in one piece of copy: a path that uses "›" (or ">"), or has a plain space by a
    separator; a link arrow that can wrap away from its words."""
    out = [m.group(0) for m in PATH.finditer(text)
           if re.search(r"›|&rsaquo;|>(?![^<]*<)| [→>]|→ |&rarr; | &rarr;", re.sub(r"<[^>]*>", "", m.group(0)))]
    return out + [m.group(0) for m in LOOSE_TAIL.finditer(text)]


def _copy_strings(tree):
    docs = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            for part in node.values:
                docs.add(id(part))  # read as part of the whole f-string below
            yield node.lineno, "".join(v.value if isinstance(v, ast.Constant) else "{x}" for v in node.values)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docs.add(id(first.value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            docs.add(id(node.value))  # a bare string statement is a comment
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
            yield node.lineno, node.value


#: Command-line output (management commands, the MCP client) isn't shown in a browser or a push.
CLI = re.compile(r"/management/commands/")


def offenders():
    found = []
    for p in _files(".py"):
        if CLI.search(p.as_posix()):
            continue
        rel = p.relative_to(ROOT).as_posix()
        try:
            tree = ast.parse(p.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for line, s in _copy_strings(tree):
            found += [(rel, line, b) for b in bad(s)]
    for p in _files(".html"):
        rel = p.relative_to(ROOT).as_posix()
        src = HTML_COMMENTS.sub(lambda m: "\n" * m.group(0).count("\n"), p.read_text(encoding="utf-8"))
        src = JS_COMMENTS.sub(lambda m: "\n" * m.group(0).count("\n"), src)
        for i, line in enumerate(src.splitlines(), 1):
            found += [(rel, i, b) for b in bad(line)]
    for p in _files(".js"):
        rel = p.relative_to(ROOT).as_posix()
        src = JS_COMMENTS.sub(lambda m: "\n" * m.group(0).count("\n"), p.read_text(encoding="utf-8"))
        for i, line in enumerate(src.splitlines(), 1):
            found += [(rel, i, b) for b in bad(line)]
    return found


class NavPathTests(SimpleTestCase):
    def test_a_path_is_one_unbreakable_phrase(self):
        s = navpath.settings("Phone notifications")
        self.assertEqual(s, "Settings\u00a0→\u00a0Phone\u00a0notifications")
        self.assertNotIn(" ", s)
        self.assertEqual(navpath.after("Open PetKit"), "Open PetKit\u00a0›")  # "›" for links, "→" for paths
        html = Template('{% load navpath %}{% navpath "Settings" "Connectors" %}').render(Context())
        self.assertEqual(html, "Settings\u00a0→\u00a0Connectors")

    def test_negative_control_the_scan_sees_each_kind(self):
        for s in ("Settings › Connectors", "Settings &rsaquo; Apps", "Settings → Connectors", "Open PetKit →",
                  "Settings\u00a0→ Apps", "Settings > Apps", "Apps → Manage → Permissions",
                  "Settings → Apps → {x} → Talks to"):
            with self.subTest(s):
                self.assertTrue(bad(s))
        for s in (navpath.settings("Connectors"), navpath.after("Open PetKit"), "Connect ›", "Ignored (2) ›",
                  "Feed → 2 portions", "version {x} → {x}: the version that runs", "Apps that may send"):
            with self.subTest(s):
                self.assertFalse(bad(s))

    def test_no_copy_breaks_a_path_or_uses_a_chevron_in_one(self):
        found = offenders()
        self.assertEqual(found, [], "build these with hub.navpath / {% navpath %}:\n"
                         + "\n".join(f"{f}:{n}: {b!r}" for f, n, b in found))