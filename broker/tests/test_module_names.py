"""No hub module defines a top-level name twice: a later ``def``/``class`` silently replaces the earlier
one, which a merge of two branches can do without a conflict (both added ``supervisor.within``)."""
import ast
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

SKIP = {"migrations", "node_modules", "site-packages", "static", "media"}


def _redefined(path):
    seen, twice = {}, []
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name in seen:
                twice.append(f"{path}:{node.lineno} {node.name} (first at line {seen[node.name]})")
            seen.setdefault(node.name, node.lineno)
    return twice


class TopLevelNamesTests(SimpleTestCase):
    def test_no_module_defines_a_top_level_function_or_class_twice(self):
        root = Path(settings.BASE_DIR)
        paths = [path for path in sorted(root.rglob("*.py"))
                 if not SKIP & set(path.relative_to(root).parts)
                 and not any(part.startswith(".") for part in path.relative_to(root).parts)]
        self.assertIn(root / "broker" / "supervisor.py", paths)
        self.assertEqual([hit for path in paths for hit in _redefined(path)], [])

    def test_it_catches_a_shadowed_definition(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.py"
            path.write_text("def within(deadline):\n    pass\n\n\ndef within(seconds):\n    pass\n")
            self.assertEqual(len(_redefined(path)), 1)