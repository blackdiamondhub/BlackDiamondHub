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
# Manager/queryset methods: ``<install>.appliances.<one of these>`` is the old reverse accessor.
MANAGER = {"all", "filter", "exclude", "get", "first", "last", "count", "exists", "values", "values_list",
           "order_by", "select_related", "update", "delete", "create", "get_or_create", "iterator", "none"}
# Writers to the history store: each must say which appliance row the values were accepted for.
HISTORY_WRITERS = {"ingest", "ingest_event"}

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

    def _appliance_like(self, node):
        """``appliance``, ``inc.appliance``, ``self.appliance``, a variable assigned from ``Appliance...``."""
        names = _chain_names(node)
        return bool(names & self.appliance_vars[-1]) or any("appliance" in n.lower() for n in names
                                                             if not n.lower().startswith("appliances_"))

    def visit_Attribute(self, node):
        if node.attr in LEGACY:
            self.flag(node, "the old connector column")
        elif node.attr in INSTALL and self._appliance_like(node.value) and "Binding" not in _chain_names(node.value):
            self.flag(node, "Appliance.install (use appliances.bindings)")
        elif node.attr == "appliances" and isinstance(node.value, (ast.Name, ast.Attribute)) \
                and getattr(node, "_manager_call", False):
            self.flag(node, "the old install.appliances accessor (use bindings.bound_to)")
        self.generic_visit(node)

    def visit_Call(self, node):
        on_appliance = self._on_appliance(node.func)
        func0 = node.func
        if isinstance(func0, ast.Attribute) and func0.attr in MANAGER and isinstance(func0.value, ast.Attribute) \
                and func0.value.attr == "appliances":
            func0.value._manager_call = True
        if isinstance(func0, ast.Name) and func0.id in {"getattr", "hasattr"} and len(node.args) >= 2:
            target, attr = node.args[0], node.args[1]
            if isinstance(attr, ast.Constant) and attr.value in INSTALL | LEGACY and self._appliance_like(target):
                self.flag(node, "Appliance.install (use appliances.bindings)")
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
    """Every template the hub ships: each Django app's ``templates/`` and the root ``templates/``."""
    for d in ROOT.rglob("templates"):
        if not d.is_dir() or SKIP_DIRS & set(d.relative_to(ROOT).parts):
            continue
        for p in d.rglob("*.html"):
            yield p.relative_to(d).as_posix(), p


