"""Editing the home screen in place (hub/home_edit.py): who may, and what a save may change."""
import json
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from broker.models import AppInstall, AppLease
from hub import layout_store
from hub.plugins import ADMIN_ONLY, GUEST, PluginSpec, Tile
from hub_settings import store as hub_store
from hub_settings.models import AppSetting


def _tile(title, url_name, section="more", **kw):
    return Tile(title=title, url_name=url_name, icon="wifi/hub/icon.svg", section=section, **kw)


WIFI = PluginSpec(id="wifi", app="wifi", tiles=(_tile("WiFi", "hub_settings_location"),))
SPEAKERS = PluginSpec(id="speakers", app="speakers", tiles=(_tile("Speakers", "hub_settings_quick"),))
SECRET = PluginSpec(id="vault", app="vault", tiles=(_tile("Vault", "hub_settings_home", modes=ADMIN_ONLY),))
GUESTY = PluginSpec(id="guesty", app="guesty", tiles=(_tile("Guesty", "hub_settings_ha", modes=(GUEST,)),))
PLUGINS = (WIFI, SPEAKERS, SECRET, GUESTY)
URL = "/hub/api/home/layout/"


def ids(layout):
    return [[t["id"] for t in g["tiles"]] for g in layout["groups"]]


@override_settings(HUB_PLUGINS=PLUGINS)
class LayoutApiTests(TestCase):
    def setUp(self):
        hub_store.clear()
        self.addCleanup(hub_store.clear)
        self.admin = User.objects.create_user("admin", password="pw", is_staff=True)
        self.guest = User.objects.create_user("guest", password="pw")
        self.client.force_login(self.admin)

    def state(self):
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def post(self, body, client=None):
        return (client or self.client).post(URL, json.dumps(body), content_type="application/json")

    def body(self, state, edit=None):
        groups = [{"key": g["key"], "tiles": [dict(t) for t in g["tiles"]]} for g in state["layout"]["groups"]]
        if edit:
            edit(groups)
        return {"rev": state["rev"], "known": state["known"], "groups": groups}

    def stored(self):
        return AppSetting.objects.get(app_id="hub", key="home_layout").value

    # --- who may -----------------------------------------------------------------

    def test_only_an_active_admin_may_read_or_save(self):
        body = self.body(self.state())
        for who in (None, self.guest, User.objects.create_user("gone", password="pw", is_staff=True,
                                                             is_active=False)):
            client = Client()
            if who:
                client.force_login(who)
            with self.subTest(who=getattr(who, "username", "anonymous")):
                self.assertEqual(client.get(URL).status_code, 403)
                response = self.post(body, client)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json()["code"], "not_staff")
                # Only a session that has ended is told to sign in again (hub/reply.js).
                self.assertIs(response.json()["signed_in"], who is not None)
        self.assertFalse(AppSetting.objects.exists())

    def test_save_needs_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        self.assertEqual(self.post(self.body(self.state()), client).status_code, 403)
        self.assertFalse(AppSetting.objects.exists())

    def test_guest_home_page_sends_no_edit_code(self):
        client = Client()
        client.force_login(self.guest)
        page = client.get("/").content.decode()
        self.assertNotIn("hub-edit-data", page)
        self.assertNotIn("home_edit.js", page)
        # The browser's own long-press menu is off for everyone.
        self.assertIn("-webkit-touch-callout: none", page)
        admin_page = self.client.get("/").content.decode()
        self.assertIn('id="hub-edit-data"', admin_page)
        self.assertIn("home_edit.js", admin_page)
        self.assertIn('data-tile-id="wifi:hub_settings_location"', admin_page)

    def test_status_says_whether_the_viewer_may_edit(self):
        self.assertIs(self.client.get(reverse("hub_status")).json()["can_edit"], True)
        self.admin.is_staff = False
        self.admin.save()
        self.assertIs(self.client.get(reverse("hub_status")).json()["can_edit"], False)

    # --- saving --------------------------------------------------------------------

    def test_reorder_and_resize_are_saved(self):
        state = self.state()

        def edit(groups):
            tiles = groups[-1]["tiles"]
            tiles.reverse()
            tiles[0]["size"] = "l"
        response = self.post(self.body(state, edit))
        self.assertEqual(response.status_code, 200, response.content)
        d = response.json()
        self.assertNotEqual(d["rev"], state["rev"])
        self.assertEqual(d["rev"], layout_store.read()[1])
        mine = ids(self.body(state, edit))
        self.assertEqual([[i for i in g if i != "guesty:hub_settings_ha"] for g in ids(self.stored())], mine)
        self.assertEqual(ids(d["layout"]), mine)
        self.assertEqual(d["removed"], [])
        self.assertEqual(d["added"], [])

    def test_tiles_the_editor_cannot_see_keep_their_place(self):
        # A guest-only tile isn't on the admin's page but keeps its saved place and size.
        state = self.state()
        groups = [{"key": g["key"], "title": g["title"], "tiles": list(g["tiles"])} for g in state["layout"]["groups"]]
        groups[-1]["tiles"].insert(0, {"id": "guesty:hub_settings_ha", "size": "l"})
        layout_store.write(state["rev"], {"groups": groups})
        state = self.state()
        self.assertNotIn("guesty:hub_settings_ha", sum(ids(state["layout"]), []))
        response = self.post(self.body(state, lambda g: g[-1]["tiles"].reverse()))
        self.assertEqual(response.status_code, 200, response.content)
        last = self.stored()["groups"][-1]["tiles"]
        self.assertEqual(last[0], {"id": "guesty:hub_settings_ha", "size": "l"})
        # So does the lodge card, hidden or not, which the page posts like any tile.
        self.assertIn("hub:lodge", sum(ids(self.stored()), []))

    def test_bad_layouts_are_rejected(self):
        state = self.state()

        def tile(t):
            return lambda groups: groups[-1]["tiles"].append(t)

        def drop(groups):
            groups[-1]["tiles"].pop()

        cases = {
            "bad_shape": [
                lambda groups: groups[-1]["tiles"][0].update(size="xl"),
                lambda groups: groups[-1]["tiles"][0].update(size=None),
                lambda groups: groups[-1]["tiles"].append(dict(groups[-1]["tiles"][0])),
                lambda groups: groups[-1]["tiles"].append("x"),
                lambda groups: groups[-1].update(tiles={}),
                lambda groups: groups.clear(),
                lambda groups: groups[0].update(key="Bad Key"),
                lambda groups: groups.append(dict(groups[0], tiles=[])),
            ],
            "unknown_tile": [tile({"id": "never:installed", "size": "s"})],
            "missing_tile": [drop],
            "sections": [lambda groups: groups[0].update(title=" ")],
        }
        for code, edits in cases.items():
            for edit in edits:
                with self.subTest(code=code):
                    response = self.post(self.body(state, edit))
                    self.assertEqual(response.status_code, 400, response.content)
                    self.assertEqual(response.json()["code"], code)
        for raw in ("{nope", "[]", json.dumps({"groups": []}), json.dumps({"rev": 1, "known": "x", "groups": [{}]})):
            response = self.client.post(URL, raw, content_type="application/json")
            self.assertEqual(response.status_code, 400, raw)
        forged = self.body(state)
        forged["known"] = forged["known"][:-2] + "xx"
        self.assertEqual(self.post(forged).json()["code"], "bad_known")
        self.assertFalse(AppSetting.objects.exists())

    def test_a_stale_revision_is_a_conflict_with_the_current_layout(self):
        state = self.state()
        theirs = self.body(state, lambda groups: groups[-1]["tiles"].reverse())
        self.assertEqual(self.post(theirs).status_code, 200)
        stored = self.stored()
        mine = self.body(state, lambda groups: groups[-1]["tiles"][0].update(size="s"))
        response = self.post(mine)
        self.assertEqual(response.status_code, 409)
        d = response.json()
        self.assertEqual(d["code"], "conflict")
        self.assertEqual(d["rev"], layout_store.read()[1])
        self.assertEqual(ids(d["layout"]), ids(self.body(state, lambda g: g[-1]["tiles"].reverse())))
        self.assertEqual(self.stored(), stored)
        # Keep mine: the same draft against the new revision goes through.
        mine["rev"], mine["known"] = d["rev"], d["known"]
        self.assertEqual(self.post(mine).status_code, 200)

    def test_settings_and_home_screen_share_one_revision(self):
        state = self.state()
        groups = [{"key": g["key"], "title": g["title"], "tiles": g["tiles"]} for g in state["layout"]["groups"]]
        groups[-1]["title"] = "Renamed"
        response = self.client.post("/settings/home/", {"rev": state["rev"], "layout": json.dumps({"groups": groups})})
        self.assertEqual(response.status_code, 302)
        # The home screen's draft from before is now a conflict, never an overwrite.
        response = self.post(self.body(state))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["layout"]["groups"][-1]["title"], "Renamed")
        # And Settings can't overwrite a home screen save either.
        fresh = self.state()
        self.assertEqual(self.post(self.body(fresh, lambda g: g[-1]["tiles"].reverse())).status_code, 200)
        response = self.client.post("/settings/home/", {"rev": fresh["rev"], "_use_default": "1"})
        self.assertEqual(response.status_code, 409)
        self.assertTrue(AppSetting.objects.exists())

    def test_app_removed_mid_edit_is_dropped_and_new_ones_are_reported(self):
        state = self.state()
        new = PluginSpec(id="newapp", app="newapp", tiles=(_tile("New", "hub_settings_apps"),))
        with override_settings(HUB_PLUGINS=(WIFI, SECRET, GUESTY, new)):
            response = self.post(self.body(state))
            self.assertEqual(response.status_code, 200, response.content)
            d = response.json()
        self.assertEqual(d["removed"], ["speakers:hub_settings_quick"])
        self.assertEqual(d["added"], ["newapp:hub_settings_apps"])
        flat = sum(ids(self.stored()), [])
        self.assertNotIn("speakers:hub_settings_quick", flat)
        self.assertNotIn("speakers:hub_settings_quick", sum(ids(d["layout"]), []))
        # A tile that was never installed is still refused.
        bad = self.body(state, lambda g: g[-1]["tiles"].append({"id": "ghost:x", "size": "s"}))
        bad["rev"] = layout_store.read()[1]
        self.assertEqual(self.post(bad).json()["code"], "unknown_tile")

    def test_a_tile_installed_mid_edit_need_not_be_posted(self):
        state = self.state()
        new = PluginSpec(id="newapp", app="newapp", tiles=(_tile("New", "hub_settings_apps"),))
        with override_settings(HUB_PLUGINS=PLUGINS + (new,)):
            response = self.post(self.body(state))
            self.assertEqual(response.status_code, 200, response.content)
            self.assertIn("newapp:hub_settings_apps", sum(ids(response.json()["layout"]), []))


