"""Selenium tests read a hub toast's text with tests.selenium_helpers.shown_toast (#520).

ui.js inserts a toast at opacity 0 and fades it in from the next animation frame.
WebDriver counts opacity 0 as hidden, so a test that gets hold of the toast element
and reads its ``.text`` before that frame gets ''. shown_toast waits until the toast
is on screen and reads it in the same step.

This check parses each test file (``ast``: comments and strings are never code) and
fails on a ``.text`` read of a toast element. A toast element is a WebElement found
with a selector containing ``bdh-toast`` (the toast, its text or button, or the
``.bdh-toasts`` stack, whose text is the toast's):

- ``find_element(By.X, sel)``, ``find_element(*LOCATOR)``;
- an expected condition on one element, ``EC.*_element_located((By.X, sel))``,
  ``element_to_be_clickable(...)``, through ``WebDriverWait(...).until(...)``;
- one item of ``find_elements(...)`` or of an ``*_all_elements_located`` wait
  (``[i]``, ``next(...)``, a ``for`` variable);
- any of these through a local name, a walrus, or a lambda passed to ``until``.

``sel`` is a string literal or a name bound to one, or to a ``(By.X, sel)`` tuple,
anywhere in the file. Not tracked: elements returned by ``execute_script``,
helpers in other files, and attributes or containers. Passing: ``get_attribute(...)``
(class, role, ...), counting toasts or checking there is none, ``textContent`` read
in JS, and plural reads that collect every toast's text
(``[e.text for e in find_elements(...)]``), which tests poll in a wait.
"""

import ast
from pathlib import Path

from django.test import SimpleTestCase

REPO = Path(__file__).resolve().parents[2]
SKIP = {"venv", ".venv", "node_modules", "staticfiles", "media", "build", "dist", ".git"}
TOAST = "bdh-toast"
# Allowed to read a toast's .text: it does so inside the wait for the toast to be shown.
ALLOWED = {"tests/selenium_helpers.py": {"shown_toast"}}

ONE, MANY = "one", "many"


def _name(func):
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


