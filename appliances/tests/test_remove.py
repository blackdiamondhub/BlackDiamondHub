from unittest import mock
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.db import OperationalError
from django.db.models import ProtectedError
from django.test import TestCase
from django.urls import reverse

from appliance_history import store
from appliance_history.models import Obs, Series
from appliances import worker
from appliances.models import Appliance, Mapping
from broker import services
from broker.models import AppInstall
from hub_settings import vault

from .base import appliance, approved_mapping, connector_install

T0 = 1_764_000_000


class RemoveTests(TestCase):
    """An appliance belongs to the hub: it only goes when staff remove it or uninstall its connector."""
    databases = {"default", "history"}

    def setUp(self):
        vault.set_provider(vault.StaticKeyProvider(("k1", vault.new_key())))
        self.addCleanup(vault.set_provider, None)
        patcher = mock.patch("appliances.worker.nudge")
        patcher.start()
        self.addCleanup(patcher.stop)
        store.reset()
        store._state.started = True
        self.addCleanup(store.reset)
        self.install = connector_install()
        self.heater = appliance(self.install)
        self.secret = worker.secret_name("heater")
        vault.set_secret(worker.VAULT_OWNER, self.secret, "key")
        approved_mapping(self.heater, esphome_key_secret=self.secret)
        store.ingest("heater", {"temp": 50.0}, T0, "esphome")
        store.flush(force=True)

    def gone(self):
        self.assertFalse(Appliance.objects.exists())
        self.assertFalse(Mapping.objects.exists())
        self.assertFalse(Series.objects.exists())
        self.assertFalse(Obs.objects.exists())
        self.assertNotIn(self.secret, vault.names(worker.VAULT_OWNER))

    def kept(self):
        self.assertTrue(Appliance.objects.exists())
        self.assertTrue(Series.objects.exists())
        self.assertTrue(AppInstall.objects.exists())

    def test_deleting_an_install_row_never_takes_its_appliances(self):
        with self.assertRaises(ProtectedError):
            self.install.delete()
        self.kept()

    def test_uninstalling_the_connector_removes_its_appliances_and_their_history(self):
        services.uninstall(self.install.app_id)
        self.assertFalse(AppInstall.objects.exists())
        self.gone()

    def test_uninstall_is_refused_whole_when_history_cant_be_cleared(self):
        with mock.patch.object(store, "forget", side_effect=OperationalError("down")):
            with self.assertRaises(services.ServiceError):
                services.uninstall(self.install.app_id)
        self.kept()

    def test_remove_on_the_connectors_page_deletes_history_too(self):
        staff = get_user_model().objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(staff)
        response = self.client.post(reverse("appliances_delete", args=["heater"]))
        self.assertRedirects(response, reverse("appliances_connectors") + "?" + urlencode({"removed": self.heater.name}),
                             fetch_redirect_response=False)
        self.gone()
        # The banner names it.
        page = self.client.get(response.url)
        self.assertContains(page, f"{self.heater.name} removed.")
        self.assertNotContains(page, "> Removed.")

    def test_remove_keeps_everything_when_history_cant_be_cleared(self):
        staff = get_user_model().objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(staff)
        with mock.patch.object(store, "forget", side_effect=OperationalError("down")):
            response = self.client.post(reverse("appliances_delete", args=["heater"]))
        self.assertRedirects(response, reverse("appliances_connectors") + "?remove_failed=1",
                             fetch_redirect_response=False)
        self.kept()
        self.assertIn(self.secret, vault.names(worker.VAULT_OWNER))
