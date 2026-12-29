"""The Selenium CI shards run every Selenium test exactly once (#515).

CI runs ``manage.py test --tag=selenium <labels>`` with each shard's labels
from tests/selenium_shards.py. Here the same runner builds the unsharded
suite and each shard's suite from those exact labels, at this revision, so a
module that no shard names, or a label that also pulls in another module's
tests, fails here before it can be skipped or run twice in CI.
"""
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

from tests import selenium_shards

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "tests.yml"
SHARD_JOB = re.compile(r"^  (selenium-(\d+)):\n    uses: \./\.github/workflows/selenium-shard\.yml\n"
                       r"    with: \{shard: (\d+), of: (\d+)\}$", re.M)


def ci_shards():
    """The selenium shard jobs in tests.yml: [(job, number in its name, shard, of), ...]."""
    return [(job, int(k), int(s), int(o)) for job, k, s, o in SHARD_JOB.findall(WORKFLOW.read_text(encoding="utf-8"))]


# The shard count CI uses (every shard job's `of`), so these checks follow tests.yml.
SHARDS = max((o for *_, o in ci_shards()), default=0)


class CiShardJobsTest(SimpleTestCase):
    """tests.yml has one job per shard, selenium-1..N, each with of: N, and the
    required selenium-tests job waits for and checks every one of them."""

    def test_one_job_per_shard(self):
        jobs = ci_shards()
        self.assertGreater(SHARDS, 0, "no selenium shard jobs found in tests.yml")
        self.assertEqual([(k, s, o) for _, k, s, o in jobs], [(n, n, SHARDS) for n in range(1, SHARDS + 1)])

    def test_the_required_job_waits_for_every_shard(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        block = re.split(r"\n  (?=[\w-]+:\n)", text.split("\n  selenium-tests:\n", 1)[1], 1)[0]
        needs = re.search(r"^    needs: \[(.*)\]$", block, re.M).group(1)
        names = [job for job, *_ in ci_shards()]
        self.assertEqual([n.strip() for n in needs.split(",")], names)
        for name in names:
            self.assertIn("${{ needs.%s.result }}" % name, block, f"selenium-tests never checks {name}")


class SeleniumShardsTest(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.baseline = selenium_shards.suite_ids()
        cls.labels = {n: selenium_shards.shard_labels(n, SHARDS) for n in range(1, SHARDS + 1)}
        cls.ids = {n: selenium_shards.suite_ids(labels) for n, labels in cls.labels.items()}

    def test_there_is_a_selenium_suite(self):
        self.assertGreater(len(self.baseline), 0)
        self.assertEqual(len(self.baseline), len(set(self.baseline)), "a test is collected twice")

    def test_every_shard_runs_something(self):
        for n, ids in self.ids.items():
            self.assertTrue(self.labels[n], f"shard {n} has no labels (would run the whole suite)")
            self.assertTrue(ids, f"shard {n} selects no tests")

    def test_shards_do_not_overlap(self):
        counts = Counter(i for ids in self.ids.values() for i in ids)
        self.assertEqual({i: c for i, c in counts.items() if c > 1}, {}, "run by more than one shard")

    def test_shards_together_are_the_whole_suite(self):
        union = set().union(*self.ids.values())
        self.assertEqual(sorted(set(self.baseline) - union), [], "run by no shard")
        self.assertEqual(sorted(union - set(self.baseline)), [], "run by a shard but not the full suite")
        self.assertEqual(sum(len(ids) for ids in self.ids.values()), len(self.baseline))

    def test_the_split_is_deterministic(self):
        mods = selenium_shards.modules()
        first = selenium_shards.assign(mods, SHARDS)
        self.assertEqual(selenium_shards.assign(list(reversed(mods)), SHARDS), first)
        self.assertEqual({n: selenium_shards.shard_labels(n, SHARDS) for n in first}, self.labels)

    def test_a_new_module_is_assigned(self):
        mods = selenium_shards.modules() + ["zz_new.tests.test_new_selenium"]
        shards = selenium_shards.assign(mods, SHARDS)
        self.assertEqual(sum(m == "zz_new.tests.test_new_selenium" for ms in shards.values() for m in ms), 1)

    def test_an_empty_shard_is_refused(self):
        with self.assertRaises(RuntimeError):
            selenium_shards.shard_labels(len(selenium_shards.modules()) + 1,
                                         len(selenium_shards.modules()) + 1)


# Run in a fresh interpreter, as CI's "Pick the shard's test modules" step does.
PROBE = """
import json
import time
from django.core.exceptions import ImproperlyConfigured
from tests import selenium_shards
ids = selenium_shards.suite_ids()
# Discovery again, as the shard checks do, and the modules using the night/noon hook without the tag filter.
from django.conf import settings
from django.test.utils import get_runner, iter_test_cases
from hub.tests.test_clocks import hooked_modules
started = time.monotonic()
again = [selenium_shards.suite_ids() == ids for _ in range(3)]
hooked = [len(list(iter_test_cases(get_runner(settings)(verbosity=0).build_suite(hooked_modules())))) for _ in range(3)]
rediscover_secs = time.monotonic() - started
from django.db import connections
try:
    connections["default"].cursor()
    refused = False
except ImproperlyConfigured:
    refused = True
print(json.dumps({
    "ids": ids,
    "again": again,
    "hooked": hooked,
    "rediscover_secs": rediscover_secs,
    "engines": sorted({db["ENGINE"] for db in settings.DATABASES.values()}),
    "open": [a for a in connections if connections[a].connection is not None],
    "refused": refused,
}))
"""


class StandaloneDiscoveryTest(SimpleTestCase):
    """Listing the shards outside the test runner never reaches a database,
    even with production-shaped settings: a pool switched on and a live host."""

    def run_standalone(self, *args):
        env = dict(os.environ,
                   DJANGO_SETTINGS_MODULE="BlackDiamondHub.settings",
                   DB_POOL="1", DB_HOST="live-db.invalid", DB_NAME="bdh", DB_USER="bdh",
                   DB_PASSWORD="not-a-secret", HISTORY_DB_NAME="bdh_history",
                   HISTORY_DB_HOST="live-history.invalid")
        env.pop("DATABASE_URL", None)
        return subprocess.run([sys.executable, *args], cwd=settings.BASE_DIR, env=env,
                              capture_output=True, text=True, timeout=60)

    def test_discovery_uses_no_database(self):
        done = self.run_standalone("-c", PROBE)
        self.assertEqual(done.returncode, 0, done.stderr[-3000:])
        self.assertNotIn("error connecting", done.stderr)
        out = done.stdout.strip().splitlines()
        self.assertEqual(len(out), 1, f"discovery printed to stdout: {out[:-1]}")
        found = json.loads(out[0])
        self.assertEqual(found["engines"], [selenium_shards.DUMMY_DB])
        self.assertEqual(found["open"], [])
        self.assertTrue(found["refused"], "a database query would have run")
        self.assertEqual(found["ids"], selenium_shards.suite_ids())
        # Rediscovery is stable and cheap, including the modules with the night/noon hook (#602 hung CI here).
        self.assertEqual(found["again"], [True] * 3)
        self.assertGreater(found["hooked"][0], 0)
        self.assertEqual(found["hooked"], [found["hooked"][0]] * 3, "discovering the hooked modules again grew")
        self.assertLess(found["rediscover_secs"], 30)

    def test_the_ci_command_gives_the_same_labels(self):
        done = self.run_standalone("-m", "tests.selenium_shards", "--shard", "1", "--of", str(SHARDS))
        self.assertEqual(done.returncode, 0, done.stderr[-3000:])
        self.assertEqual(done.stdout.split(), selenium_shards.shard_labels(1, SHARDS))