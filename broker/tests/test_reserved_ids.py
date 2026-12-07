"""No install may take an id the hub owns data under (``broker.models.RESERVED_APP_IDS``).

The class of bug: a core Django app added to ``INSTALLED_APPS`` without reserving its label, so a
catalog app with that id (``appliances``, say) would share the hub's ``AppSetting`` rows and vault
namespace. In-process plugins (``HUB_PLUGINS``) are apps like any other and stay installable ids.
"""
from django.apps import apps
from django.conf import settings
from django.test import SimpleTestCase, TestCase

from broker import services
from broker.models import AppInstall, is_reserved


def core_labels():
    plugin_apps = {spec.app for spec in getattr(settings, "HUB_PLUGINS", ())}
    return sorted(cfg.label for cfg in apps.get_app_configs() if cfg.name not in plugin_apps)


class CoreLabelsReservedTests(SimpleTestCase):
    def test_every_core_installed_app_label_is_reserved(self):
        missing = [label for label in core_labels() if not is_reserved(label)]
        self.assertEqual(missing, [], "reserve these in broker.models.RESERVED_APP_IDS")

    def test_hub_appliance_labels_are_reserved_in_any_spelling(self):
        for app_id in ("appliances", "appliance_history", "egress", "wallscreens",
                       "Appliances", "appliance-history", " egress "):
            self.assertTrue(is_reserved(app_id), app_id)

    def test_plugin_ids_and_app_ids_stay_free(self):
        self.assertFalse(is_reserved("home_appliances"))
        self.assertFalse(is_reserved("petkit"))


class ReservedInstallRefusedTests(TestCase):
    def test_install_row_with_a_hub_label_is_refused(self):
        with self.assertRaises(ValueError):
            AppInstall(app_id="appliances").save()
        self.assertFalse(AppInstall.objects.filter(app_id="appliances").exists())

    def test_install_service_refuses_a_hub_label(self):
        with self.assertRaisesMessage(services.ServiceError, "reserved for the hub"):
            services.install("appliances")
