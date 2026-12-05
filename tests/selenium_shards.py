"""Split the Selenium suite into CI shards by test module (issue #515).

    python -m tests.selenium_shards --shard 2 --of 3          # the module labels for shard 2
    python -m tests.selenium_shards --shard 2 --of 3 --ids    # the test ids those labels select
    python -m tests.selenium_shards --ids                     # the whole selenium suite

CI runs ``manage.py test --tag=selenium <labels>`` once per shard. Modules are
found the way that command finds them (the project's test runner with the
``selenium`` tag), so a new Selenium module lands in a shard without anyone
listing it. They are spread with a fixed greedy split (heaviest first, onto
the lightest shard; ties by name) using the per-module seconds in
selenium_weights.py; an unlisted module counts as DEFAULT_WEIGHT.

tests/test_selenium_shards.py checks that the shards' labels select every
Selenium test exactly once.
"""
import argparse
import contextlib
import os
import sys

DEFAULT_WEIGHT = 30
DUMMY_DB = "django.db.backends.dummy"
TAG = "selenium"


def _setup():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "BlackDiamondHub.settings")
    import django
    from django.apps import apps
    if apps.ready:
        return
    # Load the settings as `manage.py test` does: settings.py switches on
    # argv[1] == "test" (the same database aliases, so the same routers load).
    argv = sys.argv
    sys.argv = [argv[0], "test"]
    try:
        from django.conf import settings
        # Listing tests never needs a database. Whatever the environment or
        # .env says (DB_POOL=1, a live DB_HOST), every alias gets Django's
        # dummy backend, which raises on any use instead of connecting.
        settings.DATABASES = {alias: {"ENGINE": DUMMY_DB} for alias in settings.DATABASES}
        django.setup()
    finally:
        sys.argv = argv


def suite_ids(labels=()):
    """The ids of the tests ``manage.py test --tag=selenium <labels>`` runs."""
    _setup()
    from django.conf import settings
    from django.test.utils import get_runner, iter_test_cases

    runner = get_runner(settings)(tags=[TAG], verbosity=0)
    ids = [test.id() for test in iter_test_cases(runner.build_suite(list(labels)))]
    broken = [i for i in ids if i.startswith("unittest.loader.")]
    if broken:
        raise RuntimeError(f"test modules failed to import: {broken}")
    return ids


def module_of(test_id):
    """``hub.tests.test_x.SomeTest.test_y`` -> ``hub.tests.test_x``."""
    return test_id.rsplit(".", 2)[0]


def modules():
    return sorted({module_of(i) for i in suite_ids()})


def weights():
    from tests.selenium_weights import WEIGHTS
    return dict(WEIGHTS)


def assign(mods, of, known=None):
    """{shard number (1-based): [module, ...]} for the modules ``mods``."""
    known = weights() if known is None else known
    order = sorted(mods, key=lambda m: (-known.get(m, DEFAULT_WEIGHT), m))
    load = [0.0] * of
    shards = {n: [] for n in range(1, of + 1)}
    for m in order:
        n = min(range(of), key=lambda i: (load[i], i))
        load[n] += known.get(m, DEFAULT_WEIGHT)
        shards[n + 1].append(m)
    return {n: sorted(ms) for n, ms in shards.items()}


def shard_labels(shard, of):
    if not 1 <= shard <= of:
        raise ValueError(f"shard {shard} is not in 1..{of}")
    labels = assign(modules(), of)[shard]
    if not labels:
        # manage.py test with no labels would run the whole suite.
        raise RuntimeError(f"shard {shard} of {of} has no modules; use fewer shards")
    return labels


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--shard", type=int)
    p.add_argument("--of", type=int)
    p.add_argument("--ids", action="store_true", help="print test ids instead of module labels")
    p.add_argument("--summary", action="store_true", help="print a Markdown summary of the shard")
    a = p.parse_args(argv)
    if (a.shard is None) != (a.of is None):
        p.error("--shard and --of go together")
    # Test modules may print when imported; keep stdout for the result only.
    with contextlib.redirect_stdout(sys.stderr):
        labels = shard_labels(a.shard, a.of) if a.shard else []
        ids = suite_ids(labels) if (a.summary or a.ids) else []
    if a.summary:
        known = weights()
        print(f"### Selenium shard {a.shard}/{a.of}: {len(labels)} modules, {len(ids)} tests\n")
        print("| module | weight (s) |\n|---|---|")
        for m in labels:
            w = known.get(m)
            print(f"| `{m}` | {w:g} |" if w is not None else f"| `{m}` | {DEFAULT_WEIGHT} (not in selenium_weights.py) |")
        return 0
    print("\n".join(ids) if a.ids else " ".join(labels))
    return 0


if __name__ == "__main__":
    sys.exit(main())
