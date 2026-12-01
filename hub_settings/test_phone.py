import logging
from unittest import mock

import requests
from bdh_sdk import notify
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from . import phone, vault
from .models import AppSetting

KEY = b"\x07" * 32
TOPIC = "bdh-secret-topic-8c1f0e2a"


def note(title="Backup failed", message="Disk full", key=None, priority="default", click=None):
    return notify.check(title, message, key, priority, click)


class PhoneCase(TestCase):
    def setUp(self):
        vault.set_provider(vault.StaticKeyProvider(("k1", KEY)))
        self.addCleanup(vault.set_provider, None)
        phone.reset()
        self.addCleanup(phone.reset)
        self.post = mock.Mock(return_value=mock.Mock(status_code=200))
        for patcher in (mock.patch("hub_settings.phone.requests.post", self.post),
                        mock.patch.object(phone, "runner", lambda fn, *args: fn(*args))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def save_topic(self):
        vault.set_secret(phone.VAULT_OWNER, phone.TOPIC_KEY, TOPIC)


class SendTests(PhoneCase):
    def test_no_topic_is_a_no_op_logged_once(self):
        with self.assertLogs("hub_settings.phone", "INFO") as logs:
            self.assertEqual(phone.send("cams", "Cameras", note()), (False, "no_topic"))
            self.assertEqual(phone.send("cams", "Cameras", note()), (False, "no_topic"))
            logging.getLogger("hub_settings.phone").info("marker")
        self.assertEqual(len(logs.output), 2)
        self.assertIn("no ntfy topic", logs.output[0])
        self.post.assert_not_called()

    def test_request_url_headers_and_body(self):
        self.save_topic()
        AppSetting.objects.create(app_id="hub", key=phone.LINK_BASE_KEY, value="https://hub.example")
        with self.assertNoLogs("hub_settings.phone", "WARNING"):
            self.assertEqual(phone.send("cams", "Cameras", note(priority="high"), "/apps/cams/status/"),
                             (True, None))
        (url,), kwargs = self.post.call_args
        self.assertEqual(url, f"https://ntfy.sh/{TOPIC}")
        self.assertEqual(kwargs["data"], b"Disk full")
        self.assertLessEqual(kwargs["timeout"], 10)
        headers = kwargs["headers"]
        self.assertEqual(headers["Title"], f"{phone.hub_name()}: Cameras: Backup failed")
        self.assertEqual(headers["Priority"], "high")
        self.assertEqual(headers["Tags"], "house")
        self.assertEqual(headers["Click"], "https://hub.example/apps/cams/status/")

    def test_custom_server_no_click_without_link_base_and_unicode_title(self):
        self.save_topic()
        AppSetting.objects.create(app_id="hub", key=phone.SERVER_KEY, value="https://ntfy.example/")
        phone.send("cams", "Cameras", note(title="Snow ❄"), "/apps/cams/status/")
        (url,), kwargs = self.post.call_args
        self.assertEqual(url, f"https://ntfy.example/{TOPIC}")
        self.assertNotIn("Click", kwargs["headers"])
        self.assertTrue(kwargs["headers"]["Title"].startswith("=?UTF-8?B?"))
        kwargs["headers"]["Title"].encode("latin-1")

    def test_dedupe_by_app_and_key(self):
        self.save_topic()
        self.assertTrue(phone.send("cams", "Cameras", note(key="disk"))[0])
        self.assertEqual(phone.send("cams", "Cameras", note(key="disk")), (False, "duplicate"))
        self.assertTrue(phone.send("other", "Other", note(key="disk"))[0])
        self.assertTrue(phone.send("cams", "Cameras", note(key="net"))[0])
        self.assertTrue(phone.send("cams", "Cameras", note())[0])
        self.assertTrue(phone.send("cams", "Cameras", note())[0])
        self.assertEqual(self.post.call_count, 5)
        later = phone.time.monotonic() + phone.DEDUPE_SECONDS + 1
        with mock.patch.object(phone, "time", mock.Mock(monotonic=mock.Mock(return_value=later))):
            self.assertTrue(phone.send("cams", "Cameras", note(key="disk"))[0])

    def test_rate_limit_per_app(self):
        self.save_topic()
        for _ in range(phone.RATE_LIMIT):
            self.assertTrue(phone.send("cams", "Cameras", note())[0])
        with self.assertLogs("hub_settings.phone", "WARNING") as logs:
            self.assertEqual(phone.send("cams", "Cameras", note()), (False, "rate_limited"))
        self.assertIn("cams", logs.output[0])
        self.assertTrue(phone.send("other", "Other", note())[0])
        self.assertEqual(self.post.call_count, phone.RATE_LIMIT + 1)
        later = phone.time.monotonic() + phone.RATE_WINDOW + 1
        with mock.patch.object(phone, "time", mock.Mock(monotonic=mock.Mock(return_value=later))):
            self.assertTrue(phone.send("cams", "Cameras", note())[0])

    def test_failures_never_log_the_topic(self):
        self.save_topic()
        self.post.side_effect = requests.ConnectionError(f"https://ntfy.sh/{TOPIC} unreachable")
        with self.assertLogs("hub_settings.phone", "DEBUG") as logs:
            self.assertEqual(phone.send("cams", "Cameras", note()), (True, None))
            self.post.side_effect, self.post.return_value = None, mock.Mock(status_code=500)
            phone.send("cams", "Cameras", note())
            self.assertEqual(phone.send_test()[0], False)
        self.assertEqual(len(logs.output), 3)
        for line in logs.output:
            self.assertNotIn(TOPIC, line)

    def test_in_process_backend(self):
        self.save_topic()
        notify.set_backend(phone.HubNotifyBackend())
        self.addCleanup(notify.set_backend, None)
        self.assertTrue(notify.phone("Backup failed", "Disk full", app="cams"))
        self.assertIn("Backup failed", self.post.call_args.kwargs["headers"]["Title"])


class SettingsPageTests(PhoneCase):
    def setUp(self):
        super().setUp()
        User = get_user_model()
        self.staff = User.objects.create_user("staff", password="pw", is_staff=True)
        self.guest = User.objects.create_user("guest", password="pw")
        self.url = reverse("hub_settings_phone")
        self.test_url = reverse("hub_settings_phone_test")

    def test_topic_is_write_only(self):
        self.client.force_login(self.staff)
        resp = self.client.post(self.url, {"server": "", "link_base": "https://hub.example/", "topic": TOPIC})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(vault.get_secret(phone.VAULT_OWNER, phone.TOPIC_KEY), TOPIC)
        self.assertEqual(phone.link_base(), "https://hub.example")
        self.assertEqual(phone.server(), phone.DEFAULT_SERVER)
        page = self.client.get(self.url)
        self.assertContains(page, "saved")
        self.assertNotContains(page, TOPIC)
        self.assertContains(page, "Phone notifications")
        # A blank topic keeps the saved one; Clear forgets it.
        self.client.post(self.url, {"server": "https://ntfy.example", "topic": ""})
        self.assertEqual(vault.get_secret(phone.VAULT_OWNER, phone.TOPIC_KEY), TOPIC)
        self.assertEqual(phone.server(), "https://ntfy.example")
        self.client.post(self.url, {"clear_topic": "1"})
        self.assertFalse(phone.topic_saved())

    def test_bad_values_are_refused(self):
        self.client.force_login(self.staff)
        resp = self.client.post(self.url, {"server": "ftp://x", "link_base": "https://hub/x", "topic": "a b/c"})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(phone.topic_saved())
        self.assertNotContains(resp, "a b/c", status_code=400)

    def test_pages_are_admin_only(self):
        self.save_topic()
        for user in (None, self.guest):
            if user:
                self.client.force_login(user)
            self.assertEqual(self.client.get(self.url).status_code, 302)
            self.assertEqual(self.client.post(self.url, {"topic": "other-topic"}).status_code, 302)
            self.assertEqual(self.client.post(self.test_url).status_code, 302)
        self.post.assert_not_called()
        self.assertEqual(vault.get_secret(phone.VAULT_OWNER, phone.TOPIC_KEY), TOPIC)

    def test_test_button_sends_now_and_needs_post_and_csrf(self):
        self.client.force_login(self.staff)
        self.assertRedirects(self.client.post(self.test_url), f"{self.url}?tested=none",
                             fetch_redirect_response=False)
        self.save_topic()
        self.assertEqual(self.client.get(self.test_url).status_code, 405)
        for _ in range(2):  # not deduped or limited
            self.assertRedirects(self.client.post(self.test_url), f"{self.url}?tested=ok",
                                 fetch_redirect_response=False)
        self.assertEqual(self.post.call_count, 2)
        self.assertIn("Test notification", self.post.call_args.kwargs["headers"]["Title"])
        self.assertContains(self.client.get(f"{self.url}?tested=ok"), "Test sent")
        csrf = self.client_class(enforce_csrf_checks=True)
        csrf.force_login(self.staff)
        self.assertEqual(csrf.post(self.test_url).status_code, 403)
        self.assertEqual(self.post.call_count, 2)
