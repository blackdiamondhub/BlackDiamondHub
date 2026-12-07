"""Cases for ``test_lockorder_suite``, run in a child ``manage.py test`` on SQLite under the hub's runner.
Not a ``test*.py`` module, so the suite doesn't discover them itself: the ``C*`` cases fail on purpose.

Django runs these classes in name order. Each ``TransactionTestCase`` test is followed by Django's flush
of every table, which neither it nor the next test may be blamed for (#543); real inversions around a
flush must still fail."""
import threading

from django.core.management import call_command
from django.core.management.color import no_style
from django.db import DatabaseError, connection, connections, transaction
from django.db.models.signals import post_migrate
from django.test import SimpleTestCase, TransactionTestCase

from appliances.models import Appliance
from broker.models import AppInstall

from .base import appliance, connector_install

# Children before parents: against the lock order (binding, appliance, then install).
OUT_OF_ORDER = ["appliances_binding", "appliances_appliance", "broker_appinstall"]


def rows():
    """An install, an appliance it reads and their binding (by-pk FK updates on the way)."""
    install = connector_install()
    return install, appliance(install)


def invert(install, heater, field="name"):
    """The appliance row, then its install: out of order, in one transaction."""
    with transaction.atomic():
        Appliance.objects.filter(pk=heater.pk).update(**{field: "x"})
        AppInstall.objects.filter(pk=install.pk).update(lifecycle="x")


class A1WritesTests(TransactionTestCase):
    """Writes rows, so Django's flush after each test empties them (in set order)."""

    def test_1_writes_rows(self):
        rows()
        self.assertEqual(Appliance.objects.count(), 1)

    def test_2_after_a_flush(self):
        rows()

    def test_3_after_a_flush(self):
        self.assertEqual(connection.vendor, "sqlite")  # the configuration app CI runs
        self.assertEqual(Appliance.objects.count(), 0)


class A2AfterFlushTests(SimpleTestCase):
    """A test that touches no database, run straight after a flush."""

    def test_after_a_flush(self):
        pass


class B1OutOfOrderFlushTests(TransactionTestCase):
    """Django's flush, through its normal path, in a fixed order the recorder would flag."""

    def test_an_out_of_order_flush_is_not_recorded(self):
        rows()
        connection.ops.execute_sql_flush(connection.ops.sql_flush(no_style(), OUT_OF_ORDER))
        self.assertEqual(Appliance.objects.count(), 0)


class C1InversionTests(TransactionTestCase):
    """A real inversion against existing rows. Must fail."""

    def test_appliance_then_install(self):
        invert(*rows())


class C2WorkerDuringFlushTests(TransactionTestCase):
    """While this thread is inside Django's flush, a worker thread inverts. Must fail."""

    def test_worker_inverts_during_a_flush(self):
        install, heater = rows()
        errors, ran = [], []

        def worker():
            try:
                invert(install, heater, field="headline")
            except Exception as e:  # noqa: BLE001 (reported below)
                errors.append(e)
            finally:
                connections.close_all()

        def during_flush(execute, sql, params, many, context):
            if sql.startswith("DELETE FROM") and not ran:
                ran.append(sql)
                t = threading.Thread(target=worker)
                t.start()
                t.join()
            return execute(sql, params, many, context)

        with connection.execute_wrapper(during_flush):
            connection.ops.execute_sql_flush(connection.ops.sql_flush(no_style(), OUT_OF_ORDER))
        self.assertTrue(ran, "the flush ran no DELETE")
        self.assertEqual(errors, [])


class C3FailedFlushTests(TransactionTestCase):
    """A flush that raises, then an inversion on the same thread. Must fail."""

    def test_inversion_after_a_failed_flush(self):
        install, heater = rows()
        with self.assertRaises(DatabaseError):
            connection.ops.execute_sql_flush(['DELETE FROM "h543_no_such_table";'])
        invert(install, heater, field="verdict")


class C4AfterFlushCallbackTests(TransactionTestCase):
    """A ``post_migrate`` handler the flush command runs after the flush SQL inverts. Must fail."""

    def test_post_migrate_handler_inverts(self):
        done = []

        def handler(**kwargs):  # sent once per app: invert once
            if not done:
                done.append(1)
                invert(*rows(), field="type")

        post_migrate.connect(handler, dispatch_uid="lockorder_cases.c4")
        try:
            call_command("flush", interactive=False, verbosity=0, inhibit_post_migrate=False)
        finally:
            post_migrate.disconnect(dispatch_uid="lockorder_cases.c4")


class D1AfterViolationsTests(SimpleTestCase):
    """The violations above are charged to their own tests only."""

    def test_after_the_violations(self):
        pass
