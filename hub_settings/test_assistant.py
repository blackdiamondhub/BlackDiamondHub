"""The voice assistant switch: home page button, Settings page, persistence."""
import re

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from broker.tests.base import make_install, reset_broker
from hub_settings import assistant_switch
from hub_settings.models import AssistantSwitch


class SwitchTests(TestCase):
    def test_on_until_first_set_and_kept_as_left(self):
        self.assertTrue(assistant_switch.enabled())
        assistant_switch.set_enabled(False, "screen", "192.168.10.195")
        # A fresh read (as after a restart) comes from the database.
        self.assertFalse(assistant_switch.enabled())
        self.assertEqual(assistant_switch.state()["source"], "screen")
        # Unchanged sets aren't recorded.
        assistant_switch.set_enabled(False, "app:stays")
        self.assertEqual(AssistantSwitch.objects.count(), 1)
        assistant_switch.set_enabled(True, "app:stays", reason="new stay")
        self.assertEqual(assistant_switch.state()["source"], "app:stays")
        self.assertTrue(assistant_switch.enabled())

    def test_rejects_unknown_sources_and_non_bools(self):
        with self.assertRaises(ValueError):
            assistant_switch.set_enabled(False, "guest")
        with self.assertRaises(TypeError):
            assistant_switch.set_enabled("false", "screen")
        self.assertTrue(assistant_switch.enabled())

    def test_history_is_capped(self):
        for i in range(assistant_switch.HISTORY + 5):
            assistant_switch.set_enabled(i % 2 == 0, "screen")
        self.assertEqual(AssistantSwitch.objects.count(), assistant_switch.HISTORY)


class WithVoiceApp(TestCase):
    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        make_install(app_id="voice")
        reset_broker()


class HomeButtonTests(WithVoiceApp):
    def token(self, client):
        page = client.get("/").content.decode()
        return re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', page).group(1)

    def test_anyone_at_the_screen_turns_it_off_and_on(self):
        strict = Client(enforce_csrf_checks=True)
        url = reverse("hub_assistant")
        self.assertEqual(strict.post(url, {"enabled": "false"}).status_code, 403)
        page = strict.get("/").content.decode()
        self.assertIn('id="va-tog"', page)
        self.assertIn('data-on="true"', page)
        # Reads as a switch with its state, not as a "start the assistant" button.
        # (No wake word the hub can read here: the label names none; see test_guest_surfaces UX 2.)
        self.assertIn('<small class="va-on">Listening</small>', page)
        self.assertIn("Off, not listening", page)
        self.assertIn('class="va-sw"', page)
        resp = strict.post(url, {"enabled": "false"}, HTTP_X_CSRFTOKEN=self.token(strict), REMOTE_ADDR="192.168.10.195")
        self.assertEqual(resp.json(), {"ok": True, "enabled": False})
        row = AssistantSwitch.objects.get()
        self.assertEqual((row.enabled, row.source, row.actor), (False, "screen", "192.168.10.195"))
        page = strict.get("/").content.decode()
        self.assertIn('data-on="false"', page)
        self.assertEqual(strict.get(reverse("hub_status")).json()["assistant"], {"enabled": False})
        resp = strict.post(url, {"enabled": "true"}, HTTP_X_CSRFTOKEN=self.token(strict))
        self.assertEqual(resp.json(), {"ok": True, "enabled": True})

    def test_owner_tap_is_recorded_as_the_owner(self):
        owner = get_user_model().objects.create_user("stefan", password="pw", is_staff=True)
        self.client.force_login(owner)
        self.client.post(reverse("hub_assistant"), {"enabled": "false"})
        row = AssistantSwitch.objects.get()
        self.assertEqual((row.source, row.actor), ("admin", "stefan"))

    def test_rejects_bad_values(self):
        for bad in ("", "0", "off", "False"):
            self.assertEqual(self.client.post(reverse("hub_assistant"), {"enabled": bad}).status_code, 400, bad)
        self.assertEqual(self.client.get(reverse("hub_assistant")).status_code, 405)
        self.assertTrue(assistant_switch.enabled())


class NoVoiceAppTests(TestCase):
    def test_no_button_without_a_voice_app(self):
        reset_broker()
        self.addCleanup(reset_broker)
        self.assertNotIn('id="va-tog"', self.client.get("/").content.decode())
        self.assertIsNone(self.client.get(reverse("hub_status")).json()["assistant"])


class SettingsPageTests(WithVoiceApp):
    def setUp(self):
        super().setUp()
        self.owner = get_user_model().objects.create_user("stefan", password="pw", is_staff=True)

    def test_owner_sees_who_turned_it_off_and_turns_it_on(self):
        url = reverse("hub_settings_assistant")
        self.assertNotEqual(self.client.get(url).status_code, 200)
        assistant_switch.set_enabled(False, "screen", "192.168.10.195")
        self.client.force_login(self.owner)
        page = self.client.get(url).content.decode()
        self.assertIn("Home screen (192.168.10.195)", page)
        self.assertIn('data-va-state="off"', page)
        self.assertRedirects(self.client.post(url, {"enabled": "true"}), url)
        self.assertTrue(assistant_switch.enabled())
        self.assertEqual(assistant_switch.state()["source"], "admin")
        assistant_switch.set_enabled(False, "app:stays", reason="test")
        self.assertIn("App: stays", self.client.get(url).content.decode())
