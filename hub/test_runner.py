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
        _loopback_esphome_only()

    def build_suite(self, *args, **kwargs):
        from appliances.tests import lockorder

        suite = super().build_suite(*args, **kwargs)
        for test in iter_test_cases(suite):
            test.addCleanup(lockorder.check, test)
        return suite


def _loopback_esphome_only():
    """Plan §6.2: under test, the hub's ESPHome client may only reach this machine (the in-process
    fake). Anything else raises before a socket is opened, so no test can reach a real device."""
    import ipaddress

    from appliances import worker

    real = worker._default_client_factory

    def guarded(host, port, noise_psk):
        try:
            ok = ipaddress.ip_address(str(host).strip("[]")).is_loopback
        except ValueError:
            ok = str(host).lower() == "localhost"
        if not ok:
            raise RuntimeError(f"tests may not open an ESPHome link to {host}:{port} (loopback only)")
        return real(host, port, noise_psk)

    worker._default_client_factory = guarded
