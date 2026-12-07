"""Deletes take the lock order too: the row being deleted is locked before its cascade updates or deletes
any child (broker.models.LockFirstDelete). Django's collector writes the children first and the parent
last, the reverse of install → appliance → binding → mapping → incident → delivery, and a live apply
holding the parent and waiting for a child would deadlock with it."""
import threading
from unittest import mock

from django.apps import apps
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from appliances import bindings
from appliances.models import Appliance, Binding, Delivery, Incident
from broker.models import AppInstall, LockFirstDelete, LockFirstQuerySet

from .base import appliance, approved_mapping, connector_install
from .lockorder import ORDER, recording


class LockFirstDeleteTests(TestCase):
    def test_every_model_in_the_lock_order_locks_before_it_deletes(self):
        models = [m for m in apps.get_models() if m._meta.db_table in ORDER]
        self.assertEqual(sorted(m._meta.db_table for m in models), sorted(ORDER))
        for model in models:
            with self.subTest(model=model.__name__):
                self.assertTrue(issubclass(model, LockFirstDelete))
                self.assertIsInstance(model._default_manager.all(), LockFirstQuerySet)

    def _uninstalled(self):
        install = connector_install()
        heater = appliance(install)
        approved_mapping(heater)
        bindings.unbind_all(install, Binding.UNINSTALL)
        bindings.release(install)
        return install, heater

    def _with_children(self):
        install = connector_install()
        heater = appliance(install)
        approved_mapping(heater)
        incident = Incident.objects.create(appliance=heater, family="offline", severity="warning",
                                           headline="Offline", opened_at=timezone.now())
        Delivery.objects.create(incident=incident, key=f"inc:{incident.pk}:phone:1", reason="open",
                                title="Water heater", message="Offline", due_at=timezone.now())
        return heater

    def _assert_in_order(self, delete):
        with recording(self) as rec:
            rec.op = "delete"
            delete()
        self.assertEqual(rec.violations(), [])
        return rec

    def test_deleting_an_install_locks_it_before_setting_its_bindings_install_to_null(self):
        install, _ = self._uninstalled()
        rec = self._assert_in_order(lambda: AppInstall.objects.get(pk=install.pk).delete())
        tables = next(iter(rec.by_txn.values()))
        self.assertEqual(tables[:2], ["broker_appinstall", "appliances_binding"])
        self.assertIsNone(Binding.objects.get().install_id)

    def test_a_queryset_delete_of_installs_does_too(self):
        install, _ = self._uninstalled()
        self._assert_in_order(lambda: AppInstall.objects.filter(pk=install.pk).delete())
        self.assertFalse(AppInstall.objects.exists())

    def test_deleting_an_appliance_locks_it_before_its_binding_mapping_incidents_and_deliveries(self):
        heater = self._with_children()
        rec = self._assert_in_order(lambda: Appliance.objects.get(pk=heater.pk).delete())
        self.assertEqual(next(iter(rec.by_txn.values())),
                         ["appliances_appliance", "appliances_authepoch", "appliances_binding",
                          "appliances_mapping", "appliances_incident", "appliances_delivery",
                          # the other control rows (none here): only the cascade's empty deletes
                          "appliances_controlapproval", "appliances_intent",
                          "appliances_controloverride"])
        self.assertFalse(Delivery.objects.exists())

    def test_a_queryset_delete_of_appliances_does_too(self):
        heater = self._with_children()
        self._assert_in_order(lambda: Appliance.objects.filter(pk=heater.pk).delete())
        self.assertFalse(Appliance.objects.exists())

    def test_the_recorder_sees_the_plain_django_delete(self):
        """Negative control: Django's own delete, without the lock first, breaks the order."""
        from django.db import models

        heater = self._with_children()
        with recording(self) as rec:
            rec.op = "plain delete"
            models.Model.delete(Appliance.objects.get(pk=heater.pk))
        self.assertNotEqual(rec.violations(), [])


class LockedSetDeleteTests(TransactionTestCase):
    """A queryset delete deletes only the rows it locked that still match (``LockFirstQuerySet.delete``):
    a row another transaction inserts, or changes to match, after the lock is never deleted unlocked, and
    a row changed so that it no longer matches before the lock is left alone."""

    def setUp(self):
        self.install = connector_install()
        self.a = appliance(self.install, key="a", name="Old")
        self.b = appliance(self.install, key="b", name="Old")

    def _in_thread(self, fn):
        out = []

        def run():
            try:
                out.append(fn())
            finally:
                connection.close()

        t = threading.Thread(target=run)
        t.start()
        return t, out

    def _late_insert(self):
        """lock_children (run once the rows are locked, before the delete) lets another transaction insert
        a matching row and commit."""
        real = Appliance.lock_children

        def hook(using, pks):
            t, _ = self._in_thread(lambda: appliance(self.install, key="late", name="Old").pk)
            t.join(10)
            return real(using, pks)

        return mock.patch.object(Appliance, "lock_children", side_effect=hook)

    def test_a_row_inserted_after_the_lock_is_not_deleted(self):
        if connection.vendor != "postgresql":
            self.skipTest("needs real concurrent transactions")
        with self._late_insert():
            count, _ = Appliance.objects.filter(name="Old").delete()
        self.assertEqual(list(Appliance.objects.values_list("key", flat=True)), ["late"])
        self.assertGreaterEqual(count, 2)

    def test_negative_control_a_delete_by_predicate_takes_the_late_row(self):
        """What the class of bug looks like: deleting by the predicate after locking a pk set also deletes
        the row inserted after the lock, which was never locked."""
        if connection.vendor != "postgresql":
            self.skipTest("needs real concurrent transactions")
        from django.db import models, transaction

        qs = Appliance.objects.filter(name="Old")
        with self._late_insert(), transaction.atomic():
            pks = list(Appliance._base_manager.select_for_update().filter(pk__in=list(qs.values_list("pk", flat=True)))
                       .order_by("pk").values_list("pk", flat=True))
            Appliance.lock_children("default", pks)
            models.QuerySet.delete(qs)
        self.assertFalse(Appliance.objects.exists())

    def test_a_row_changed_to_not_match_before_the_lock_is_left_alone(self):
        if connection.vendor != "postgresql":
            self.skipTest("needs real concurrent transactions")
        from django.db import transaction

        held, release = threading.Event(), threading.Event()

        def renaming():
            with transaction.atomic():
                row = Appliance.objects.select_for_update().get(pk=self.a.pk)
                held.set()
                release.wait(10)
                row.name = "Kept"
                row.save(update_fields=["name"])

        t, _ = self._in_thread(renaming)
        self.assertTrue(held.wait(10))
        d, out = self._in_thread(lambda: Appliance.objects.filter(name="Old").delete())
        d.join(0.5)
        self.assertTrue(d.is_alive(), "the delete waits for the row lock")
        release.set()
        t.join(10)
        d.join(10)
        self.assertEqual(list(Appliance.objects.values_list("key", "name")), [("a", "Kept")])