def scan_history_writers(source, path="<snippet>"):
    """Calls to the history store's writers that don't say which appliance row they write for."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
        owner = f.value.id if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) else ""
        if name in HISTORY_WRITERS and owner in {"store", ""} and \
                not any(kw.arg in ("appliance_pk", None) for kw in node.keywords):
            found.append(f"{path}:{node.lineno}: {name}() without appliance_pk")
    return found


class GuardTests(SimpleTestCase):
    def test_no_python_reads_the_old_connector_column(self):
        found = []
        for rel, p in _python_files():
            found += scan_python(p.read_text(encoding="utf-8"), rel)
        self.assertEqual(found, [], "\n" + "\n".join(found) + "\n\nAsk appliances.bindings which connector reads "
                         "an appliance (active, connector_of, bound_to, ACTIVE).")

    def test_every_history_write_names_its_appliance_row(self):
        """Without ``appliance_pk`` the store can't tell an accepted reading from a late one for a removed
        appliance (or a new one with the same key), so it would write it."""
        found = []
        for rel, p in _python_files():
            if "/tests/" in f"/{rel}" or rel.split("/")[-1].startswith("test_"):
                continue
            found += scan_history_writers(p.read_text(encoding="utf-8"), rel)
        self.assertEqual(found, [], "\n".join(found))

    def test_the_history_writer_guard_catches_a_missing_pk(self):
        self.assertTrue(scan_history_writers("store.ingest('k', {}, 1, 'esphome')"))
        self.assertTrue(scan_history_writers("ingest_event('k', 'x', 1, {}, 'ha')"))
        self.assertEqual(scan_history_writers("store.ingest('k', {}, 1, 'e', appliance_pk=a.pk)"), [])
        self.assertEqual(scan_history_writers("history.ingest(appliance, v, 1, 'e')"), [])

    def test_the_template_scan_covers_every_template_directory(self):
        dirs = {p.parent.as_posix() for _rel, p in _templates()}
        self.assertTrue(any(d.startswith((ROOT / "templates").as_posix()) for d in dirs), "root templates/")
        for app in ("appliances", "hub_settings", "broker", "display", "wallscreens"):
            self.assertTrue(any(f"/{app}/templates" in d for d in dirs), app)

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
                "appliance.install",
                "appliance.install_id",
                "inc.appliance.install.app_id",
                "self.appliance.install_id",
                "def f():\n    a = Appliance.objects.get(pk=1)\n    return a.install",
                "getattr(appliance, 'install', None)",
                "record.appliances.all()",
                "install.appliances.filter(verdict='good')",
                "self.install.appliances.count()",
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
                "binding.install_id",
                "active.install",
                "Binding.objects.filter(appliance=a).first().install",
                "bindings.active(appliance).install",
                "appliances.bindings",
                "rows = bindings.bound_to(record)\nrows.all()",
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
            if not rel.startswith(("broker/", "hub_settings/", "hub/", "appliances/")) or "/tests/" in f"/{rel}" or \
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
        self.assertEqual(found, [], "use broker.tokens.next_generation / rotate")

    def test_every_minted_generation_names_the_build_it_is_for(self):
        """A token generation identifies one build: every call of ``next_generation`` outside the tests
        says which (``image=``), and nothing creates an ``IssuedGeneration`` but ``broker.tokens``."""
        missing, stray = [], []
        for rel, p in _python_files():
            if "/tests/" in f"/{rel}" or rel.split("/")[-1].startswith("test_") or "/migrations/" in f"/{rel}":
                continue
            tree = ast.parse(p.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                if name == "next_generation" and not any(k.arg == "image" for k in node.keywords):
                    missing.append(f"{rel}:{node.lineno}")
                if rel != "broker/tokens.py" and name in ("create", "bulk_create", "get_or_create") and \
                        isinstance(node.func, ast.Attribute) and "IssuedGeneration" in ast.unparse(node.func.value):
                    stray.append(f"{rel}:{node.lineno}")
        self.assertEqual(missing, [], "say which build a new generation is for: next_generation(..., image=...)")
        self.assertEqual(stray, [], "only broker.tokens records generations")

    def test_the_mint_guard_sees_a_mint_with_no_build(self):
        tree = ast.parse("tokens.next_generation('x', 3)\nnext_generation('x', image='sha256:a')\n")
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
        self.assertEqual([any(k.arg == "image" for k in c.keywords) for c in calls], [False, True])

    def test_only_switch_generation_changes_a_generation(self):
        """One writer of an install's token generation (``broker.tokens.switch_generation``): every change
        goes through settings_pending → confirm_token there, and a field that must move with it (HA's
        ``ha_generation``) is written in the same write. Outside it nothing assigns ``generation`` /
        ``previous_generation`` / ``settings_pending``, updates them, or saves them (``AppInstall.save``
        draws a new row's first one; ``confirm_token`` only clears pending)."""
        found = []
        for rel, p in _python_files():
            if "/tests/" in f"/{rel}" or rel.split("/")[-1].startswith("test_") or "/migrations/" in f"/{rel}":
                continue
            found += scan_generation_writes(p.read_text(encoding="utf-8"), rel)
        self.assertEqual(found, [], "change a token generation with broker.tokens.switch_generation")

    def test_the_generation_writer_guard_catches_each_form(self):
        for snippet in (
                "record.generation = new",
                "record.generation, record.settings_pending = new, True",
                "row.previous_generation = old",
                "AppInstall.objects.filter(pk=1).update(generation=g)",
                "AppInstall.objects.filter(pk=1).update(settings_pending=True)",
                "record.save(update_fields=['generation', 'updated'])",
                "record.save(update_fields=[*fields, 'previous_generation'])",
                "setattr(record, 'generation', g)",
        ):
            with self.subTest(snippet):
                self.assertTrue(scan_generation_writes(snippet), snippet)
        for snippet in ("x = record.generation", "tokens.switch_generation(record, g)",
                        "tokens.copy_generation(install, row)", "lease.generation += 1",
                        "Binding.objects.filter(pk=1).update(ended='x')"):
            with self.subTest(snippet):
                self.assertEqual(scan_generation_writes(snippet), [], snippet)


GENERATION_FIELDS = {"generation", "previous_generation", "settings_pending"}
# Where an install's generation may be written: the one writer, a new row's first draw, confirm_token's
# clearing of pending, and the in-memory copy of a row it wrote.
GENERATION_WRITERS = {("broker/tokens.py", "switch_generation"), ("broker/tokens.py", "confirm_token"),
                      ("broker/tokens.py", "copy_generation"), ("broker/models.py", "save")}
# Other models with a field called generation (screen leases): not a token.
OTHER_GENERATIONS = ("lease", "grant", "screen", "wall")


def scan_generation_writes(source, path="<snippet>"):
    tree = ast.parse(source)
    allowed = set()
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef) and (path, fn.name) in GENERATION_WRITERS:
            allowed |= {id(n) for n in ast.walk(fn)}
    found = []

    def token_attr(t):
        return isinstance(t, ast.Attribute) and t.attr in GENERATION_FIELDS and not (
            isinstance(t.value, ast.Name) and t.value.id.lower().startswith(OTHER_GENERATIONS))

    for node in ast.walk(tree):
        if id(node) in allowed:
            continue
        targets = []
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                targets += list(tgt.elts) if isinstance(tgt, ast.Tuple) else [tgt]
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            targets = [node.target]
        if any(token_attr(t) for t in targets):
            found.append(f"{path}:{node.lineno}: assigns a token generation")
        if not isinstance(node, ast.Call):
            continue
        name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        if name == "update" and any(k.arg in GENERATION_FIELDS for k in node.keywords) and \
                not any(o in ast.unparse(node.func).lower() for o in ("lease", "grant")):
            found.append(f"{path}:{node.lineno}: updates a token generation")
        if name == "save":
            for k in node.keywords:
                if k.arg == "update_fields" and any(isinstance(c, ast.Constant) and c.value in GENERATION_FIELDS
                                                    for c in ast.walk(k.value)):
                    found.append(f"{path}:{node.lineno}: saves a token generation")
        if name == "setattr" and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and \
                node.args[1].value in GENERATION_FIELDS:
            found.append(f"{path}:{node.lineno}: sets a token generation")
    return found