class _Scan:
    def __init__(self, tree):
        self.consts = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                sel = self.selector(node.value)
                if sel is not None:
                    self.consts[node.targets[0].id] = sel

    def selector(self, node):
        if isinstance(node, ast.Starred):
            node = node.value
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return self.consts.get(node.id)
        if isinstance(node, ast.Tuple) and len(node.elts) == 2:
            return self.selector(node.elts[1])
        return None

    def toast_args(self, call):
        args = list(call.args) + [k.value for k in call.keywords]
        return any(TOAST in (self.selector(a) or "") for a in args)

    def kind(self, node, env):
        """ONE for a toast element, MANY for a list of them, else None."""
        if isinstance(node, ast.Lambda):
            return self.kind(node.body, env)
        if isinstance(node, ast.Name):
            return env.get(node.id)
        if isinstance(node, ast.NamedExpr):
            return self.kind(node.value, env)
        if isinstance(node, ast.Subscript):
            many = self.kind(node.value, env) == MANY
            return ONE if many and not isinstance(node.slice, ast.Slice) else None
        if isinstance(node, (ast.ListComp, ast.GeneratorExp)):
            inner = dict(env)
            self.bind_comprehension(node, inner)
            return MANY if self.kind(node.elt, inner) == ONE else None
        if not isinstance(node, ast.Call):
            return None
        name = _name(node.func)
        if name == "find_element":
            return ONE if self.toast_args(node) else None
        if name == "find_elements":
            return MANY if self.toast_args(node) else None
        if name.endswith("_located") or name == "element_to_be_clickable":
            if not self.toast_args(node):
                return None
            return MANY if "all_elements" in name else ONE
        if name == "until" and node.args:
            return self.kind(node.args[0], env)
        if name == "next" and node.args:
            return ONE if self.kind(node.args[0], env) == MANY else None
        return None

    def bind_comprehension(self, comp, env):
        for gen in comp.generators:
            if isinstance(gen.target, ast.Name):
                env[gen.target.id] = ONE if self.kind(gen.iter, env) == MANY else None

    def reads(self, scope):
        """Toast .text reads in ``scope``'s own code (not nested functions), binding names in source order."""
        own, todo = [], list(ast.iter_child_nodes(scope))
        while todo:
            n = todo.pop()
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            own.append(n)
            todo.extend(ast.iter_child_nodes(n))
        own = sorted((n for n in own if hasattr(n, "lineno")), key=lambda n: (n.lineno, n.col_offset))
        env, found = {}, []
        for n in own:
            if isinstance(n, ast.Assign):
                k = self.kind(n.value, env)
                for t in n.targets:
                    if isinstance(t, ast.Name):
                        env[t.id] = k
            elif isinstance(n, ast.NamedExpr) and isinstance(n.target, ast.Name):
                env[n.target.id] = self.kind(n.value, env)
            elif isinstance(n, (ast.For, ast.AsyncFor)) and isinstance(n.target, ast.Name):
                env[n.target.id] = ONE if self.kind(n.iter, env) == MANY else None
            elif isinstance(n, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
                # A comprehension reads every toast into a collection: a plural read, not flagged.
                # Picking one out of it (next(...), [i]) is flagged where that happens, via kind().
                for gen in n.generators:
                    if isinstance(gen.target, ast.Name):
                        env[gen.target.id] = None
            elif (isinstance(n, ast.Attribute) and n.attr == "text" and isinstance(n.ctx, ast.Load)
                    and self.kind(n.value, env) == ONE):
                found.append(n)
        return found


def toast_text_reads(source, allowed=()):
    """Line numbers of unsafe toast .text reads in ``source``; functions named in ``allowed`` are skipped."""
    tree = ast.parse(source)
    scan = _Scan(tree)
    fns = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    skip = {id(inner) for fn in fns if fn.name in allowed for inner in ast.walk(fn)}
    scopes = [tree] + [fn for fn in fns if id(fn) not in skip]
    return sorted(n.lineno for scope in scopes for n in scan.reads(scope))


class ToastReadTests(SimpleTestCase):
    def test_tests_read_toasts_with_shown_toast(self):
        files = [p for p in REPO.rglob("*.py")
                 if "tests" in p.relative_to(REPO).parts[:-1] or p.name.startswith("test_")]
        files = [p for p in files if not set(p.relative_to(REPO).parts) & SKIP]
        self.assertGreater(len(files), 50, "the scan found almost no test files")
        bad = []
        for path in files:
            rel = path.relative_to(REPO).as_posix()
            bad += [f"{rel}:{line}" for line in toast_text_reads(path.read_text(encoding="utf-8"),
                                                                 ALLOWED.get(rel, ()))]
        self.assertEqual(
            bad, [],
            "A toast is at opacity 0 until its first frame and WebDriver reads hidden text as ''. "
            "Read it with tests.selenium_helpers.shown_toast(driver):\n  " + "\n  ".join(bad))

    def test_the_helper_is_the_only_allowed_read(self):
        # shown_toast reads .text of each toast inside its wait; it is allowed by name, and only there.
        src = (REPO / "tests" / "selenium_helpers.py").read_text(encoding="utf-8")
        self.assertEqual(toast_text_reads(src, ALLOWED["tests/selenium_helpers.py"]), [])
        self.assertEqual(len(toast_text_reads(src)), 1)

    def test_unsafe_reads_are_caught(self):
        for src in (
            # The read #520 failed on.
            "def t(self, b):\n"
            "    toast = WebDriverWait(b, 3).until(\n"
            "        lambda d: d.find_element(By.CSS_SELECTOR, '.bdh-toast'))\n"
            "    self.assertEqual(toast.text.strip(), 'x')\n",
            "b.find_element(By.CSS_SELECTOR, '.bdh-toast.tone-warning').text\n",
            "b.find_elements(By.CSS_SELECTOR, '.bdh-toast')[0].text\n",
            "b.find_elements(By.CSS_SELECTOR, '.bdh-toast')[-1].text\n",
            "WebDriverWait(b, 3).until(lambda d: d.find_elements(By.CSS_SELECTOR, '.bdh-toast'))[0].text\n",
            "TOAST = (By.CSS_SELECTOR, '.bdh-toast')\n"
            "def t(b):\n"
            "    return b.find_element(*TOAST).text\n",
            "SEL = '.bdh-toasts .bdh-toast-text'\n"
            "def t(b):\n"
            "    el = b.find_element(By.CSS_SELECTOR, SEL)\n"
            "    return el.text\n",
            "def t(b):\n"
            "    for el in b.find_elements(By.CLASS_NAME, 'bdh-toast'):\n"
            "        print(el.text)\n",
            "next(t for t in b.find_elements(By.CSS_SELECTOR, '.bdh-toast') if t).text\n",
            "WebDriverWait(b, 3).until(EC.visibility_of_element_located((By.CLASS_NAME, 'bdh-toast'))).text\n",
            "WebDriverWait(b, 3).until(EC.presence_of_all_elements_located((By.CSS_SELECTOR, '.bdh-toast')))[0].text\n",
            "if (t := b.find_element(By.CSS_SELECTOR, '.bdh-toast')):\n"
            "    print(t.text)\n",
        ):
            with self.subTest(src=src):
                self.assertEqual(len(toast_text_reads(src)), 1)

    def test_safe_reads_pass(self):
        for src in (
            "b.find_element(By.CSS_SELECTOR, '.bdh-toast').get_attribute('class')\n",
            "b.find_element(By.CSS_SELECTOR, '.bdh-toasts').get_attribute('role')\n",
            "# toast = b.find_element(By.CSS_SELECTOR, '.bdh-toast').text\n",
            "x = \"b.find_element(By.CSS_SELECTOR, '.bdh-toast').text\"\n",
            "self.assertFalse(b.find_elements(By.CSS_SELECTOR, '.bdh-toast.tone-warning'))\n",
            "len(b.find_elements(By.CSS_SELECTOR, '.bdh-toast'))\n",
            "b.execute_script(\"return document.querySelector('.bdh-toast').textContent\")\n",
            "b.find_element(By.CSS_SELECTOR, '.bdh-sheet').text\n",
            # Plural reads: every toast's text, polled by the caller's wait.
            "def toasts(self):\n"
            "    return [e.text for e in self.browser.find_elements(By.CSS_SELECTOR, '.bdh-toast-text')]\n",
            "self.wait(lambda d: any('Saved' in t for t in\n"
            "                        [e.text for e in d.find_elements(By.CSS_SELECTOR, '.bdh-toast-text')]))\n",
            "def t(b):\n"
            "    toast = b.find_element(By.CSS_SELECTOR, '.bdh-toast')\n"
            "    toast = shown_toast(b)\n"
            "    return toast['text']\n",
        ):
            with self.subTest(src=src):
                self.assertEqual(toast_text_reads(src), [])
