"""The hub's test runner: Django's, plus the suite-wide lock-order check (``appliances.tests.lockorder``).

Every test fails if a transaction it ran took install, appliance, binding, mapping, incident or
delivery rows out of the one order, so a new path that inverts it is caught by whichever test runs it."""
from django.test.runner import DiscoverRunner
from django.test.utils import iter_test_cases


class Runner(DiscoverRunner):
    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        from appliances.tests import lockorder

        lockorder.install()

    def build_suite(self, *args, **kwargs):
        from appliances.tests import lockorder

        suite = super().build_suite(*args, **kwargs)
        for test in iter_test_cases(suite):
            test.addCleanup(lockorder.check, test)
        return suite
