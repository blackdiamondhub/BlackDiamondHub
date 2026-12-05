"""No app name on any hub surface is made out of an app id (#483).

``broker.names`` is the one place that names an app: the catalog's curated
name, else a tile title, else (only then) the id made readable. This test
reads the hub's own code and templates and fails on the ways a label has been
made from an id before:

R1  ``x.replace("_", " ").title()`` (or ``.capitalize()``): an id dressed up.
R2  a label key (``"label"``, ``"name"``, ``"title"``, ``provider_title`` ...)
    in a dict or a call whose value is, or falls back to, an id.
R3  a ``*label*``/``*name*``/``*title*`` function returning an id.
R4  an id assigned to a label/name/title variable (then returned, printed...).
R5  ``<a label> or <an id>``: a name with the id as its fallback.
T1  a template printing an app id as text, or in a label attribute
    (``aria-label``, ``title``, ``alt``), unless through ``|app_name``.

An id is ``<anything>.app_id``, a bare ``app_id``, or ``.id`` on a spec,
install or record. Ids are still fine as keys, URLs, data attributes and log
text. A line that really means to show an id (a diagnostic under the name)
says so: ``# id-ok: <why>`` or ``{# id-ok: <why> #}``. The self-tests below
prove each rule catches the bypass it is for.
"""
import ast
import re
import subprocess
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[2]
PACKAGES = ("hub", "broker", "hub_settings", "hub_mcp", "BlackDiamondHub", "templates", "display", "appliances",
            "assistant", "cameras")
EXEMPT = {"broker/names.py"}  # the one place allowed to make a name from an id

LABEL_KEYS = {"label", "name", "title", "app_label", "app_name", "app_title", "provider_title", "provider_name",
              "consumer_title", "caption"}
LABEL_WORD = re.compile(r"(label|name|title|caption)", re.IGNORECASE)
ID_OWNERS = {"spec", "install", "record", "plugin", "app_spec", "installed", "inst", "rec"}
MARK = "id-ok"


# --- python ---------------------------------------------------------------------------

