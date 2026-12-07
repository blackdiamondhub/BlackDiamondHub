"""The suite-wide lock-order check (``lockorder.SUITE``, ``hub.test_runner``) under the settings app CI
uses: ``BlackDiamondHub.settings_test`` (SQLite). There Django empties the database after every
``TransactionTestCase`` with ``DELETE FROM`` each table, which must not count as the next test taking
rows out of order (#543), while a real inversion still fails its own test.

Runs ``lockorder_cases`` in a child ``manage.py test`` (its own SQLite database, whatever this suite
runs on), so hub CI, which runs on Postgres, checks the SQLite flush too."""
import os
import re
import subprocess
import sys

from django.conf import settings
from django.test import SimpleTestCase

CASES = "appliances.tests.lockorder_cases"
VIOLATION = f"{CASES}.A3ViolationTests.test_appliance_then_install"


class SuiteCheckOnSqliteTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
        run = subprocess.run(
            [sys.executable, "manage.py", "test", CASES, "--settings=BlackDiamondHub.settings_test",
             "--testrunner=hub.test_runner.Runner", "--noinput", "-v", "2"],
            cwd=settings.BASE_DIR, env=env, capture_output=True, text=True, timeout=900)
        cls.output = run.stdout + run.stderr
        cls.failed = set(re.findall(r"^(?:FAIL|ERROR): \w+ \(([\w.]+)\)", cls.output, re.M))

    def test_the_cases_ran_under_sqlite_and_the_hub_runner(self):
        self.assertIn("Ran 6 tests", self.output, self.output[-4000:])
        self.assertIn("test_3_after_a_flush", self.output)  # which checks the vendor is sqlite

    def test_no_test_is_blamed_for_the_flush_before_it(self):
        self.assertEqual(self.failed - {VIOLATION}, set(), self.output[-8000:])

    def test_a_real_inversion_still_fails_its_own_test(self):
        self.assertIn(VIOLATION, self.failed, self.output[-8000:])
        block = self.output.split(f"({VIOLATION})", 2)[-1]
        self.assertIn("lock order", block)
        self.assertRegex(block, r"\['suite', 'appliances_appliance', 'broker_appinstall'\]")
