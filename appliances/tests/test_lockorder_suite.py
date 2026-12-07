"""The suite-wide lock-order check (``lockorder.SUITE``, ``hub.test_runner``) under the settings app CI
uses: ``BlackDiamondHub.settings_test`` (SQLite). There Django empties the database after every
``TransactionTestCase`` with ``DELETE FROM`` each table, which must not count as a test taking rows out
of order (#543), while real inversions (against existing rows, from another thread during a flush,
after a flush that raised, in a handler the flush command runs) still fail their own test.

Runs ``lockorder_cases`` in child ``manage.py test`` processes (their own SQLite database, whatever this
suite runs on), so hub CI, which runs on Postgres, checks SQLite too. The control run records the flush
again (``BDH_LOCKORDER_RECORD_SQLITE_FLUSH=1``) to show the cases do catch #543."""
import os
import re
import subprocess
import sys

from django.conf import settings
from django.test import SimpleTestCase

CASES = "appliances.tests.lockorder_cases"
FLUSH = f"{CASES}.B1OutOfOrderFlushTests.test_an_out_of_order_flush_is_not_recorded"
INVERSIONS = {
    f"{CASES}.C1InversionTests.test_appliance_then_install": '"name"',
    f"{CASES}.C2WorkerDuringFlushTests.test_worker_inverts_during_a_flush": '"headline"',
    f"{CASES}.C3FailedFlushTests.test_inversion_after_a_failed_flush": '"verdict"',
    f"{CASES}.C4AfterFlushCallbackTests.test_post_migrate_handler_inverts": '"type"',
}
TESTS = 10


def run_cases(**env):
    env = {**{k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}, **env}
    run = subprocess.run(
        [sys.executable, "manage.py", "test", CASES, "--settings=BlackDiamondHub.settings_test",
         "--testrunner=hub.test_runner.Runner", "--noinput", "-v", "2"],
        cwd=settings.BASE_DIR, env=env, capture_output=True, text=True, timeout=900)
    out = run.stdout + run.stderr
    failed = set(re.findall(r"^FAIL: \w+ \(([\w.]+)\)", out, re.M))
    errored = set(re.findall(r"^ERROR: \w+ \(([\w.]+)\)", out, re.M))
    return out, failed, errored


def block(out, test_id):
    """The report of one failed test."""
    start = out.index(f"FAIL: {test_id.rsplit('.', 1)[1]} ({test_id})")
    end = re.compile(r"^(={20,}|-{20,}\nRan )", re.M).search(out, start + 1)
    return out[start:end.start() if end else None]


class SuiteCheckOnSqliteTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.out, cls.failed, cls.errored = run_cases()
        cls.control, cls.control_failed, cls.control_errored = run_cases(BDH_LOCKORDER_RECORD_SQLITE_FLUSH="1")

    def test_every_case_ran_without_errors(self):
        for out, errored in ((self.out, self.errored), (self.control, self.control_errored)):
            self.assertIn(f"Ran {TESTS} tests", out, out[-4000:])
            self.assertEqual(errored, set(), out[-8000:])  # incl. the recorder on SQLite's cursor

    def test_no_test_is_blamed_for_a_flush(self):
        self.assertEqual(self.failed, set(INVERSIONS), self.out[-8000:])

    def test_real_inversions_still_fail_their_own_test(self):
        for test_id, field in INVERSIONS.items():
            with self.subTest(test_id.rsplit(".", 2)[1]):
                report = block(self.out, test_id)
                self.assertIn("['suite', 'appliances_appliance', 'broker_appinstall']", report)
                self.assertIn(f'UPDATE "appliances_appliance" SET {field}', report)
                self.assertNotIn("DELETE FROM", report)

    def test_the_control_records_the_flush_and_fails(self):
        """With the flush recorded again, the fixed-order flush fails with its DELETEs: so the cases
        catch #543 by themselves, not by way of some other failure."""
        self.assertIn(FLUSH, self.control_failed, self.control[-8000:])
        report = block(self.control, FLUSH)
        self.assertIn("['suite', 'appliances_binding', 'appliances_appliance', 'broker_appinstall']", report)
        self.assertIn('appliances_binding: DELETE FROM "appliances_binding"', report)
        self.assertTrue(set(INVERSIONS) <= self.control_failed)
