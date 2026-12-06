"""Nothing reads "which connector reads this appliance" except through ``appliances.bindings``.

The old ``Appliance.install`` column is now ``legacy_install``: a shadow of the active binding kept for one
stable release so the previous image still runs on this schema. Code that reads it (or joins through it)
would treat an appliance with no connector as connected, or keep reading from an uninstalled connector.
This guard fails on any such new code path, in Python and in templates; the self-tests below prove it
catches each form of the bug.
"""
import ast
import io
import re
from pathlib import Path

from django.conf import settings
from django.core.exceptions import FieldError
from django.core.management import call_command
from django.template.base import Lexer, TokenType
from django.test import SimpleTestCase, TestCase

ROOT = Path(settings.BASE_DIR)
OWNERS = {"appliances/bindings.py", "appliances/models.py"}  # the only code that may touch the column
EXEMPT = {"appliances/tests/test_bindings_guard.py", "appliances/tests/test_bindings.py",
          "appliances/tests/test_migrations.py"}  # tests of the column itself
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "static", "staticfiles", "media", "__pycache__"}
LEGACY = {"legacy_install", "legacy_install_id"}
INSTALL = {"install", "install_id"}
QUERY_ARGS = {"select_related", "prefetch_related", "values", "values_list", "only", "defer", "order_by"}

# (template, expression): a path that looks like the old relation but is something the view prepared.
TEMPLATE_ALLOW = {
    # Connectors page rows: dicts the view builds from bindings.active(), not model relations.
    ("appliances/connectors.html", "row.install"),
    ("appliances/connectors.html", "row.appliances"),
    # The Manage page's uninstall block: the list bindings.bound_to() gave, with its token.
    ("hub_settings/app_manage.html", "uninstall.appliances"),
}


def _segments(name):
    return name.split("__")


def _bad_lookup(name, on_appliance):
    """Whether ORM lookup/path ``name`` goes through the old column (or a reverse join to bindings)."""
    segs = _segments(name)
    if LEGACY & set(segs):
        return "the old connector column"
    for i, s in enumerate(segs):
        if s in INSTALL and ((i == 0 and on_appliance) or (i > 0 and segs[i - 1] == "appliance")):
            return "Appliance.install (use appliances.bindings)"
        if s == "bindings" and i < len(segs) - 1:
            return "a join through bindings__ (use bindings.ACTIVE / bindings.bound_to)"
    return None


def _chain_names(node):
    """Names along an attribute/call chain: ``Appliance.objects.filter(...).first`` -> {Appliance, ...}."""
    out = set()
    while True:
        if isinstance(node, ast.Call):
            node = node.func
        elif isinstance(node, ast.Attribute):
            out.add(node.attr)
            node = node.value
        elif isinstance(node, ast.Subscript):
            node = node.value
        elif isinstance(node, ast.Name):
            out.add(node.id)
            return out
        else:
            return out


class _Visitor(ast.NodeVisitor):
    def __init__(self, path, lines):
        self.path, self.lines, self.found = path, lines, []
        self.appliance_vars = [set()]

    def flag(self, node, why):
        line = self.lines[node.lineno - 1].strip() if node.lineno <= len(self.lines) else ""
        self.found.append(f"{self.path}:{node.lineno}: {why}: {line}")

    def _on_appliance(self, node):
        names = _chain_names(node)
        return "Appliance" in names or bool(names & self.appliance_vars[-1])

    def visit_FunctionDef(self, node):
        self.appliance_vars.append(set())
        self.generic_visit(node)
        self.appliance_vars.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Assign(self, node):
        if self._on_appliance(node.value) and isinstance(node.value, (ast.Call, ast.Attribute)):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    self.appliance_vars[-1].add(t.id)
        self.generic_visit(node)

    def visit_Attribute(self, node):
        if node.attr in LEGACY:
            self.flag(node, "the old connector column")
        self.generic_visit(node)

    def visit_Call(self, node):
        on_appliance = self._on_appliance(node.func)
        for kw in node.keywords:
            if kw.arg and (why := _bad_lookup(kw.arg, on_appliance)):
                self.flag(node, why)
        func = node.func
        fname = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
        for arg in node.args:
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                if fname in QUERY_ARGS or fname in {"F", "Q", "OuterRef"}:
                    if why := _bad_lookup(arg.value, on_appliance and fname in QUERY_ARGS):
                        self.flag(node, why)
        self.generic_visit(node)

    def visit_Constant(self, node):
        if isinstance(node.value, str) and re.fullmatch(r"[a-z_]+(__[a-z_]+)+", node.value):
            if LEGACY & set(_segments(node.value)):
                self.flag(node, "the old connector column")
        self.generic_visit(node)


