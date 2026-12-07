"""e2e tests that call the supervisor directly use the hub's own timeout for that endpoint.

A rollback stops a crash-looping container and restores its data. The hub's
``supervisor.rollback`` allows START_TIMEOUT for it; a raw
``supervisor.request('POST', '/apps/<id>/rollback')`` in an e2e test got the
5 s default, timed out while the supervisor was still working, and failed the
caps-life suite at random.

So every raw supervisor call in tests/e2e, in the test files themselves or in
the code they send to the hub as a string, must be one this scan can prove
right: its method and path are literals, together they name a request the
hub's client makes, and it passes the same timeout. Anything it can't prove
fails (fail closed): a variable method or path, ``**kwargs``, an alias of the
client or of ``request``, code mentioning ``supervisor`` and ``request(``
that doesn't parse, or a call in a shell script.
"""
import ast
import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

ROOT = Path(settings.BASE_DIR)
E2E = ROOT / "tests" / "e2e"
SUPERVISOR = ROOT / "broker" / "supervisor.py"
RAW = {"request", "arequest", "_request"}
HOLE = "__E2E_HOLE__"
MENTIONS = re.compile(r"supervisor[\s\S]*\b_?a?request\s*\(|\b_?a?request\s*\([\s\S]*supervisor")


def _text(node):
    """A string node's text: f-string holes become ``HOLE``; None when it isn't a string."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else HOLE for v in node.values)
    return None


def _path(node):
    """A literal path with every hole as ``{}``, or None when it can't be told."""
    text = _text(node)
    if text is None:
        return None
    return re.sub(r"\{[^}]*\}", "{}", text.replace(HOLE, "{}"))


def _timeout(node):
    """``START_TIMEOUT`` for ``supervisor.START_TIMEOUT`` or ``START_TIMEOUT``; None for anything else."""
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "supervisor":
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def _args(call):
    """``(method node, path node, keywords)`` of a client ``request`` call, or None (``*args``/``**kw``)."""
    if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
        return None
    kw = {k.arg: k.value for k in call.keywords}
    pos = list(call.args) + [None] * 2
    method = pos[0] if call.args else kw.get("method")
    path = pos[1] if len(call.args) > 1 else kw.get("path")
    return method, path, kw


MODE = "MODE"  # a request whose timeout the hub picks per call (by mode, or the caller's argument)


def hub_timeouts():
    """{(method, path): timeout name} for each request the hub's supervisor client makes itself.

    ``MODE`` when the timeout depends on how the hub makes the call: a conditional
    (``START_TIMEOUT if mode == REBUILD else TIMEOUT`` for PUT /apps/{id}), a caller's
    argument, or different timeouts at different call sites. A raw call can't show which
    case it is, so those are refused."""
    seen = {}
    for node in ast.walk(ast.parse(SUPERVISOR.read_text(encoding="utf-8"))):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "request"):
            continue
        parts = _args(node)
        if parts is None:
            continue
        method, path, kw = parts
        if isinstance(method, ast.Constant) and _path(path) is not None:
            name = _timeout(kw["timeout"]) if "timeout" in kw else "TIMEOUT"
            if name is None or not re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
                name = MODE
            seen.setdefault((method.value, _path(path)), set()).add(name)
    return {key: names.pop() if len(names) == 1 else MODE for key, names in seen.items()}


def _is_raw(func):
    """True for ``supervisor.request`` (or ``broker.supervisor.request``, ``.arequest``, ``._request``)."""
    if not (isinstance(func, ast.Attribute) and func.attr in RAW):
        return False
    owner = func.value
    return (isinstance(owner, ast.Name) and owner.id == "supervisor") or \
        (isinstance(owner, ast.Attribute) and owner.attr == "supervisor")


