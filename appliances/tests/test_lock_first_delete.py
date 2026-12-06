"""Deletes take the lock order too: the row being deleted is locked before its cascade updates or deletes
any child (broker.models.LockFirstDelete). Django's collector writes the children first and the parent
last, the reverse of install → appliance → binding → mapping → incident → delivery, and a live apply
holding the parent and waiting for a child would deadlock with it."""
from django.apps import apps
from django.test import TestCase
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
                         ["appliances_appliance", "appliances_binding", "appliances_mapping",
                          "appliances_incident", "appliances_delivery"])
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