def _computed(value):
    return any(isinstance(n, (ast.BinOp, ast.Constant)) and not (isinstance(n, ast.Constant) and n.value is None)
               for n in ast.walk(value) if not isinstance(n, ast.Name))


KEY_LOOKUPS = {"key", "appliance_key", "key__in", "appliance_key__in"}


def _chain_kwargs(call):
    """Keyword names anywhere in a call chain like ``M.objects.filter(key=k).exclude(...).delete()``."""
    names, node = set(), call.func.value if isinstance(call.func, ast.Attribute) else None
    while isinstance(node, (ast.Call, ast.Attribute)):
        if isinstance(node, ast.Call):
            names |= {kw.arg for kw in node.keywords if kw.arg}
            node = node.func
        else:
            node = node.value
    return names


def scan_key_purges(source, path="<snippet>"):
    """Deletes scoped by an appliance KEY (reusable: a replacement may hold it) outside
    ``appliance_history.store.forget``, and ``store.forget`` calls that don't pass ``still=`` (the check,
    inside the purge fence, that the removal it was started for still holds)."""
    tree = ast.parse(source)
    inside_forget = set()
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef) and fn.name == "forget":
            inside_forget |= {id(n) for n in ast.walk(fn)}
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr == "delete" and _chain_kwargs(node) & KEY_LOOKUPS and id(node) not in inside_forget:
            found.append(f"{path}:{node.lineno}: a delete by appliance key")
        owner = node.func.value
        if node.func.attr == "forget" and isinstance(owner, ast.Name) and owner.id == "store" and \
                not any(kw.arg == "still" for kw in node.keywords):
            found.append(f"{path}:{node.lineno}: store.forget() without still=")
    return found