def check_code(code, hub, where):
    """Problems in Python source ``code`` (a file, or code held in a string)."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        if MENTIONS.search(code):
            return [f"{where}: code naming supervisor and request( that doesn't parse; can't be checked"]
        return []
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("supervisor"):
            bad.append(f"{where}: imports from the supervisor client ({ast.unparse(node)}); call supervisor.<helper>")
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name.endswith("supervisor") and alias.asname not in (None, "supervisor"):
                    bad.append(f"{where}: the supervisor client is aliased ({ast.unparse(node)})")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr" \
                and node.args and isinstance(node.args[0], ast.Name) and node.args[0].id == "supervisor":
            bad.append(f"{where}: getattr on the supervisor client ({ast.unparse(node)})")
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None \
                and isinstance(node.value, ast.Attribute) and _is_raw(node.value):
            bad.append(f"{where}: the raw supervisor client is held in a name ({ast.unparse(node)})")
        elif isinstance(node, ast.Call) and _is_raw(node.func):
            bad += _check_call(node, hub, where)
    return bad


def _check_call(call, hub, where):
    shown = ast.unparse(call)
    parts = _args(call)
    if parts is None:
        return [f"{where}: {shown}: *args/**kwargs can't be checked"]
    method, path, kw = parts
    if not (isinstance(method, ast.Constant) and isinstance(method.value, str)):
        return [f"{where}: {shown}: the method isn't a literal"]
    norm = _path(path)
    if norm is None:
        return [f"{where}: {shown}: the path isn't a literal"]
    want = hub.get((method.value, norm))
    if want is None:
        return [f"{where}: {shown}: {method.value} {norm} isn't a request the hub makes; use a supervisor helper"]
    if want == MODE:
        return [f"{where}: {shown}: the hub's timeout for {method.value} {norm} depends on the mode "
                "(e.g. a rebuild waits START_TIMEOUT, an install TIMEOUT), which a raw call can't show; "
                "use the supervisor helper"]
    got = _timeout(kw["timeout"]) if "timeout" in kw else "TIMEOUT"
    if got != want:
        return [f"{where}: {shown}: timeout {got or ast.unparse(kw['timeout'])}, the hub uses {want}"]
    return []


def check_file(source, hub, where):
    """Problems in an e2e Python file: its own code, and every string in it that holds code."""
    bad = check_code(source, hub, where)
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return bad
    parts = {id(v) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for v in n.values}
    for node in ast.walk(tree):
        if id(node) in parts:
            continue  # a piece of an f-string: checked as the whole string
        if isinstance(node, ast.JoinedStr) or (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            text = _text(node)
            if text and "supervisor" in text:
                bad += check_code(text, hub, f"{where}:{node.lineno} (string)")
    return bad


def problems(hub=None):
    hub = hub_timeouts() if hub is None else hub
    bad = []
    for f in sorted(E2E.rglob("*")):
        if f.suffix == ".py":
            bad += check_file(f.read_text(encoding="utf-8"), hub, str(f.relative_to(E2E)))
        elif f.suffix == ".sh" and MENTIONS.search(f.read_text(encoding="utf-8")):
            bad.append(f"{f.relative_to(E2E)}: a raw supervisor call in a shell script can't be checked")
    return bad


class E2ESupervisorTimeoutTest(SimpleTestCase):
    def test_raw_supervisor_calls_use_the_hubs_timeout(self):
        if not E2E.is_dir():
            self.skipTest("no tests/e2e in this checkout")
        self.assertEqual(problems(), [])

    def test_the_scan_sees_the_hubs_rollback(self):
        self.assertEqual(hub_timeouts()[("POST", "/apps/{}/rollback")], "START_TIMEOUT")

    def test_mode_dependent_timeouts_are_marked(self):
        # PUT /apps/{id} waits START_TIMEOUT for a rebuild and TIMEOUT for an install.
        self.assertEqual(hub_timeouts()[("PUT", "/apps/{}")], MODE)

    def test_the_rollback_call_is_seen_and_proved(self):
        # Not vacuous: the one raw call in tests/e2e today is found (in a string) and passes.
        source = (E2E / "capabilities_lifecycle_test.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        seen = [n for n in ast.walk(tree) if isinstance(n, ast.JoinedStr)
                and "supervisor.request(" in (_text(n) or "")]
        self.assertEqual(len(seen), 1)
        self.assertEqual(check_file(source, hub_timeouts(), "lifecycle"), [])


class NegativeControls(SimpleTestCase):
    """Each way of writing a raw call the scan can't prove right fails it."""

    def wrap(self, call):
        """``call`` as an e2e test sends it: code in an f-string given to django()."""
        return f'STORE = "e2e_store"\ndjango(f"from broker import supervisor; {call}; print(\'{{{{}}}}\')")\n'

    def assert_fails(self, call, why):
        for source in (self.wrap(call), f"from broker import supervisor\npath = 'x'\nm = 'POST'\n{call}\n"):
            with self.subTest(call=call, form=source[:20]):
                bad = check_file(source, hub_timeouts(), "case")
                self.assertTrue(bad, f"not caught: {call}")
                self.assertIn(why, " ".join(bad))

    def test_right_call_passes(self):
        for call in ("supervisor.request('POST', '/apps/{STORE}/rollback', timeout=supervisor.START_TIMEOUT)",
                     "supervisor.request(method='POST', path='/apps/{STORE}/rollback', "
                     "timeout=supervisor.START_TIMEOUT)"):
            with self.subTest(call=call):
                self.assertEqual(check_file(self.wrap(call), hub_timeouts(), "case"), [])

    def test_default_timeout(self):
        self.assert_fails("supervisor.request('POST', '/apps/{STORE}/rollback')", "the hub uses START_TIMEOUT")

    def test_short_timeout(self):
        self.assert_fails("supervisor.request('POST', '/apps/{STORE}/rollback', timeout=5)",
                          "the hub uses START_TIMEOUT")

    def test_variable_path(self):
        self.assert_fails("supervisor.request('POST', path)", "the path isn't a literal")

    def test_variable_method(self):
        self.assert_fails("supervisor.request(m, '/apps/{STORE}/rollback', timeout=supervisor.START_TIMEOUT)",
                          "the method isn't a literal")

    def test_keyword_method_and_path(self):
        self.assert_fails("supervisor.request(method='POST', path='/apps/{STORE}/rollback')",
                          "the hub uses START_TIMEOUT")
        self.assert_fails("supervisor.request(method=m, path=path, timeout=supervisor.START_TIMEOUT)",
                          "the method isn't a literal")
        self.assert_fails("supervisor.request(method='POST', path=path, timeout=supervisor.START_TIMEOUT)",
                          "the path isn't a literal")

    def test_splat(self):
        self.assert_fails("supervisor.request(**{'method': 'POST'})", "can't be checked")
        self.assert_fails("supervisor.request(*('POST', path))", "can't be checked")

    def test_raw_call_whose_timeout_depends_on_the_mode(self):
        # A raw rebuild with no timeout (5 s; the hub waits START_TIMEOUT), and with either timeout:
        # the guard can't see the mode, so every raw PUT /apps/{id} is refused.
        for timeout in ("", ", timeout=supervisor.TIMEOUT", ", timeout=supervisor.START_TIMEOUT"):
            self.assert_fails(f"supervisor.request('PUT', '/apps/{{STORE}}', json=body{timeout})",
                              "depends on the mode")

    def test_a_call_the_hub_never_makes(self):
        self.assert_fails("supervisor.request('DELETE', '/apps/{STORE}/everything', timeout=supervisor.TIMEOUT)",
                          "isn't a request the hub makes")
        self.assert_fails("supervisor.arequest('POST', '/apps/{STORE}/rollback')", "the hub uses START_TIMEOUT")

    def test_aliases(self):
        for code, why in (("from broker.supervisor import request", "imports from the supervisor client"),
                          ("from broker import supervisor as sup", "aliased"),
                          ("r = supervisor.request", "held in a name"),
                          ("getattr(supervisor, 'request')('POST', path)", "getattr")):
            with self.subTest(code=code):
                bad = check_file(f"from broker import supervisor\n{code}\n", hub_timeouts(), "case")
                self.assertIn(why, " ".join(bad))

    def test_code_that_cant_be_parsed(self):
        source = 'django("from broker import supervisor; supervisor.request(\'POST\', \'/apps/x/rollback\'")\n'
        self.assertIn("doesn't parse", " ".join(check_file(source, hub_timeouts(), "case")))

    def test_unrelated_strings_pass(self):
        source = ('poll("supervisor back on 2.0.0", lambda: True, 120)\n'
                  'msg = "the supervisor took too long"\n'
                  'import urllib.request\nurllib.request.urlopen("http://x", timeout=5)\n')
        self.assertEqual(check_file(source, hub_timeouts(), "case"), [])
