"""Django admin can't bypass an account connector's credential fence (#592, review A2): its account-setting
rows are read-only there (no change, add, rename or delete, bulk included); every other setting is as before."""
import json

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from broker.tests.base import make_install, reset_broker

from .models import AppSetting
from .test_account import PLUGINS, ge_manifest

LIST = "/admin/hub_settings/appsetting/"


@override_settings(HUB_PLUGINS=PLUGINS, ALLOWED_HOSTS=["*"])
class AdminFenceTests(TestCase):
    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        make_install("smarthq", manifest=ge_manifest())
        su = get_user_model().objects.create_superuser("root", password="pw")
        self.client.force_login(su)
        self.email = AppSetting.objects.create(app_id="smarthq", key="email", value="s@example.com")
        self.msg = AppSetting.objects.create(app_id="smarthq", key="message", value="Done.")

    def form(self, row, **over):
        over["value"] = json.dumps(over.get("value", row.value))  # a JSONField
        return {"app_id": row.app_id, "key": row.key, **over}

    def test_the_change_page_is_read_only_and_a_post_is_refused(self):
        page = self.client.get(f"{LIST}{self.email.pk}/change/")
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'name="value"')
        self.assertNotContains(page, "Delete")
        resp = self.client.post(f"{LIST}{self.email.pk}/change/", self.form(self.email, value="evil@example.com"))
        self.assertEqual(resp.status_code, 403)
        self.email.refresh_from_db()
        self.assertEqual(self.email.value, "s@example.com")

    def test_a_rename_away_or_onto_an_account_key_is_refused(self):
        self.client.post(f"{LIST}{self.email.pk}/change/", self.form(self.email, key="emailx"))
        self.assertTrue(AppSetting.objects.filter(pk=self.email.pk, key="email").exists())
        resp = self.client.post(f"{LIST}{self.msg.pk}/change/", self.form(self.msg, key="password"))
        self.assertEqual(resp.status_code, 200)  # the form again, with the error
        self.assertContains(resp, "change it on its Settings page")
        self.assertTrue(AppSetting.objects.filter(pk=self.msg.pk, key="message").exists())

    def test_an_add_with_an_account_key_is_refused(self):
        self.email.delete()  # via the ORM: the admin add path is what's under test
        resp = self.client.post(f"{LIST}add/", {"app_id": "smarthq", "key": "email", "value": '"x@example.com"'})
        self.assertContains(resp, "change it on its Settings page")
        self.assertFalse(AppSetting.objects.filter(key="email").exists())

    def test_delete_single_and_bulk_keep_the_row(self):
        self.assertEqual(self.client.post(f"{LIST}{self.email.pk}/delete/", {"post": "yes"}).status_code, 403)
        resp = self.client.post(LIST, {"action": "delete_selected", "_selected_action": [self.email.pk, self.msg.pk],
                                       "post": "yes"})
        self.assertIn(resp.status_code, (200, 302, 403))
        self.assertTrue(AppSetting.objects.filter(pk=self.email.pk).exists())
        # The direct queryset path keeps it too.
        from django.contrib.admin.sites import site
        from django.test import RequestFactory

        ma = site._registry[AppSetting]
        ma.delete_queryset(RequestFactory().post("/"), AppSetting.objects.all())
        self.assertEqual(list(AppSetting.objects.values_list("key", flat=True)), ["email"])

    def test_other_settings_still_work(self):
        resp = self.client.post(f"{LIST}{self.msg.pk}/change/", self.form(self.msg, value="All done."))
        self.assertEqual(resp.status_code, 302)
        self.msg.refresh_from_db()
        self.assertEqual(self.msg.value, "All done.")
        resp = self.client.post(f"{LIST}add/", {"app_id": "other", "key": "email", "value": '"x"'})
        self.assertEqual(resp.status_code, 302)  # not an account connector's: as before
        resp = self.client.post(LIST, {"action": "delete_selected", "_selected_action": [self.msg.pk], "post": "yes"})
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(AppSetting.objects.filter(pk=self.msg.pk).exists())
