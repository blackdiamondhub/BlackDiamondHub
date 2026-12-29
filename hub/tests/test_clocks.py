"""The night/noon test hook (hub/tests/clocks.py) stays cheap and stable however often the suite is discovered.

The selenium shard checks discover the whole suite about a dozen times in one process. A hook that left its
pinned classes in the module made each pass wrap the last pass's classes again, so discovery doubled every
time and CI's unit job hung (#602).
"""
import os
import re
import time
import unittest
from importlib import import_module

from django.conf import settings
from django.test import SimpleTestCase

from hub.tests import clocks

HOOK = re.compile(r"^load_tests = clocks\.night_and_noon\r?$", re.M)
SKIP = {"node_modules", "site-packages", "static", "staticfiles", "media"}
PASSES = 5


def hooked_modules():
    """Every test module that uses the hook, found in the source so a new one is covered without listing it."""
    base = str(settings.BASE_DIR)
    found = []
    for root, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in SKIP and not d.startswith((".", "_")))
        for name in files:
            if name.startswith("test") and name.endswith(".py"):
                path = os.path.join(root, name)
                with open(path, encoding="utf-8", errors="ignore") as fh:
                    if HOOK.search(fh.read()):
                        rel = os.path.relpath(path, base)[:-3]
                        found.append(rel.replace(os.sep, "."))
    return sorted(found)


def ids(module):
    return [t.id() for t in clocks._cases(unittest.defaultTestLoader.loadTestsFromModule(module))]


class NightAndNoonDiscoveryTests(SimpleTestCase):
    def test_the_speaker_modules_use_the_hook(self):
        for name in ("hub_settings.test_speakers", "hub_settings.test_speech", "hub_settings.test_speaker_order",
                     "hub.tests.test_screen_speakers", "broker.tests.test_screen_speaker_rpc"):
            self.assertIn(name, hooked_modules())

    def test_discovering_again_finds_the_same_tests(self):
        for name in hooked_modules():
            with self.subTest(name):
                module = import_module(name)
                before = set(vars(module))
                first = ids(module)
                started = time.monotonic()
                for _ in range(PASSES):
                    self.assertEqual(ids(module), first, "discovery changed on a later pass")
                self.assertLess(time.monotonic() - started, 5, f"{PASSES} discoveries took too long")
                self.assertEqual(set(vars(module)) - before, set(), "the hook added names to the module")

    def test_each_test_runs_once_at_night_and_once_at_noon(self):
        for name in hooked_modules():
            with self.subTest(name):
                found = ids(import_module(name))
                self.assertTrue(found)
                plain = {}
                for test_id in found:
                    module_class, method = test_id.rsplit(".", 1)
                    cls = module_class.rsplit(".", 1)[1]
                    label = next((lbl for lbl in clocks.TIMES if cls.endswith("_" + lbl)), None)
                    self.assertIsNotNone(label, f"{test_id} isn't pinned")
                    base = cls[:-len(label) - 1]
                    self.assertFalse(any(base.endswith("_" + lbl) for lbl in clocks.TIMES), f"{test_id} pinned twice")
                    plain.setdefault((base, method), []).append(label)
                self.assertEqual({k: sorted(v) for k, v in plain.items() if sorted(v) != sorted(clocks.TIMES)}, {})

    def test_a_pinned_class_is_not_pinned_again(self):
        class Probe(unittest.TestCase):
            def test_x(self):
                pass

        night = clocks.at(Probe, "at_night")
        suite = clocks.night_and_noon(None, unittest.TestSuite([night("test_x")]), None)
        self.assertEqual([type(t) for t in clocks._cases(suite)], [night])
