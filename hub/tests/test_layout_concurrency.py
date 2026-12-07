"""Two saves of the home layout at the same moment, on the real database (PostgreSQL in CI).

Settings → Home layout and the home screen's edit mode both save against a
revision (hub/layout_store.py). These tests start two saves from the same
revision together, so both reach the locked read at once, and check that
exactly one wins and the other gets a conflict: for the first save ever (no
row yet, the unique constraint decides), for a stored layout (the row lock
decides) and for a reset racing a save.
"""
import json
import threading
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connections
from django.test import Client, TransactionTestCase, override_settings, skipUnlessDBFeature

from hub import layout_store
from hub_settings import store as hub_store
from hub_settings.models import AppSetting

from .test_home_edit import PLUGINS

SETTINGS_URL = "/settings/home/"
HOME_URL = "/hub/api/home/layout/"


@skipUnlessDBFeature("has_select_for_update")
@override_settings(HUB_PLUGINS=PLUGINS)
class LayoutRaceTests(TransactionTestCase):
    def setUp(self):
        hub_store.clear()
        self.addCleanup(hub_store.clear)
        self.admin = User.objects.create_user("admin", password="pw", is_staff=True)

    def client_for(self):
        client = Client()
        client.force_login(self.admin)
        return client

    def race(self, *saves):
        """Run each ``save(client)`` in its own thread, all reaching the locked read together."""
        barrier = threading.Barrier(len(saves), timeout=10)
        real = layout_store._row

        def row(lock=False):
            if lock:
                barrier.wait()
            return real(lock)

        clients = [self.client_for() for _ in saves]
        results = [None] * len(saves)

        def run(i):
            try:
                results[i] = saves[i](clients[i])
            except Exception as exc:  # noqa: BLE001 - reported below
                results[i] = exc
            finally:
                connections.close_all()

        with patch.object(layout_store, "_row", side_effect=row):
            threads = [threading.Thread(target=run, args=(i,)) for i in range(len(saves))]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
        for r in results:
            if isinstance(r, Exception):
                raise r
        return [r.status_code for r in results]

    def layout(self, title, size="s"):
        # The first section carries the title; the other built-ins can't be left out.
        return json.dumps({"groups": [
            {"key": "more", "title": title, "tiles": [{"id": "wifi:hub_settings_location", "size": size}]},
            {"key": "mountain", "title": "Outside", "tiles": []},
            {"key": "lodge", "title": "Inside", "tiles": []},
        ]})

    def settings_save(self, rev, title):
        layout = self.layout(title)
        return lambda client: client.post(SETTINGS_URL, {"rev": rev, "layout": layout})

    def settings_reset(self, rev):
        return lambda client: client.post(SETTINGS_URL, {"rev": rev, "_use_default": "1"})

    def home_save(self, state, size):
        groups = [{"key": g["key"], "tiles": [dict(t, size=size) for t in g["tiles"]]}
                  for g in state["layout"]["groups"]]
        body = json.dumps({"rev": state["rev"], "known": state["known"], "groups": groups})
        return lambda client: client.post(HOME_URL, body, content_type="application/json")

    def assert_one_wins(self, codes, ok=(302,), conflict=409):
        self.assertEqual(len(codes), 2, codes)
        self.assertEqual(sorted(c in ok for c in codes), [False, True], codes)
        self.assertIn(conflict, codes)

    def test_two_first_saves_one_wins(self):
        rev = layout_store.NONE
        codes = self.race(self.settings_save(rev, "Mine"), self.settings_save(rev, "Theirs"))
        self.assert_one_wins(codes)
        self.assertEqual(AppSetting.objects.filter(key="home_layout").count(), 1)
        title = AppSetting.objects.get(key="home_layout").value["groups"][0]["title"]
        self.assertIn(title, ("Mine", "Theirs"))

    def test_two_saves_of_a_stored_layout_one_wins(self):
        self.client.force_login(self.admin)
        self.client.post(SETTINGS_URL, {"rev": layout_store.NONE, "layout": self.layout("Start")})
        value, rev = layout_store.read()
        codes = self.race(self.settings_save(rev, "Mine"), self.settings_save(rev, "Theirs"))
        self.assert_one_wins(codes)
        now, new_rev = layout_store.read()
        self.assertNotEqual(new_rev, rev)
        self.assertIn(now["groups"][0]["title"], ("Mine", "Theirs"))

    def test_a_reset_racing_a_save_one_wins(self):
        self.client.force_login(self.admin)
        self.client.post(SETTINGS_URL, {"rev": layout_store.NONE, "layout": self.layout("Start")})
        rev = layout_store.read()[1]
        codes = self.race(self.settings_reset(rev), self.settings_save(rev, "Mine"))
        self.assert_one_wins(codes)
        value, _ = layout_store.read()
        # Either the reset won (nothing saved) or the save did; never a mix.
        self.assertTrue(value is None or value["groups"][0]["title"] == "Mine", value)

    def test_settings_racing_the_home_screen_one_wins(self):
        self.client.force_login(self.admin)
        state = self.client.get(HOME_URL).json()
        codes = self.race(self.settings_save(state["rev"], "Settings"), self.home_save(state, "l"))
        self.assert_one_wins(codes, ok=(200, 302))
        self.assertEqual(AppSetting.objects.filter(key="home_layout").count(), 1)
