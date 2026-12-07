"""e2e tests that call the supervisor directly use the hub's own timeout for that endpoint.

A rollback stops a crash-looping container and restores its data. The hub's
``supervisor.rollback`` allows START_TIMEOUT for it; a raw
``supervisor.request('POST', '/apps/<id>/rollback')`` in an e2e test got the
5 s default, timed out while the supervisor was still working, and failed the
caps-life suite at random. So any raw supervisor call in tests/e2e must pass
the same timeout as the hub's helper for that path.
"""
import ast
import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

ROOT = Path(settings.BASE_DIR)
E2E = ROOT / "tests" / "e2e"
SUPERVISOR = ROOT / "broker" / "supervisor.py"
CALL = re.compile(r"supervisor\.a?request\(\s*['\"](\w+)['\"]\s*,\s*f?['\"]([^'\"]+)['\"]([^)]*)\)")


def _norm(path):
    """'/apps/{STORE}/rollback' and f'/apps/{app_id}/rollback' -> '/apps/{}/rollback'."""
    return re.sub(r"\{[^}]*\}+", "{}", path).replace("{}}", "{}")


def hub_timeouts():
    """{(method, path): timeout name} for each request the hub's supervisor client makes itself."""
    out = {}
    tree = ast.parse(SUPERVISOR.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "request" and len(node.args) >= 2):
            continue
        method, path = node.args[0], node.args[1]
        if not isinstance(method, ast.Constant):
            continue
        text = ast.unparse(path).lstrip("f").strip("'\"")
        timeout = next((ast.unparse(k.value) for k in node.keywords if k.arg == "timeout"), "TIMEOUT")
        out[(method.value, _norm(text))] = timeout
    return out


def raw_calls(text):
    """(method, path, timeout name or 'TIMEOUT') for each raw supervisor call in ``text``."""
    found = []
    for m in CALL.finditer(text):
        t = re.search(r"timeout\s*=\s*(?:supervisor\.)?([\w.]+(?:\([^)]*)?)", m.group(3))
        found.append((m.group(1), _norm(m.group(2)), t.group(1) if t else "TIMEOUT"))
    return found


class E2ESupervisorTimeoutTest(SimpleTestCase):
    def test_raw_supervisor_calls_use_the_hubs_timeout(self):
        if not E2E.is_dir():
            self.skipTest("no tests/e2e in this checkout")
        hub = hub_timeouts()
        self.assertEqual(hub[("POST", "/apps/{}/rollback")], "START_TIMEOUT")
        bad = []
        for f in sorted(E2E.glob("*.py")):
            for method, path, timeout in raw_calls(f.read_text(encoding="utf-8")):
                want = hub.get((method, path))
                if method != "GET" and want is None:
                    bad.append(f"{f.name}: {method} {path} isn't a call the hub makes; use a broker.supervisor helper")
                elif want is not None and want != timeout:
                    bad.append(f"{f.name}: {method} {path} timeout={timeout}, the hub uses {want}")
        self.assertEqual(bad, [])

    def test_the_scan_sees_a_short_rollback(self):
        hub = hub_timeouts()
        short = "supervisor.request('POST', '/apps/{STORE}/rollback'); print('{{}}')"
        right = "supervisor.request('POST', '/apps/{STORE}/rollback', timeout=supervisor.START_TIMEOUT)"
        (m, p, t), = raw_calls(short)
        self.assertNotEqual(hub[(m, p)], t)
        (m, p, t), = raw_calls(right)
        self.assertEqual(hub[(m, p)], t)
