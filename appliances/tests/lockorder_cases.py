"""Cases for ``test_lockorder_suite``, run in a child ``manage.py test`` under the hub's runner. Not a
``test*.py`` module, so the suite doesn't discover them itself: ``ViolationTests`` fails on purpose.

Django runs these classes in name order. Each ``TransactionTestCase`` test is followed by Django's flush
of every table, which the next test must not be blamed for (#543)."""
from django.db import connection, transaction
from django.test import SimpleTestCase, TransactionTestCase

from appliances.models import Appliance
from broker.models import AppInstall

from .base import appliance, connector_install


class A1WritesTests(TransactionTestCase):
    """Writes install, appliance and binding rows, so the flush after each test empties them."""

    def test_1_writes_rows(self):
        appliance(connector_install())
        self.assertEqual(Appliance.objects.count(), 1)

    def test_2_after_a_flush(self):
        appliance(connector_install())

    def test_3_after_a_flush(self):
        self.assertEqual(connection.vendor, "sqlite")  # the configuration app CI runs
        self.assertEqual(Appliance.objects.count(), 0)


class A2AfterFlushTests(SimpleTestCase):
    """A test that touches no database, run straight after a flush."""

    def test_after_a_flush(self):
        pass


class A3ViolationTests(TransactionTestCase):
    """A real inversion: an appliance, then its install, in one transaction. Must still fail."""

    def test_appliance_then_install(self):
        with transaction.atomic():
            Appliance.objects.filter(pk=0).update(name="x")
            AppInstall.objects.filter(pk=0).update(version="x")


class A4AfterViolationTests(SimpleTestCase):
    """The violation above is charged to its own test only."""

    def test_after_a_violation(self):
        pass