class KeyPurgeGuardTests(SimpleTestCase):
    """The class of bug: a purge that names the appliance by its reusable key acts on whoever holds the
    key when it runs, which may be a replacement. Only ``store.forget`` deletes by key, and only under its
    exclusive fence after ``still()`` confirmed the same removal (same pk, same confirmed generation)."""

    def test_no_code_deletes_by_appliance_key_outside_the_fenced_purge(self):
        found = []
        for base in ("appliances", "appliance_history"):
            for p in (ROOT / base).rglob("*.py"):
                rel = p.relative_to(ROOT).as_posix()
                if "/tests/" in f"/{rel}" or "/migrations/" in f"/{rel}" or p.name.startswith("test_"):
                    continue
                found += scan_key_purges(p.read_text(encoding="utf-8"), rel)
        self.assertEqual(found, [], "\n".join(found))

    def test_the_key_purge_guard_catches_each_form(self):
        for snippet in ("Series.objects.filter(appliance_key=k).delete()",
                        "Appliance.objects.filter(key=k).delete()",
                        "Event.objects.filter(appliance_key__in=ks).exclude(kind='x').delete()",
                        "store.forget(key)",
                        "store.forget(key, appliance_pk=pk)"):
            with self.subTest(snippet):
                self.assertTrue(scan_key_purges(snippet), snippet)

    def test_the_key_purge_guard_allows_the_fenced_forms(self):
        for snippet in ("def forget(k):\n    Series.objects.filter(appliance_key=k).delete()",
                        "Appliance.objects.filter(pk=pk).delete()",
                        "store.forget(key, still=still, appliance_pk=pk)",
                        "locked.delete()"):
            with self.subTest(snippet):
                self.assertEqual(scan_key_purges(snippet), [], snippet)


def _names_notfound(node):
    """Whether an ``except`` clause's type names the supervisor's ``NotFound`` (alone or in a tuple)."""
    types = node.elts if isinstance(node, ast.Tuple) else [node]
    return any((isinstance(t, ast.Attribute) and t.attr == "NotFound")
               or (isinstance(t, ast.Name) and t.id == "NotFound") for t in types)


def scan_absence(source, path="<snippet>"):
    """``except ...NotFound`` handlers that may treat any 404 as "the app is gone": they must ask
    ``app_gone`` (the explicit body naming the app) or only re-raise."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.ExceptHandler) or node.type is None or not _names_notfound(node.type):
            continue
        if isinstance(node.type, ast.Tuple):
            found.append(f"{path}:{node.lineno}: NotFound caught together with other errors")
            continue
        asks = any(isinstance(n, ast.Attribute) and n.attr == "app_gone" or
                   isinstance(n, ast.Name) and n.id == "app_gone" for n in ast.walk(node))
        only_raises = len(node.body) == 1 and isinstance(node.body[0], ast.Raise)
        if not (asks or only_raises):
            found.append(f"{path}:{node.lineno}: NotFound handled without app_gone()")
    return found


class AbsenceGuardTests(SimpleTestCase):
    """The class of bug: a 404 from a missing route or an older supervisor read as "the app is gone".
    Only the configured supervisor's explicit ``{"error": "app_not_found", "app": <id>}`` confirms it."""

    def test_every_notfound_handler_asks_app_gone(self):
        found = []
        for rel, p in _python_files():
            if "/tests/" in f"/{rel}" or p.name.startswith("test"):
                continue
            found += scan_absence(p.read_text(encoding="utf-8"), rel)
        self.assertEqual(found, [], "\n".join(found))

    def test_the_absence_guard_catches_each_form(self):
        for snippet in ("try:\n    f()\nexcept supervisor.NotFound:\n    return GONE",
                        "try:\n    f()\nexcept (supervisor.NotFound, supervisor.SupervisorDisabled):\n    return False",
                        "try:\n    f()\nexcept NotFound as e:\n    log(e)\n    confirm()"):
            with self.subTest(snippet):
                self.assertTrue(scan_absence(snippet), snippet)

    def test_the_absence_guard_allows_the_checked_forms(self):
        for snippet in ("try:\n    f()\nexcept supervisor.NotFound as e:\n    if e.app_gone(a):\n        x()",
                        "try:\n    f()\nexcept supervisor.NotFound:\n    raise OpError('not_found', 'x')"):
            with self.subTest(snippet):
                self.assertEqual(scan_absence(snippet), [], snippet)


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