def scan_python(source, path="<snippet>"):
    v = _Visitor(path, source.splitlines())
    v.visit(ast.parse(source))
    return sorted(set(v.found))


_PATH = re.compile(r"(?<![\w.'\"])([A-Za-z_]\w*(?:\.\w+)+)")


def scan_template(source, path="<snippet>"):
    found = []
    for token in Lexer(source).tokenize():
        if token.token_type not in (TokenType.VAR, TokenType.BLOCK):
            continue
        for expr in _PATH.findall(token.contents):
            segs = expr.split(".")
            if any(s in INSTALL | LEGACY | {"appliances"} for s in segs[1:]):
                allowed = any(path == t and (expr == e or expr.startswith(e + "."))
                              for t, e in TEMPLATE_ALLOW)
                if not allowed:
                    found.append(f"{path}:{token.lineno}: {expr}")
    return found


def _python_files():
    for p in ROOT.rglob("*.py"):
        rel = p.relative_to(ROOT).as_posix()
        if SKIP_DIRS & set(p.relative_to(ROOT).parts) or "/migrations/" in f"/{rel}":
            continue
        if rel in OWNERS or rel in EXEMPT:
            continue
        yield rel, p


def _templates():
    for app in ("appliances", "hub_settings"):
        for p in (ROOT / app / "templates").rglob("*.html"):
            yield p.relative_to(ROOT / app / "templates").as_posix(), p