def _is_id(node):
    """Whether ``node`` is an app id (possibly wrapped in ``str()``)."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "str" and node.args:
        return _is_id(node.args[0])
    if isinstance(node, ast.Name):
        return node.id == "app_id"
    if isinstance(node, ast.Attribute):
        if node.attr == "app_id":
            return True
        if node.attr == "id":
            owner = node.value
            name = owner.id if isinstance(owner, ast.Name) else getattr(owner, "attr", "")
            return name in ID_OWNERS or name.endswith("spec")
    return False


def _falls_back_to_id(node):
    """``node`` is an id, or a conditional/``or`` with an id as one outcome."""
    if _is_id(node):
        return True
    if isinstance(node, ast.IfExp):
        return _falls_back_to_id(node.body) or _falls_back_to_id(node.orelse)
    if isinstance(node, ast.BoolOp):
        return any(_falls_back_to_id(v) for v in node.values)
    if isinstance(node, ast.JoinedStr):
        parts = [v for v in node.values if not (isinstance(v, ast.Constant) and not str(v.value).strip())]
        return len(parts) == 1 and isinstance(parts[0], ast.FormattedValue) and _falls_back_to_id(parts[0].value)
    return False


def _labelish(node):
    """``node`` reads like a display name: ``title``, ``spec.label``, ``entry.get("name")``, ``x["title"]``."""
    if isinstance(node, ast.Name):
        return bool(LABEL_WORD.search(node.id))
    if isinstance(node, ast.Attribute):
        return bool(LABEL_WORD.search(node.attr))
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "get" and node.args:
            arg = node.args[0]
            return isinstance(arg, ast.Constant) and isinstance(arg.value, str) and bool(LABEL_WORD.search(arg.value))
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        return bool(LABEL_WORD.search(name))
    if isinstance(node, ast.Subscript):
        key = node.slice
        return isinstance(key, ast.Constant) and isinstance(key.value, str) and bool(LABEL_WORD.search(key.value))
    return False


def _is_label_target(name):
    return bool(re.search(r"(^|_)(label|name|title|caption)$", name, re.IGNORECASE))


class _Finder(ast.NodeVisitor):
    def __init__(self):
        self.hits = []
        self._functions = []

    def hit(self, node, rule):
        self.hits.append((node.lineno, rule))

    def visit_FunctionDef(self, node):
        self._functions.append(node.name)
        self.generic_visit(node)
        self._functions.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node):
        func = node.func
        # R1: .replace("_", " ") then .title()/.capitalize()
        if isinstance(func, ast.Attribute) and func.attr in ("title", "capitalize"):
            inner = func.value
            while isinstance(inner, ast.Call) and isinstance(inner.func, ast.Attribute) and inner.func.attr == "strip":
                inner = inner.func.value
            if (isinstance(inner, ast.Call) and isinstance(inner.func, ast.Attribute) and inner.func.attr == "replace"
                    and inner.args and isinstance(inner.args[0], ast.Constant) and inner.args[0].value in ("_", "-")):
                self.hit(node, "R1 id made readable with replace().title()")
        # R2 (keywords): format(name=app_id), Row(label=spec.id)
        for kw in node.keywords:
            if kw.arg in LABEL_KEYS and _falls_back_to_id(kw.value):
                self.hit(node, f"R2 {kw.arg}= falls back to an id")
        self.generic_visit(node)

    def visit_Dict(self, node):
        for key, value in zip(node.keys, node.values):
            if (isinstance(key, ast.Constant) and key.value in LABEL_KEYS and value is not None
                    and _falls_back_to_id(value)):
                self.hit(value, f"R2 {key.value!r} falls back to an id")
        self.generic_visit(node)

    def visit_Return(self, node):
        if (self._functions and LABEL_WORD.search(self._functions[-1]) and node.value is not None
                and _falls_back_to_id(node.value)):
            self.hit(node, f"R3 {self._functions[-1]}() returns an id")
        self.generic_visit(node)

    def visit_Assign(self, node):
        for target in node.targets:
            if isinstance(target, ast.Name) and _is_label_target(target.id) and _falls_back_to_id(node.value):
                self.hit(node, f"R4 {target.id} = an id")
        self.generic_visit(node)

    def visit_BoolOp(self, node):
        if isinstance(node.op, ast.Or) and len(node.values) >= 2 and _is_id(node.values[-1]) \
                and any(_labelish(v) for v in node.values[:-1]):
            self.hit(node, "R5 a name with the id as its fallback")
        self.generic_visit(node)


def scan_python(source, rel="<test>"):
    """``["rel:line: rule"]`` for each id-made label in ``source``."""
    tree = ast.parse(source)
    finder = _Finder()
    finder.visit(tree)
    lines = source.splitlines()
    out = []
    for lineno, rule in sorted(set(finder.hits)):
        line = lines[lineno - 1] if lineno <= len(lines) else ""
        if MARK in line:
            continue
        out.append(f"{rel}:{lineno}: {rule}: {line.strip()}")
    return out


# --- templates ------------------------------------------------------------------------

LABEL_ATTRS = {"aria-label", "title", "alt", "data-title", "placeholder"}
_VAR = re.compile(r"\{\{\s*([^}|]+?)\s*(\|[^}]*)?\}\}")
_ID_VAR = re.compile(r"(^|\.)app_id$|^(spec|install|record|plugin|app|a|s)\.id$")
_BLOCKS = re.compile(r"<(script|style)\b.*?</\1>", re.IGNORECASE | re.DOTALL)
_ATTR_BEFORE = re.compile(r"([\w:-]+)\s*=\s*\"[^\"]*$")


def scan_template(text, rel="<test>"):
    """``["rel:line: T1 ..."]`` for each template variable that prints an app id as a label."""
    # Script and style blocks: ids there are data, never text (blank them, keep line numbers).
    text = _BLOCKS.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), text)
    lines = text.splitlines()
    out = []
    for m in _VAR.finditer(text):
        expr, filters = m.group(1).strip(), m.group(2) or ""
        if not _ID_VAR.search(expr) or "app_name" in filters:
            continue
        lineno = text.count("\n", 0, m.start()) + 1
        if MARK in lines[lineno - 1]:
            continue
        before = text[:m.start()]
        in_tag = before.rfind("<") > before.rfind(">")
        if in_tag:
            attr = _ATTR_BEFORE.search(before[before.rfind("<"):])
            if not attr or attr.group(1).lower() not in LABEL_ATTRS:
                continue
            where = f'in {attr.group(1)}=""'
        else:
            where = "as text"
        out.append(f"{rel}:{lineno}: T1 {{{{ {expr} }}}} printed {where}: {lines[lineno - 1].strip()}")
    return out


# --- the hub's files ------------------------------------------------------------------

_HTML_SINK = re.compile(r"(\.innerHTML\s*\+?=|\.outerHTML\s*=|insertAdjacentHTML\s*\()")
_JS_LABEL = re.compile(r"\b[A-Za-z_$][\w$]*\.(app|app_label|app_name|app_title|label|title|name)\b(?!\s*\()")


def scan_js(text, rel="<test>"):
    """``["rel:line: J1 ..."]`` for an app label put into HTML markup unescaped.

    Labels reach the page as text (``textContent``, ``setAttribute``); a
    renderer building markup must pass every label through ``esc()``."""
    out = []
    lines = text.splitlines()
    for m in _HTML_SINK.finditer(text):
        end = text.find(";\n", m.end())
        stmt = text[m.end(): end if end != -1 else len(text)]
        lineno = text.count("\n", 0, m.start()) + 1
        if MARK in lines[lineno - 1]:
            continue
        for label in _JS_LABEL.finditer(stmt):
            before = stmt[:label.start()]
            if re.search(r"esc\(\s*$", before) or re.search(r"(dataset|getAttribute)\s*$", before):
                continue
            out.append(f"{rel}:{lineno}: J1 {label.group(0)} put into HTML unescaped: {lines[lineno - 1].strip()}")
    return out


def _files():
    try:
        listed = subprocess.run(["git", "ls-files", "--", *PACKAGES], cwd=ROOT, capture_output=True, text=True,
                                check=True).stdout.splitlines()
        paths = [ROOT / p for p in listed]
    except (OSError, subprocess.CalledProcessError):
        paths = [p for pkg in PACKAGES for p in (ROOT / pkg).rglob("*")]
    for path in sorted(set(paths)):
        rel = path.relative_to(ROOT).as_posix()
        if not path.is_file() or rel in EXEMPT or "/migrations/" in rel:
            continue
        if "/tests/" in f"/{rel}" or path.name.startswith("test") or "/e2e/" in rel:
            continue
        if path.suffix in (".py", ".html", ".js") and "/vendor/" not in rel and not rel.endswith(".min.js"):
            yield rel, path


def offenders():
    out = []
    for rel, path in _files():
        text = path.read_text(encoding="utf-8")
        if path.suffix == ".py":
            out += scan_python(text, rel)
        elif path.suffix == ".html":
            out += scan_template(text, rel) + scan_js(text, rel)
        else:
            out += scan_js(text, rel)
    return out


class HubCodeTests(SimpleTestCase):
    def test_no_label_is_made_from_an_app_id(self):
        found = offenders()
        self.assertEqual(found, [], "\n" + "\n".join(found) + "\n\nName apps with broker.names (app_name, "
                         "install_name, name_for; |app_name in templates). A real diagnostic id: mark it id-ok.")

    def test_it_scans_the_surfaces(self):
        seen = {rel for rel, _ in _files()}
        for rel in ("hub_settings/apps_views.py", "hub_settings/guests_views.py", "broker/views.py",
                    "broker/proxy.py", "hub/quick.py", "hub/provides.py", "hub_settings/prefs.py",
                    "hub_settings/phone.py", "hub/tools.py", "appliances/views.py",
                    "hub_settings/templates/hub_settings/store.html",
                    "appliances/templates/appliances/details.html"):
            self.assertIn(rel, seen)
        self.assertNotIn("broker/names.py", seen)


# --- the rules catch what they're for -------------------------------------------------

def _py(src):
    return scan_python(src.strip() + "\n")


class BypassTests(SimpleTestCase):
    """A representative new bypass of each kind fails this test."""

    def test_r1_replace_title(self):
        self.assertTrue(_py("def f(app_id):\n    return app_id.replace('_', ' ').title()"))
        self.assertTrue(_py("x = spec.id.replace('-', ' ').strip().capitalize()"))
        self.assertFalse(_py("x = 'a_b'.replace('_', '-')"))

    def test_r2_ternary_ending_in_spec_id(self):
        self.assertTrue(_py("row = {'label': spec.tiles[0].title if spec.tiles else spec.id}"))

    def test_r2_label_is_install_app_id(self):
        self.assertTrue(_py("row = {'label': install.app_id}"))
        self.assertTrue(_py("row = {'name': str(record.app_id)}"))
        self.assertTrue(_py("row = {'provider_title': f'{app_id}'}"))

    def test_r2_store_list_label(self):
        # The Store's list row, as it was before #483 ("name": entry.get("name") or app_id).
        src = ("def store(data):\n    apps = []\n    for app_id, entry in data.items():\n"
               "        apps.append({'id': app_id, 'name': entry.get('name') or app_id})\n    return apps")
        self.assertTrue(_py(src))

    def test_r2_keyword(self):
        self.assertTrue(_py("msg = TEMPLATE.format(name=install.app_id)"))
        self.assertTrue(_py("page(title=spec.id)"))

    def test_r3_function_returns_id(self):
        self.assertTrue(_py("def _install_name(install):\n    return (install.manifest or {}).get('name') or install.app_id"))
        self.assertTrue(_py("def _title(spec, request):\n    return tile.title if tile else spec.id"))

    def test_r4_assigned_then_returned(self):
        src = "def describe(install):\n    label = install.app_id\n    return {'label': label}"
        self.assertTrue(_py(src))
        self.assertTrue(_py("name = display(install) if install else app_id"))

    def test_r5_name_or_id(self):
        self.assertTrue(_py("print(f'{app_title or app_id}')"))
        self.assertTrue(_py("x = meta['name'] or record.app_id"))

    def test_keys_and_logs_are_fine(self):
        self.assertFalse(_py(
            "row = {'id': install.app_id, 'url': reverse('x', args=[spec.id])}\n"
            "log.info('%s started', app_id)\n"
            "AppInstall.objects.filter(app_id=app_id)\n"
            "label = names.app_name(app_id)\n"
            "def _label(spec):\n    return names.app_name(spec.id, spec=spec)"))

    def test_marked_line_is_allowed(self):
        self.assertFalse(_py("row = {'label': install.app_id}  # id-ok: the MCP diagnostic"))

    def test_t1_template_printing_install_app_id(self):
        self.assertTrue(scan_template("<p>read by {{ appliance.install.app_id }}.</p>"))
        self.assertTrue(scan_template("<td>{{ e.app_id }}</td>"))
        self.assertTrue(scan_template("<small>{{ a.id }}</small>"))
        self.assertTrue(scan_template('<img alt="{{ spec.id }}">'))
        self.assertTrue(scan_template('<button aria-label="Open {{ install.app_id }}">'))

    def test_t1_allowed_uses(self):
        self.assertFalse(scan_template(
            '<p>read by {{ appliance.install|app_name }}, {{ e.app_id|app_name }}</p>\n'
            '<div id="app-{{ a.id }}" data-app="{{ a.id }}"><a href="/apps/{{ spec.id }}/">x</a></div>\n'
            "<script>var id = '{{ spec.id|escapejs }}';</script>\n"
            '<small>{{ a.id }}{# id-ok: diagnostic #}</small>'))

    def test_j1_label_into_markup(self):
        self.assertTrue(scan_js("cap.innerHTML = '<b>' + g.app + '</b>';\n"))
        self.assertTrue(scan_js("row.innerHTML = `<span>${s.label}</span>`;\n"))
        self.assertTrue(scan_js("list.insertAdjacentHTML('beforeend', '<li>' + item.title + '</li>');\n"))

    def test_j1_text_and_escaped_are_fine(self):
        self.assertFalse(scan_js(
            "cap.textContent = g.app;\n"
            "row.innerHTML = `<b>${esc(s.value)}</b>${esc(s.label)}`;\n"
            "t.innerHTML = '<td>' + esc(c.app) + '</td>';\n"))
