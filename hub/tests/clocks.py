"""Pin the hub's clock in tests, and run whole test modules at night and at noon.

Speaker results depend on the time of day (quiet hours, the display's Dark overnight, play()'s night rule), and
every one of those reads ``django.utils.timezone.now``. A test that forgets to pin it passes by day and fails
when CI runs at night. ``load_tests = clocks.night_and_noon`` in a module runs every test class in it twice,
with the clock at 23:30 and at 12:00 (hub time; UTC in tests), so such a test fails on every run instead.
A test that needs a particular time pins it itself with :func:`frozen_at`.
"""
import time as _time
import unittest
from datetime import datetime, time, timedelta, timezone
from unittest import mock

TIMES = {"at_night": time(23, 30), "at_noon": time(12, 0)}


def clock_at(hhmm):
    """A ``timezone.now`` stand-in: today at ``hhmm`` UTC, moving on with the real (monotonic) clock."""
    base = datetime.combine(datetime.now(timezone.utc).date(), hhmm, tzinfo=timezone.utc)
    t0 = _time.monotonic()
    return lambda: base + timedelta(seconds=_time.monotonic() - t0)


def frozen_at(hour, minute=0):
    """``mock.patch`` of the hub's clock at ``hour:minute``; use as a context manager or start()/stop()."""
    return mock.patch("django.utils.timezone.now", clock_at(time(hour, minute)))


_made = {}


def at(cls, label):
    """``cls`` with the clock pinned at ``TIMES[label]`` for the whole class (setUpClass to tearDownClass)."""
    key = (cls, label)
    if key in _made:
        return _made[key]
    hhmm = TIMES[label]

    class Pinned(cls):
        @classmethod
        def setUpClass(klass):
            klass._clock = mock.patch("django.utils.timezone.now", clock_at(hhmm))
            klass._clock.start()
            try:
                super().setUpClass()
            except Exception:
                klass._clock.stop()
                raise

        @classmethod
        def tearDownClass(klass):
            try:
                super().tearDownClass()
            finally:
                klass._clock.stop()

    Pinned.__name__ = Pinned.__qualname__ = f"{cls.__name__}_{label}"
    Pinned.__module__ = cls.__module__
    Pinned._pinned_at = label
    # Never put Pinned in the module's namespace: the loader would find it there on the next discovery in the
    # same process and wrap it again, doubling the classes on every pass (the selenium shard checks discover
    # the whole suite a dozen times). hub/tests/test_clocks.py guards this.
    _made[key] = Pinned
    return Pinned


def _cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _cases(item)
        else:
            yield item


def night_and_noon(loader, tests, pattern):
    """A module's ``load_tests``: every test, once at night and once at noon. Loader stand-ins (import
    errors, skipped modules) are kept as they are."""
    out = unittest.TestSuite()
    for label in TIMES:
        for case in _cases(tests):
            if (not isinstance(case, unittest.TestCase) or type(case).__module__.startswith("unittest")
                    or getattr(type(case), "_pinned_at", None)):
                if label == "at_night":  # once is enough
                    out.addTest(case)
                continue
            out.addTest(at(type(case), label)(case._testMethodName))
    return out