class FakeRemote:
    """A container app record the uninstall endpoint can find."""

    @staticmethod
    def make(app_id="speakers"):
        return AppInstall.objects.create(app_id=app_id, runtime=AppInstall.CONTAINER, port=9150,
                                         upstream="http://127.0.0.1:9250")


@override_settings(HUB_PLUGINS=PLUGINS)
class UninstallApiTests(TestCase):
    url = "/hub/api/home/uninstall/speakers/"

    def setUp(self):
        self.admin = User.objects.create_user("admin", password="pw", is_staff=True)
        self.guest = User.objects.create_user("guest", password="pw")
        FakeRemote.make()

    @patch("hub_settings.apps_views.uninstall_app")
    def test_only_an_admin_may_uninstall(self, uninstall):
        for who in (None, self.guest):
            client = Client()
            if who:
                client.force_login(who)
            self.assertEqual(client.post(self.url).status_code, 403)
            self.assertEqual(client.get(self.url).status_code, 403)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        self.assertEqual(client.post(self.url).status_code, 403)
        uninstall.assert_not_called()

    @patch("hub_settings.apps_views.uninstall_app", return_value={"purged_data": True})
    def test_uninstall_deletes_the_data_too(self, uninstall):
        self.client.force_login(self.admin)
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True, "purged_data": True})
        uninstall.assert_called_once_with("speakers", purge=True)

    @patch("hub_settings.apps_views.uninstall_app", return_value={"purged_data": False})
    def test_data_not_deleted_is_reported(self, uninstall):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(self.url).json()["purged_data"], False)

    def test_busy_while_another_operation_holds_the_app(self):
        from broker import leases

        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(self.url).json(), {"busy": False})
        lease = leases.acquire("speakers", "update")
        self.addCleanup(lease.release)
        self.assertEqual(self.client.get(self.url).json(), {"busy": True})
        with patch("broker.services.supervisor") as sup:
            response = self.client.post(self.url)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "busy")
        sup.uninstall.assert_not_called()
        self.assertTrue(AppInstall.objects.filter(app_id="speakers").exists())
        self.assertEqual(AppLease.objects.get().op, "update")

    def test_eligibility_is_checked_again_under_the_lease(self):
        """What changed between the request's first look and taking the lease wins."""
        from broker import jobs, leases

        self.client.force_login(self.admin)
        self.addCleanup(jobs.clear)
        record = lambda: AppInstall.objects.filter(app_id="speakers")  # noqa: E731

        def job_started():
            jobs._jobs["speakers"] = {"label": "Updating", "state": jobs.RUNNING, "error": "",
                                      "ended": 0.0, "info": {}}

        cases = {
            "uninstalled meanwhile": (lambda: record().delete(), 404, "not_installed"),
            "now an external app": (lambda: record().update(runtime=AppInstall.EXTERNAL), 404, "not_installed"),
            "a job started meanwhile": (job_started, 409, "busy"),
        }
        real = leases.acquire
        for name, (meanwhile, status, code) in cases.items():
            with self.subTest(name):
                jobs.clear()
                AppInstall.objects.all().delete()
                FakeRemote.make()

                def acquire(app_id, op, meanwhile=meanwhile):
                    meanwhile()  # lands just before the lease is ours
                    return real(app_id, op)

                with patch("broker.leases.acquire", side_effect=acquire), \
                        patch("broker.services.supervisor") as sup, \
                        patch("appliances.remove.finish_pending") as finish_pending:
                    response = self.client.post(self.url)
                self.assertEqual(response.status_code, status, response.content)
                self.assertEqual(response.json()["code"], code)
                sup.delete_app.assert_not_called()
                finish_pending.assert_not_called()
                self.assertFalse(AppLease.objects.exists())

    def test_a_failed_delete_is_reported_and_keeps_the_app(self):
        # Through the real endpoint and services.uninstall: the supervisor refuses the delete.
        from broker import supervisor

        self.client.force_login(self.admin)
        with patch.object(supervisor, "delete_app", side_effect=supervisor.SupervisorError("disk busy")) as delete, \
                patch.object(supervisor, "get_app", return_value={"status": "installed"}), \
                patch("appliances.remove.finish_pending"):
            response = self.client.post(self.url)
        self.assertEqual(response.status_code, 502, response.content)
        self.assertEqual(response.json()["code"], "failed")
        self.assertIn("disk busy", response.json()["detail"])
        delete.assert_called_once_with("speakers", purge_data=True)
        self.assertTrue(AppInstall.objects.filter(app_id="speakers").exists())
        self.assertFalse(AppLease.objects.exists())
        # Nothing is stuck: a second try goes through.
        with patch.object(supervisor, "delete_app", return_value={"deleted": "speakers", "purged_data": True}), \
                patch("appliances.remove.finish_pending"):
            response = self.client.post(self.url)
        self.assertEqual(response.json(), {"ok": True, "purged_data": True})
        self.assertFalse(AppInstall.objects.filter(app_id="speakers").exists())

    def test_unknown_app_is_404(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post("/hub/api/home/uninstall/nope/").status_code, 404)
        self.assertEqual(self.client.get("/hub/api/home/uninstall/nope/").status_code, 404)
