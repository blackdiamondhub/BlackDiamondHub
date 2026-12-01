"""Settings → Preferences and the entries' rules (hub_settings.prefs)."""
import pathlib
import re

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from broker.tests.base import make_install, manifest, reset_broker
from hub_settings import prefs, store
from hub_settings.models import AppSetting, Preference


class TextTests(TestCase):
    def test_tidied(self):
        self.assertEqual(prefs.clean_text("  no   olives\t please "), "no olives please")
        self.assertEqual(prefs.clean_text("x" * prefs.MAX_TEXT), "x" * prefs.MAX_TEXT)
        self.assertEqual(prefs.clean_text("Café — crème brûlée, 2 slices"), "Café — crème brûlée, 2 slices")

    def test_refused(self):
        bad = [None, 5, "", "   ", "x" * (prefs.MAX_TEXT + 1),
               "one\ntwo", "one\rtwo", "a\u2028b", "a\u2029b", "bell\x07", "nul\x00", "esc\x1b[31m", "zw\u200bj",
               "rtl\u202eoverride", "see https://x.y", "HTTP://EVIL", "go to www.example", "javascript:alert(1)",
               "evil.com rules", "mail me: mailto:a@b", "ftp://x", "visit pizza.io", "data:text/html,x"]
        for text in bad:
            with self.assertRaises(prefs.Invalid, msg=repr(text)):
                prefs.clean_text(text)

    def test_kinds(self):
        for kind in ("diet", "likes", "general"):
            self.assertEqual(prefs.clean_kind(kind), kind)
        for kind in ("app", "", None, "DIET"):
            with self.assertRaises(prefs.Invalid):
                prefs.clean_kind(kind)


class EntryTests(TestCase):
    def setUp(self):
        store.clear()
        self.addCleanup(store.clear)
        prefs.set_enabled(True)

    def test_off_by_default(self):
        AppSetting.objects.filter(key=prefs.ENABLED).delete()
        self.assertFalse(prefs.enabled())
        AppSetting.objects.create(app_id="hub", key=prefs.ENABLED, value="yes")
        self.assertFalse(prefs.enabled())

    def test_limit_and_scope(self):
        for i in range(prefs.MAX_ENTRIES):
            Preference.objects.create(text=f"pref {i}", kind="general")
        with self.assertRaisesMessage(prefs.Invalid, "already"):
            prefs.add("one more", "general", "settings:x")
        Preference.objects.all().delete()
        # Only household entries are ever read (stay scopes come later).
        Preference.objects.create(text="for the Smiths", kind="likes", scope="stay:1")
        mine = prefs.add("no olives", "likes", "settings:stefan")
        self.assertEqual(prefs.entries(), [mine])
        self.assertEqual(prefs.count(), 1)
        self.assertEqual(prefs.delete_all(), 1)
        self.assertEqual(Preference.objects.count(), 1)

    def test_diet_first(self):
        prefs.add("likes thin crust", "likes", "")
        prefs.add("vegetarian (Ana)", "diet", "")
        self.assertEqual([i["kind"] for i in prefs._payload()], ["diet", "likes"])

    def test_sources(self):
        self.assertEqual(prefs.describe_source("settings:stefan"), "stefan, in Settings")
        self.assertEqual(prefs.describe_source("voice:stefan@abcdef123456"), "stefan, by voice (abcdef12)")
        self.assertEqual(prefs.describe_source(""), "Unknown")


class OnlyPrefsTouchesTheModelTests(TestCase):
    """Everything else must go through the gate in hub_settings.prefs."""

    ALLOWED = {"hub_settings/prefs.py", "hub_settings/models.py", "hub_settings/test_prefs.py",
               "hub/tests/test_prefs.py"}

    def test_static(self):
        root = pathlib.Path(settings.BASE_DIR)
        pattern = re.compile(r"\bPreference\b(?!s)")
        offenders = []
        for path in root.rglob("*.py"):
            rel = path.relative_to(root).as_posix()
            if rel in self.ALLOWED or "/migrations/" in rel or rel.startswith((".", "venv", "node_modules")):
                continue
            if pattern.search(path.read_text(encoding="utf-8", errors="ignore")):
                offenders.append(rel)
        self.assertEqual(offenders, [])


class PageTests(TestCase):
    def setUp(self):
        store.clear()
        self.addCleanup(store.clear)
        reset_broker()
        self.addCleanup(reset_broker)
        self.url = reverse("hub_settings_prefs")
        self.staff = User.objects.create_user("stefan", password="pw", is_staff=True)

    def post(self, **data):
        return self.client.post(self.url, data)

    def test_staff_only(self):
        self.assertNotEqual(self.client.get(self.url).status_code, 200)
        self.client.force_login(User.objects.create_user("guest", password="pw"))
        self.assertNotEqual(self.client.get(self.url).status_code, 200)
        resp = self.post(action="enable", enabled="true")
        self.assertNotIn("done=", resp.get("Location", ""))
        self.assertFalse(prefs.enabled())
        self.client.force_login(self.staff)
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Preferences")
        self.assertIn("prefs", [s["id"] for s in resp.context["lodge_sections"]])

    def test_switch_and_entries(self):
        self.client.force_login(self.staff)
        # Off: adding is refused.
        self.assertEqual(self.post(action="add", text="no olives", kind="likes").status_code, 400)
        self.assertEqual(Preference.objects.count(), 0)
        self.assertRedirects(self.post(action="enable", enabled="true"), self.url + "?done=on",
                             fetch_redirect_response=False)
        self.assertTrue(prefs.enabled())
        self.post(action="add", text="no olives", kind="likes")
        pref = Preference.objects.get()
        self.assertEqual((pref.text, pref.kind, pref.source), ("no olives", "likes", "settings:stefan"))
        resp = self.client.get(self.url)
        self.assertContains(resp, "no olives")
        self.assertContains(resp, "stefan, in Settings")
        resp = self.post(action="add", text="see www.evil.example", kind="general")
        self.assertContains(resp, "Links", status_code=400)
        self.post(action="edit", id=pref.pk, text="no olives, ever", kind="diet")
        pref.refresh_from_db()
        self.assertEqual((pref.text, pref.kind), ("no olives, ever", "diet"))
        self.post(action="add", text="quiet after 10 pm", kind="general")
        self.post(action="delete", id=pref.pk)
        self.assertEqual(list(Preference.objects.values_list("text", flat=True)), ["quiet after 10 pm"])
        # Switching off keeps the entries; delete all needs its checkbox and works while off.
        self.post(action="enable", enabled="false")
        self.assertFalse(prefs.enabled())
        self.assertEqual(Preference.objects.count(), 1)
        self.assertEqual(self.post(action="delete_all").status_code, 400)
        self.assertEqual(Preference.objects.count(), 1)
        self.post(action="delete_all", confirm="yes")
        self.assertEqual(Preference.objects.count(), 0)

    def test_lists_apps_with_the_grant(self):
        make_install("menu", manifest={**manifest(id="menu"), "permissions": ["prefs.read"]})
        make_install("cams")
        self.client.force_login(self.staff)
        apps = self.client.get(self.url).context["apps"]
        self.assertEqual([a["id"] for a in apps], ["menu"])
