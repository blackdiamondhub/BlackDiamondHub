"""The Selenium CI shards run every Selenium test exactly once (#515).

CI runs ``manage.py test --tag=selenium <labels>`` with each shard's labels
from tests/selenium_shards.py. Here the same runner builds the unsharded
suite and each shard's suite from those exact labels, at this revision, so a
module that no shard names, or a label that also pulls in another module's
tests, fails here before it can be skipped or run twice in CI.
"""
from collections import Counter

from django.test import SimpleTestCase

from tests import selenium_shards

SHARDS = 3  # .github/workflows/tests.yml: jobs selenium-1..3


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