class GuardTests(SimpleTestCase):
    def test_no_python_reads_the_old_connector_column(self):
        found = []
        for rel, p in _python_files():
            found += scan_python(p.read_text(encoding="utf-8"), rel)
        self.assertEqual(found, [], "\n" + "\n".join(found) + "\n\nAsk appliances.bindings which connector reads "
                         "an appliance (active, connector_of, bound_to, ACTIVE).")

    def test_no_template_reads_the_old_connector_relation(self):
        found = []
        for rel, p in _templates():
            found += scan_template(p.read_text(encoding="utf-8"), rel)
        self.assertEqual(found, [], "\n" + "\n".join(found) + "\n\nHave the view pass what bindings says, and add "
                         "a commented TEMPLATE_ALLOW entry only for a value the view prepared.")

    def test_the_allowlist_has_no_stale_entries(self):
        sources = {rel: p.read_text(encoding="utf-8") for rel, p in _templates()}
        for template, expr in TEMPLATE_ALLOW:
            self.assertIn(expr, sources.get(template, ""), f"{template}: {expr} is no longer used; drop it")

    def test_the_python_guard_catches_each_form(self):
        for snippet in (
                "a.legacy_install_id",
                "Appliance.objects.filter(legacy_install=x)",
                "def f():\n    qs = Appliance.objects.all()\n    qs.filter(install__enabled=True)",
                "Mapping.objects.filter(appliance__legacy_install__enabled=True)",
                "Mapping.objects.filter(appliance__install__enabled=True)",
                "Appliance.objects.select_related('legacy_install')",
                "F('appliance__legacy_install')",
                "Appliance.objects.values('install_id')",
                "Appliance.objects.filter(install=x)",
                "Mapping.objects.filter(appliance__bindings__until__isnull=True)",
                "Appliance.objects.filter(bindings__install=x)",
        ):
            with self.subTest(snippet):
                self.assertTrue(scan_python(snippet), snippet)

    def test_the_python_guard_allows_bindings_and_installs(self):
        for snippet in (
                "binding.install",
                "Binding.objects.filter(install=x)",
                "AppInstall.objects.get(pk=1)",
                "install.app_id",
                "Binding.objects.filter(appliance=a, until__isnull=True).values('install_id')",
                "Appliance.objects.filter(bindings.ACTIVE)",
        ):
            with self.subTest(snippet):
                self.assertEqual(scan_python(snippet), [], snippet)

    def test_the_template_guard_catches_each_form(self):
        for snippet in (
                "{{ appliance.install }}",
                "{% with a=appliance %}{{ a.install|app_name }}{% endwith %}",
                "{% for x in rows %}{{ x.appliance.legacy_install_id }}{% endfor %}",
                "{{ record.appliances.all }}",
                "{% if appliance.install_id %}x{% endif %}",
        ):
            with self.subTest(snippet):
                self.assertTrue(scan_template(snippet), snippet)

    def test_the_template_guard_allows_what_the_view_prepared(self):
        self.assertEqual(scan_template("{{ row.install }}{{ row.appliances }}", "appliances/connectors.html"), [])
        self.assertEqual(scan_template("{{ install.app_id }}{{ binding.app_id }}"), [])

    def test_only_tokens_mints_credential_generations(self):
        """A generation is drawn by ``broker.tokens`` (random, never reused); nothing computes one."""
        found = []
        for rel, p in _python_files():
            if not rel.startswith(("broker/", "hub_settings/", "hub/")) or "/tests/" in f"/{rel}" or \
                    rel.split("/")[-1].startswith("test_"):
                continue
            tree = ast.parse(p.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                computed = []
                if isinstance(node, ast.AugAssign):
                    if isinstance(node.target, ast.Attribute) and node.target.attr == "generation":
                        computed.append(node)
                elif isinstance(node, ast.Assign):
                    for tgt in node.targets:
                        pairs = (zip(tgt.elts, node.value.elts)
                                 if isinstance(tgt, ast.Tuple) and isinstance(node.value, ast.Tuple)
                                 else [(tgt, node.value)])
                        for t, v in pairs:
                            if isinstance(t, ast.Attribute) and t.attr == "generation" and _computed(v):
                                computed.append(node)
                elif isinstance(node, ast.keyword) and node.arg == "generation" and _computed(node.value):
                    computed.append(node.value)
                found += [f"{rel}:{getattr(n, 'lineno', '?')}" for n in computed]
        self.assertEqual(found, [], "use broker.tokens.reserve_generation / rotate")


def _computed(value):
    return any(isinstance(n, (ast.BinOp, ast.Constant)) and not (isinstance(n, ast.Constant) and n.value is None)
               for n in ast.walk(value) if not isinstance(n, ast.Name))


class ShapeTests(TestCase):
    def test_the_old_relation_is_gone_from_the_models(self):
        from appliances.models import Appliance
        from broker.models import AppInstall

        self.assertFalse(hasattr(Appliance, "install"))
        self.assertFalse(hasattr(AppInstall, "appliances"))
        with self.assertRaises(FieldError):
            Appliance.objects.filter(install=1).exists()

    def test_the_migration_only_relaxes_the_old_column(self):
        """The previous image keeps writing ``install_id``: the schema change must leave it working."""
        out = io.StringIO()
        call_command("sqlmigrate", "appliances", "0004", stdout=out)
        sql = "\n".join(line for line in out.getvalue().splitlines() if not line.lstrip().startswith("--"))
        statements = [s.strip() for s in sql.split(";") if "install_id" in s and "appliances_appliance" in s]
        self.assertEqual(statements, ['ALTER TABLE "appliances_appliance" ALTER COLUMN "install_id" DROP NOT NULL'])
