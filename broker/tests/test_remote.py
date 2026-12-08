import copy
import json
import logging
import time
from unittest import mock

import requests
from bdh_sdk.identity import verify
from django.core.cache import cache
from django.test import TestCase, override_settings

from broker import lifecycle, remote
from broker.tokens import token_for
from hub import modes, provides, status

from .base import TEST_IMAGE, make_install, manifest, open_to_guests, reset_broker, supervisor_runs_installs
from broker.tests.base import save_all

STATUS = {"text": "2 cameras", "level": "info",
          "rows": [{"id": "front", "title": "Front", "detail": "", "image": "/cameras/snap/front.jpg",
                    "dimmed": False, "actions": [{"id": "snap", "icon": "fas fa-camera", "label": "Snap",
                                                   "primary": True}]}]}
SHORTCUTS = [{"id": "lights", "title": "Lights", "icon": "fas fa-lightbulb", "order": 1,
              "modes": ["admin", "guest"]}]


class FakeApp:
    """Stands in for the app's runtime behind ``requests.request``."""

    def __init__(self, install, replies=None):
        self.token = token_for(install)
        self.replies = replies or {}
        self.calls = []

    def __call__(self, method, url, data=None, headers=None, timeout=None):
        path = url.split("9201", 1)[1]
        headers = dict(headers or {})
        assert verify(self.token, method, path, headers, body=data or b"") is not None, "bad signature"
        body = json.loads(data) if data else None
        self.calls.append((method, path, body))
        resp = mock.Mock(status_code=200)
        if path == "/_bdh/manifest":
            resp.json.return_value = copy.deepcopy(self.replies.get("manifest"))
        else:
            resp.json.return_value = {"result": copy.deepcopy(self.replies.get(body["hook"]))}
        return resp


@override_settings(HUB_PLUGINS=())
class RemoteSpecTests(TestCase):
    def setUp(self):
        open_to_guests(self)
        reset_broker()
        cache.clear()
        self.addCleanup(reset_broker)
        self.install = make_install()

    def spec(self):
        return remote.spec_for("cams")

    def test_spec_from_manifest(self):
        spec = self.spec()
        self.assertTrue(spec.remote)
        self.assertEqual(spec.prefix, "apps/cams/")
        self.assertEqual([t.url for t in spec.tiles], ["/apps/cams/cameras/"])
        self.assertEqual(spec.tiles[0].icon, "/apps/cams/_raw/static/cams/icon.png")
        self.assertEqual(spec.status, "remote:cams:status")
        self.assertIsNone(spec.stay)
        self.assertEqual([p.url for p in spec.settings_pages], ["/apps/cams/cameras/setup/"])
        self.assertEqual([s.key for s in spec.settings], ["grid", "speaker"])

    def test_catalog_has_remote_tile(self):
        lodge = modes._catalog("guest")["lodge"]
        tile = next(t for t in lodge if t["plugin"] == "cams")
        self.assertEqual(tile["id"], "cams:cameras:index")
        self.assertEqual(tile["url"], "/apps/cams/cameras/")
        self.assertEqual(tile["icon_on"], "")
        self.assertFalse(any("evil" in t["url"] for t in lodge))

    def test_tile_modes_are_roles_and_unknown_names_hide_the_tile(self):
        def shown(mode):
            return any(t["plugin"] == "cams" for t in modes._catalog(mode).get("lodge", ()))

        m = manifest()
        # The pre-0.57 names are no longer translated: a tile listing only them is shown to nobody.
        for listed, guest, admin in ((["admin"], False, True), (["guest"], True, False), (None, True, True),
                                     (["owner"], False, False), (["dashboard"], False, False)):
            m["tiles"][0]["modes"] = listed
            self.install.manifest = m
            save_all(self.install)
            remote.installs_changed()
            self.assertEqual((shown("guest"), shown("admin")), (guest, admin), listed)

    def test_identity_sends_roles(self):
        from django.contrib.auth.models import AnonymousUser, User

        from broker import visitor

        anon, staff = AnonymousUser(), User(username="a", is_staff=True)
        self.assertEqual(visitor.identity(anon, "guest", "", "hub.local")["mode"], "guest")
        self.assertEqual(visitor.identity(anon, "guest", "abc123", "hub.local")["mode"], "guest")
        self.assertEqual(visitor.identity(staff, "admin", "", "hub.local")["mode"], "admin")

    def test_tile_icon_on_from_manifest(self):
        m = manifest()
        m["tiles"][0]["icon_on"] = "cams/icon-on.svg"
        self.install.manifest = m
        save_all(self.install)
        remote.installs_changed()
        self.assertEqual(self.spec().tiles[0].icon_on, "/apps/cams/_raw/static/cams/icon-on.svg")
        tile = next(t for t in modes._catalog("guest")["lodge"] if t["plugin"] == "cams")
        self.assertEqual(tile["icon_on"], "/apps/cams/_raw/static/cams/icon-on.svg")

    def test_disabled_app_disappears(self):
        self.assertIsNotNone(self.spec())
        self.install.enabled = False
        save_all(self.install)
        self.assertIsNone(self.spec())

    def test_clash_with_in_process_app_is_ignored(self):
        local = mock.Mock(id="cams", tiles=())
        with override_settings(HUB_PLUGINS=(local,)):
            remote.installs_changed()
            self.assertEqual(modes.plugins(), (local,))

    def test_status_and_shortcuts_pass_through_converters(self):
        app = FakeApp(self.install, {"status": STATUS, "shortcuts": SHORTCUTS})
        with mock.patch("broker.remote.requests.request", side_effect=app):
            data = status.home_data("guest")
        got = data["status"]["cams"]
        self.assertEqual(got["text"], "2 cameras")
        self.assertEqual(got["rows"][0]["image"], "/apps/cams/_raw/cameras/snap/front.jpg")
        self.assertEqual(got["rows"][0]["actions"], STATUS["rows"][0]["actions"])
        self.assertEqual([sc["id"] for sc in data["shortcuts"]], ["lights"])
        hooks = {body["hook"]: body for _m, _p, body in app.calls}
        # Roles only, with or without a stay in progress.
        self.assertEqual(hooks["status"]["mode"], "guest")

    def test_run_shortcut_and_action(self):
        app = FakeApp(self.install, {"status": STATUS, "shortcuts": SHORTCUTS,
                                     "run_shortcut": "Done", "run_action": "Snapped"})
        with mock.patch("broker.remote.requests.request", side_effect=app):
            self.assertEqual(status.run_shortcut("cams", "lights", "guest"), "Done")
            self.assertEqual(status.run_action("cams", "front", "snap", "guest"), "Snapped")
            with self.assertRaises(status.ActionNotFound):
                status.run_action("cams", "front", "nope", "guest")
        bodies = [b for _m, _p, b in app.calls]
        self.assertIn({"hook": "run_shortcut", "shortcut_id": "lights"}, bodies)
        self.assertIn({"hook": "run_action", "row_id": "front", "action_id": "snap", "mode": "guest"}, bodies)

    def test_tools_list_and_run_through_the_gateway(self):
        from hub import tools
        from hub_settings.models import AppSetting

        AppSetting.objects.create(app_id="hub", key="assistant_apps", value=["cams"])
        self.install.manifest = manifest(hooks=["tools", "run_tool"])
        save_all(self.install)
        remote.installs_changed()
        reply = [{"id": "snap", "title": "Snap", "description": "Take a snapshot.", "params": {},
                  "modes": ["guest"], "confirm": False, "readonly": False}]
        app = FakeApp(self.install, {"tools": reply, "run_tool": {"saved": 1}})
        with mock.patch("broker.remote.requests.request", side_effect=app), \
                mock.patch("hub.status.current_stay", return_value=object()):
            self.assertIn("cams__snap", [t["name"] for t in tools.listing("guest")])
            self.assertNotIn("cams__snap", [t["name"] for t in tools.listing("admin")])
            session = {"sid": "s1", "kind": "voice", "app": "x", "display": ""}
            self.assertEqual(tools.call(session, "cams__snap", {}), {"ok": True, "result": {"saved": 1}})
        self.assertIn({"hook": "run_tool", "tool_id": "snap", "args": {}, "mode": "guest"},
                      [b for _m, _p, b in app.calls])

    def test_tool_error_message_reaches_the_model(self):
        from bdh_sdk.tools import ToolError

        resp = mock.Mock(status_code=422)
        resp.json.return_value = {"error": "tool_error", "message": "The hot tub is offline"}
        with mock.patch("broker.remote.requests.request", return_value=resp):
            with self.assertRaisesMessage(ToolError, "The hot tub is offline"):
                remote.call_hook("cams", "run_tool", tool_id="x", args={})
            with self.assertRaises(remote.RemoteError):
                remote.call_hook("cams", "run_action", row_id="r", action_id="a")

    def test_failing_app_is_skipped(self):
        with mock.patch("broker.remote.requests.request", return_value=mock.Mock(status_code=500)):
            data = status.home_data("guest")
        self.assertNotIn("cams", data["status"])

    def test_dynamic_setting_options(self):
        app = FakeApp(self.install, {"setting_options": [["a", "Kitchen"], ["b", "Deck"]]})
        speaker = next(s for s in self.spec().settings if s.key == "speaker")
        with mock.patch("broker.remote.requests.request", side_effect=app):
            self.assertEqual(speaker.options, (("a", "Kitchen"), ("b", "Deck")))
        self.assertEqual(app.calls[0][2], {"hook": "setting_options", "key": "speaker"})


class SleepingAppTests(TestCase):
    """On-demand apps stay asleep for tile polls and show their last results. A status line older than the
    app's ``wake_every``, or none at all, asks ``broker.wake`` for a (conditional) wake instead of starting it
    from the poll (M8 r1 H3: hub/tests/test_role_status.py SleepingStatusTests runs that wake end to end)."""

    def setUp(self):
        open_to_guests(self)
        reset_broker()
        cache.clear()
        self.addCleanup(reset_broker)
        self.install = make_install(runtime="container", lifecycle="on_demand",
                                    manifest=manifest(wake_every=3600), manifest_image=TEST_IMAGE)
        supervisor_runs_installs(self)
        self.app = FakeApp(self.install, {"status": STATUS, "shortcuts": SHORTCUTS, "run_shortcut": "Done"})
        self.awake = True
        self.starts = 0
        patches = [
            mock.patch("broker.remote.requests.request", side_effect=self.request),
            mock.patch("broker.supervisor.enabled", return_value=True),
            mock.patch("broker.supervisor.start", side_effect=self.start),
        ]
        self.asked = []
        patches.append(mock.patch("hub.status._ask_wake", side_effect=self.asked.append))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def request(self, *args, **kwargs):
        if not self.awake:
            raise requests.ConnectionError("refused")
        return self.app(*args, **kwargs)

    def start(self, app_id, wait=False, if_desired=None, not_after=None):
        self.starts += 1
        self.conditions = getattr(self, "conditions", []) + [if_desired]
        self.awake = True
        return {"healthy": True}

    def hub_wakes_it(self):
        """What ``broker.wake`` does once it has started the app: read its status again."""
        self.start("cams", if_desired="idle")
        status.pull("cams")

    def poll(self):
        cache.delete(status._fresh_key("status", "cams", "guest"))
        return status.home_data("guest")["status"].get("cams")

    def test_asleep_serves_last_result_without_waking(self):
        self.poll()
        self.awake = False
        got = self.poll()
        self.assertEqual(got["text"], "2 cameras")
        self.assertFalse(got["stale"])
        self.assertEqual(self.starts, 0)

    def test_asks_for_a_wake_once_last_result_is_older_than_wake_every(self):
        self.poll()
        self.awake = False
        key = status._last_key("status", "cams", "guest")
        cache.set(key, {**cache.get(key), "updated": time.time() - 3601})
        got = self.poll()
        self.assertEqual(self.starts, 0)  # not from the poll
        self.assertEqual(self.asked, ["cams"])
        self.assertTrue(got["stale"])
        self.assertEqual(got["text"], "2 cameras")
        self.hub_wakes_it()
        self.assertFalse(self.poll()["stale"])

    def test_asks_for_a_wake_when_nothing_cached(self):
        self.awake = False
        self.assertIsNone(self.poll())
        self.assertEqual(self.asked, ["cams"])
        # The homepage's shortcuts read may have started it, on condition only; the status read never does.
        self.assertEqual(set(getattr(self, "conditions", [])) - {"idle"}, set())
        self.awake = False
        self.hub_wakes_it()
        self.assertEqual(self.poll()["text"], "2 cameras")

    def test_last_result_outlives_wake_every(self):
        hook = status._resolve("remote:cams:status")
        self.assertEqual(status._keep_for(hook), status.LAST_GOOD_TTL)
        self.install.manifest = manifest(wake_every=12 * 3600)
        save_all(self.install)
        self.assertEqual(status._keep_for(hook), 13 * 3600)
        self.install.lifecycle = "always"
        save_all(self.install)
        self.assertEqual(status._keep_for(hook), status.LAST_GOOD_TTL)

    def test_shortcut_wakes_it(self):
        """Listing its shortcuts may wake it, on condition only (an admin's stop stands)."""
        self.awake = False
        self.assertEqual(status.run_shortcut("cams", "lights", "guest"), "Done")
        self.assertEqual(self.starts, 1)
        self.assertEqual(self.conditions, ["idle"])

    def test_stopped_app_is_never_connected_to(self):
        # A stopped container's address hangs until the connect timeout (seconds
        # per wake), so the hub asks the supervisor instead of trying it.
        tried = []

        def request(*args, **kwargs):
            if not self.awake:
                tried.append(args)
            return self.request(*args, **kwargs)

        # The status hook alone (home_data also runs the shortcuts hook, and both
        # may wake the app at once), on the hook pool: it closes its thread's DB connection.
        job = status._status_job(next(s for s in status.plugins() if s.id == "cams"), "guest")

        def tile():
            return status._executor.submit(status._run_hook, *job).result()["value"]

        running = mock.patch("broker.supervisor.get_app", side_effect=lambda _id: {"running": self.awake})
        with running as get_app, mock.patch("broker.remote.requests.request", side_effect=request):
            self.awake = False
            with self.assertRaises(status.NoStatus):  # nothing cached: the hub's wake is asked for
                tile()
            self.assertEqual((self.starts, self.asked), (0, ["cams"]))
            self.start("cams", if_desired="idle")  # the hub's wake
            self.assertEqual(tile()["text"], "2 cameras")
            asks = get_app.call_count
            tile()  # just seen running: no need to ask
            self.assertEqual(get_app.call_count, asks)
            lifecycle.forget("cams")
            self.awake = False
            self.assertEqual(tile()["text"], "2 cameras")  # recent result: it stays asleep
            self.assertEqual(self.starts, 1)
        self.assertEqual(tried, [])

    def test_always_on_app_is_still_woken(self):
        self.install.lifecycle = "always"
        save_all(self.install)
        remote.installs_changed()
        self.awake = False
        self.assertEqual(self.poll()["text"], "2 cameras")
        self.assertGreaterEqual(self.starts, 1)

    def make_tileless(self):
        self.install.manifest = manifest(wake_every=3600, tiles=[], hooks=["status"])
        save_all(self.install)
        remote.installs_changed()

    def test_tileless_app_is_woken_by_the_waker(self):
        from hub import waker

        self.make_tileless()
        self.awake = False
        # The homepage never polls an app without a tile...
        self.assertIsNone(self.poll())
        self.assertEqual((self.starts, self.asked), (0, []))
        # ...so the waker does: it asks the hub's (conditional) wake.
        self.assertEqual(waker.tick(), ["cams"])
        self.assertEqual((self.starts, self.asked), (0, ["cams"]))

    def test_waker_lets_tileless_app_sleep_until_wake_every(self):
        from hub import waker

        self.make_tileless()
        waker.tick()
        self.awake = False
        cache.delete(status._fresh_key("status", "cams"))
        waker.tick()
        self.assertEqual(self.starts, 0)
        key = status._last_key("status", "cams")
        cache.set(key, {**cache.get(key), "updated": time.time() - 3601})
        cache.delete(status._fresh_key("status", "cams"))
        waker.tick()
        self.assertEqual((self.starts, self.asked), (0, ["cams"]))

    def test_waker_skips_apps_with_tiles(self):
        from hub import waker

        self.awake = False
        self.assertEqual(waker.tick(), [])
        self.assertEqual(self.starts, 0)


def _tool(tool_id):
    return {"id": tool_id, "title": tool_id.title(), "description": f"{tool_id} things.", "params": {},
            "modes": ["admin", "guest"], "confirm": False, "readonly": False}


@override_settings(HUB_PLUGINS=())
class UpgradeTests(TestCase):
    """Nothing the hub cached about an app (tools, status, last good results)
    outlives an install, update or uninstall, even one done by another
    process (``app_autoupdate``) while the app is slow, asleep or failing."""

    OLD = [_tool("heat")]
    NEW = [_tool("heat"), _tool("heaters")]

    def setUp(self):
        open_to_guests(self)
        from hub import tools
        from hub_settings.models import AppSetting

        reset_broker()
        cache.clear()
        tools.forget()
        self.addCleanup(reset_broker)
        self.addCleanup(tools.forget)
        AppSetting.objects.create(app_id="hub", key="assistant_apps", value=["cams"])
        hooks = ["status", "tools", "run_tool"]
        self.install = make_install(runtime="container", lifecycle="on_demand",
                                    manifest=manifest(hooks=hooks), version="1.2.0", manifest_image=TEST_IMAGE)
        supervisor_runs_installs(self)
        self.hooks = hooks
        self.replies = {"tools": self.OLD, "status": {"text": "old", "level": "info"}}
        self.delay, self.failing, self.awake, self.starts = 0, False, True, 0
        patches = [
            mock.patch("broker.remote.requests.request", side_effect=self.request),
            mock.patch("broker.supervisor.enabled", return_value=True),
            mock.patch("broker.supervisor.start", side_effect=self.start),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def request(self, method, url, data=None, headers=None, timeout=None):
        if not self.awake:
            raise requests.ConnectionError("refused")
        time.sleep(self.delay)
        if self.failing:
            return mock.Mock(status_code=500)
        body = json.loads(data) if data else {}
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {"result": copy.deepcopy(self.replies.get(body.get("hook")))}
        return resp

    def start(self, app_id, wait=False, if_desired=None, not_after=None):
        self.starts += 1
        self.awake = True
        return {"healthy": True}

    def names(self, mode="guest"):
        from hub import tools

        return sorted(t["name"] for t in tools.listing(mode) if t["name"].startswith("cams__"))

    def upgrade(self):
        """What another process's ``app_autoupdate`` does: no signal reaches this one."""
        from broker.models import AppInstall
        from django.utils import timezone

        AppInstall.objects.filter(pk=self.install.pk).update(
            version="1.3.0", manifest=manifest(hooks=self.hooks, version="1.3.0"), updated=timezone.now())
        self.replies = {"tools": self.NEW, "status": {"text": "new", "level": "info"}}

    def test_next_listing_after_an_upgrade_has_the_new_tools_while_the_app_is_slow(self):
        self.assertEqual(self.names(), ["cams__heat"])
        self.upgrade()
        self.delay = 1.0  # longer than REFRESH_GRACE: the old list would have been served
        self.assertEqual(self.names(), ["cams__heat", "cams__heaters"])

    def test_old_tools_are_never_served_after_an_upgrade(self):
        self.assertEqual(self.names(), ["cams__heat"])
        self.upgrade()
        self.failing = True
        self.assertEqual(self.names(), [])

    def test_upgraded_app_asleep_is_woken_for_its_new_tools(self):
        self.assertEqual(self.names(), ["cams__heat"])
        self.upgrade()
        self.awake = False
        self.assertEqual(self.names(), ["cams__heat", "cams__heaters"])
        self.assertEqual(self.starts, 1)

    def test_rewarm_after_an_upgrade_keeps_the_new_tools_through_failures(self):
        from hub import tools
        from hub_settings import store

        tools.warm()
        self.assertEqual(self.names(), ["cams__heat"])
        # Run every 30 s: one query, and no settings read that would keep
        # hub_settings.store's cache warm (hiding other processes' writes).
        with self.assertNumQueries(1):
            store.clear()
            self.assertIsNone(tools.warm_if_changed())
        self.upgrade()
        self.assertEqual(tools.warm_if_changed(), {"guest": []})
        self.failing = True
        cache.clear()  # every fresh entry expired; only the remembered list is left
        self.assertEqual(self.names(), ["cams__heat", "cams__heaters"])

    def test_uninstalled_app_tools_disappear_at_once(self):
        from broker.models import AppInstall
        from django.db.models.signals import post_delete

        self.assertEqual(self.names(), ["cams__heat"])
        with mock.patch.object(post_delete, "send"):
            AppInstall.objects.filter(pk=self.install.pk).delete()
        self.assertEqual(self.names(), [])

    def test_status_last_good_does_not_outlive_an_upgrade(self):
        self.assertEqual(status.home_data("guest")["status"]["cams"]["text"], "old")
        self.upgrade()
        remote.installs_changed()
        self.failing = True
        self.assertNotIn("cams", status.home_data("guest")["status"])


class ManifestFetchTests(TestCase):
    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)

    def test_fetch_saves_manifest_and_requested_permissions(self):
        install = make_install(manifest={"id": "cams"}, requested=[])
        install.manifest = None
        save_all(install)
        app = FakeApp(install, {"manifest": manifest(permissions=["alerts", "speakers"], memory_mb=128)})
        with mock.patch("broker.remote.requests.request", side_effect=app):
            got = remote.fetch_manifest(install)
        self.assertEqual(got["id"], "cams")
        install.refresh_from_db()
        self.assertEqual(install.requested_permissions, ["alerts", "speakers"])
        self.assertEqual(install.memory_mb, 128)
        self.assertIsNotNone(install.manifest_fetched_at)

    def test_wrong_id_rejected(self):
        install = make_install()
        app = FakeApp(install, {"manifest": manifest(id="other")})
        with mock.patch("broker.remote.requests.request", side_effect=app):
            with self.assertRaises(remote.RemoteError):
                remote.fetch_manifest(install)


@override_settings(HUB_PLUGINS=())
class StaleManifestTests(TestCase):
    """After an upgrade the old manifest keeps serving until the new one arrives."""

    def setUp(self):
        reset_broker()
        cache.clear()
        self.addCleanup(reset_broker)
        self.install = make_install(version="2.0.0", manifest=manifest(version="1.0.0"))

    def test_stale_manifest_still_serves_and_is_refetched(self):
        app = FakeApp(self.install, {"manifest": manifest(version="2.0.0", name="Cams 2")})
        with mock.patch("broker.remote.requests.request", side_effect=app):
            spec = remote.spec_for("cams")
        self.assertIsNotNone(spec)
        self.assertEqual([c[1] for c in app.calls], ["/_bdh/manifest"])
        self.install.refresh_from_db()
        self.assertTrue(self.install.manifest_current)

    def test_failed_refetch_keeps_old_spec_and_retries_sooner(self):
        with mock.patch("broker.remote.requests.request", side_effect=requests.ConnectionError("refused")) as req:
            self.assertIsNotNone(remote.spec_for("cams"))
            self.assertIsNotNone(remote.spec_for("cams"))
            self.assertEqual(req.call_count, 1)  # cached, and gated per app
            later = time.monotonic() + remote.STALE_RETRY + 1
            with mock.patch("broker.remote.time.monotonic", return_value=later):
                self.assertIsNotNone(remote.spec_for("cams"))
            self.assertEqual(req.call_count, 2)
        self.install.refresh_from_db()
        self.assertEqual(self.install.manifest["version"], "1.0.0")

    def test_current_manifest_is_not_refetched(self):
        self.install.manifest = manifest(version="2.0.0")
        save_all(self.install)
        with mock.patch("broker.remote.requests.request") as req:
            later = time.monotonic() + remote.STALE_RETRY + 1
            self.assertIsNotNone(remote.spec_for("cams"))
            with mock.patch("broker.remote.time.monotonic", return_value=later):
                self.assertIsNotNone(remote.spec_for("cams"))
        req.assert_not_called()


@override_settings(HUB_PLUGINS=())
class StoppedStaleManifestTests(TestCase):
    """A stopped on-demand app whose stored manifest isn't its live image's
    (a rebuild while it slept): the hub doesn't wake it for the manifest,
    says so once instead of every retry, retries at a bounded rate, and
    fetches it promptly once the app runs (#525)."""

    OLD, NEW, NEWER = "img-old", "img-new", "img-newer"

    def setUp(self):
        reset_broker()
        cache.clear()
        self.addCleanup(reset_broker)
        self.install = make_install(runtime="container", lifecycle="on_demand", version="1.0.0",
                                    manifest=manifest(version="1.0.0"), manifest_image=self.OLD)
        self.image, self.running, self.checks = self.NEW, False, 0
        self.app = FakeApp(self.install, {"manifest": manifest(version="1.0.0", name="Cams rebuilt")})
        self.now = time.monotonic()
        patches = [
            mock.patch("broker.supervisor.enabled", return_value=True),
            mock.patch("broker.supervisor.get_app", side_effect=self.get_app),
            mock.patch("broker.supervisor.start", side_effect=AssertionError("woken for its manifest")),
            mock.patch("hub.guest_access.supervisor_views", side_effect=lambda: {"cams": self.view()}),
            mock.patch("broker.remote.requests.request", side_effect=self.app),
            mock.patch("broker.remote.time.monotonic", side_effect=lambda: self.now),
            mock.patch("broker.lifecycle.time.monotonic", side_effect=lambda: self.now),
            mock.patch("broker.remote.verify_later"),  # its background fetch is tested elsewhere
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def view(self):
        return {"app_id": "cams", "status": "installed", "installed_version": "1.0.0",
                "image": self.image, "upgrade_stage": None, "running": self.running}

    def get_app(self, app_id):
        self.checks += 1
        return self.view()

    def load_for(self, seconds, step=1.0):
        """``remote._load`` every ``step`` seconds for ``seconds`` (what the hub's
        homepage polls and hooks do while the manifest is stale)."""
        end = self.now + seconds
        while self.now < end:
            remote._load(set())
            self.now += step

    def records(self, logs):
        return [r for r in logs.records if "cams" in r.getMessage()]

    def test_a_stopped_app_logs_once_across_many_retries(self):
        with self.assertLogs("broker.remote", level="DEBUG") as logs:
            self.load_for(30 * 60)  # 30 minutes: 180 STALE_RETRY windows
        loud = [r for r in self.records(logs) if r.levelno >= logging.INFO]
        self.assertEqual(len(loud), 1, [r.getMessage() for r in loud])
        self.assertLess(loud[0].levelno, logging.WARNING)
        self.assertIn("stopped", loud[0].getMessage())
        self.assertEqual(self.app.calls, [])  # never reached, never woken

    def test_retries_of_a_stopped_app_are_bounded(self):
        with mock.patch("broker.remote.fetch_manifest", wraps=remote.fetch_manifest) as fetch:
            self.load_for(30 * 60)
        # At most about once a minute (the app is never woken for it).
        self.assertLessEqual(fetch.call_count, 31)
        self.assertGreaterEqual(fetch.call_count, 29)
        # Each try only asks the supervisor (twice: the image, then running).
        self.assertLessEqual(self.checks, 2 * fetch.call_count)

    def test_it_refreshes_once_it_runs_and_a_later_stop_logs_again(self):
        self.load_for(5 * 60)
        # The hub sees it up (a broker call, a page visit starting it).
        self.running = True
        lifecycle.seen(self.install)
        remote._load(set())
        self.assertEqual([c[1] for c in self.app.calls], ["/_bdh/manifest"])
        self.install.refresh_from_db()
        self.assertEqual(self.install.manifest_image, self.NEW)
        self.assertTrue(self.install.manifest_current)

        # Rebuilt again while asleep: stopped, stale once more -> told once more.
        self.running, self.image = False, self.NEWER
        self.now += lifecycle.RUNNING_TTL + 1
        with self.assertLogs("broker.remote", level="INFO") as logs:
            self.load_for(10 * 60)
        self.assertEqual(len(self.records(logs)), 1, [r.getMessage() for r in logs.records])

    def test_a_start_the_hub_does_not_see_is_picked_up_within_a_minute(self):
        self.load_for(5 * 60)
        self.running = True  # the supervisor started it (a scheduled wake, say)
        self.load_for(61)
        self.install.refresh_from_db()
        self.assertEqual(self.install.manifest_image, self.NEW)

    def test_seeing_it_up_refreshes_the_cached_specs_at_once(self):
        remote.remote_specs()
        self.assertEqual(remote._installs["cams"].manifest_image, self.OLD)
        self.running = True
        lifecycle.seen(self.install)
        remote.remote_specs()  # same instant: no cache expiry involved
        self.assertEqual([c[1] for c in self.app.calls], ["/_bdh/manifest"])
        self.assertEqual(remote._installs["cams"].manifest_image, self.NEW)

    def test_a_running_app_whose_fetch_fails_still_warns_every_retry(self):
        self.running = True
        lifecycle.seen(self.install)
        self.app.replies["manifest"] = manifest(id="other")
        with self.assertLogs("broker.remote", level="WARNING") as logs:
            self.load_for(5 * remote.STALE_RETRY, step=remote.STALE_RETRY)
        self.assertEqual(len(self.records(logs)), 5)

    # --- overlaps and resets (review of #525) ---

    def fetches(self):
        return [c for c in self.app.calls if c[1] == "/_bdh/manifest"]

    def test_an_overlapping_load_does_not_log_the_stop_twice(self):
        """A second load runs while the first one's slow try is in flight
        (here: inside it, after the retry interval has passed)."""
        real_ready, nested = remote._ready, []

        def slow_ready(install, wake):
            if not nested:
                nested.append(1)
                self.now += remote.STALE_RETRY + 1
                remote._load(set())
            return real_ready(install, wake)

        with mock.patch("broker.remote._ready", side_effect=slow_ready), \
                self.assertLogs("broker.remote", level="DEBUG") as logs:
            remote._load(set())
            self.load_for(5 * 60)
        loud = [r for r in self.records(logs) if r.levelno >= logging.INFO]
        self.assertEqual(len(loud), 1, [r.getMessage() for r in loud])

    def test_seen_up_while_a_stopped_answer_is_in_flight_wins(self):
        """The app is seen up between the supervisor's "stopped" and its
        handling: that older answer must not start the minute's backoff."""
        real_ready = remote._ready

        def raced_ready(install, wake):
            try:
                return real_ready(install, wake)
            except remote._NotRunning:
                self.running = True
                lifecycle.seen(self.install)
                raise

        with mock.patch("broker.remote._ready", side_effect=raced_ready):
            remote._load(set())
        self.assertEqual(self.fetches(), [])
        self.now += remote.STALE_RETRY + 1  # well before a minute
        remote._load(set())
        self.assertEqual(len(self.fetches()), 1)
        self.install.refresh_from_db()
        self.assertEqual(self.install.manifest_image, self.NEW)

    def test_specs_thrown_away_during_a_load_are_not_cached_by_it(self):
        def get_app(app_id):
            remote.installs_changed()  # e.g. another app saved meanwhile
            return self.view()

        with mock.patch("broker.supervisor.get_app", side_effect=get_app):
            remote.remote_specs()
        self.assertIsNone(remote._specs)

    def test_an_unrelated_save_or_verify_keeps_the_stopped_backoff(self):
        remote._load(set())  # stopped: told once
        other = mock.Mock(app_id="other", enabled=True)
        with mock.patch("broker.remote.fetch_manifest", wraps=remote.fetch_manifest) as fetch, \
                self.assertNoLogs("broker.remote", level="INFO"):
            self.now += 15
            remote.installs_changed(instance=other)  # app B saved
            remote.installs_changed()  # app B verified in the background
            self.load_for(30)  # still inside the minute
        self.assertEqual(fetch.call_count, 0)

    def test_a_change_to_the_stopped_app_itself_retries_and_tells_again(self):
        remote._load(set())
        self.now += 15
        remote.installs_changed(instance=self.install)
        with mock.patch("broker.remote.fetch_manifest", wraps=remote.fetch_manifest) as fetch, \
                self.assertLogs("broker.remote", level="INFO") as logs:
            remote._load(set())
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(len(self.records(logs)), 1)

    def test_a_page_visit_that_finds_it_already_up_refreshes_it(self):
        """The proxy's start check finds it running (started elsewhere): that
        counts as seeing it up, before the stopped backoff is over."""
        import asyncio

        remote.remote_specs()  # stopped: cached, backing off
        self.running = True
        with mock.patch("broker.supervisor.aactivity", side_effect=self.aactivity), \
                mock.patch("broker.supervisor.astart", side_effect=AssertionError("restarted")):
            self.assertTrue(asyncio.run(lifecycle.ensure_running(self.install, hold=5)))
        remote.remote_specs()  # same instant
        self.assertEqual(len(self.fetches()), 1)
        self.assertEqual(remote._installs["cams"].manifest_image, self.NEW)

    async def aactivity(self, app_id):
        return {"running": self.running}

    # --- second review of #525 ---

    def test_an_older_stopped_answer_does_not_override_a_newer_try(self):
        """Try A finds it stopped, but before A records that, try B (claimed
        after A's retry interval) fails another way. B is newer: A's older
        answer must not start the minute's backoff or log the stop."""
        real_ready, tries = remote._ready, []

        def ready(install, wake):
            tries.append(self.now)
            if len(tries) == 1:
                try:
                    return real_ready(install, wake)
                except remote._NotRunning:
                    self.now += remote.STALE_RETRY + 1
                    remote._load(set())  # B, finishing first
                    raise
            raise requests.ConnectionError("no answer")  # a stop that isn't confirmed

        with mock.patch("broker.remote._ready", side_effect=ready), \
                self.assertLogs("broker.remote", level="DEBUG") as logs:
            remote._load(set())
            self.assertEqual(len(tries), 2)
            self.now += remote.STALE_RETRY + 1  # B's normal retry, not A's minute
            remote._load(set())
        self.assertEqual(len(tries), 3)
        told = [r for r in self.records(logs) if r.levelno == logging.INFO and "stopped;" in r.getMessage()]
        self.assertEqual(told, [])

    def test_an_unconfirmed_stop_goes_back_to_the_normal_retry(self):
        real_ready, tries = remote._ready, []

        def ready(install, wake):
            tries.append(self.now)
            if len(tries) == 1:
                return real_ready(install, wake)  # a confirmed stop
            raise requests.ConnectionError("no answer")  # can't tell any more

        with mock.patch("broker.remote._ready", side_effect=ready), \
                self.assertLogs("broker.remote", level="WARNING") as logs:
            remote._load(set())
            self.now += remote.STOPPED_RETRY + 1
            remote._load(set())  # unconfirmed: warns
            self.now += remote.STALE_RETRY + 1
            remote._load(set())  # retried at the normal interval, warns again
        self.assertEqual(len(tries), 3)
        self.assertEqual(len(self.records(logs)), 2)

    def test_a_load_thrown_away_meanwhile_gates_outside_the_lock(self):
        """Gating may ask the supervisor: never while holding the lock an
        event-loop callback (``app_running``) also takes."""
        real_gate, held = remote._gate, []

        def gate(specs, installs):
            held.append(remote._lock.locked())
            return real_gate(specs, installs)

        def get_app(app_id):
            remote.installs_changed()
            return self.view()

        with mock.patch("broker.remote._gate", side_effect=gate), \
                mock.patch("broker.supervisor.get_app", side_effect=get_app):
            remote.remote_specs()
        self.assertEqual(held, [False])


class OriginTests(TestCase):
    def test_origins(self):
        self.assertEqual(remote.hub_origin("hub.local:8000"), "http://hub.local:8000")
        self.assertEqual(remote.app_origin(9101, "hub.local:8000"), "http://hub.local:9101")
        self.assertEqual(remote.app_origin(9101, "[::1]:8000"), "http://[::1]:9101")
        self.assertIsNone(remote.page_url("cams", "//evil/"))
        self.assertEqual(remote.raw_url("cams", "javascript:x"), "")


SOURCES = [
    {"key": "cams", "title": "Mountain cams", "description": "Live views", "kind": "live"},
    {"key": "Bad Key", "title": "Nope", "kind": "live"},
    {"key": "long", "title": "x" * 33, "kind": "live"},
    {"key": "wordy", "title": "Wordy", "description": "x" * 81, "kind": "live"},
    {"key": "video", "title": "Video", "kind": "video"},
    {"key": "untitled", "kind": "photos"},
    "not a source",
    {"key": "cams", "title": "Again", "kind": "photos"},
    {"key": "shots", "title": "Lodge shots", "kind": "photos"},
]


@override_settings(HUB_PLUGINS=())
class RemoteSaverTests(TestCase):
    def setUp(self):
        reset_broker()
        cache.clear()
        self.addCleanup(reset_broker)
        self.addCleanup(cache.clear)

    def install(self, sources=SOURCES):
        return make_install(manifest=manifest(provides=["saver"], saver_sources=sources))

    def test_bad_saver_sources_are_skipped_one_by_one(self):
        self.install()
        spec = remote.spec_for("cams")
        self.assertEqual([(s.key, s.title, s.description, s.kind) for s in spec.saver_sources],
                         [("cams", "Mountain cams", "Live views", "live"), ("shots", "Lodge shots", "", "photos")])
        self.assertEqual([s["id"] for s in provides.saver_sources()], ["cams.cams", "cams.shots"])

    def test_at_most_eight_saver_sources(self):
        self.install([{"key": f"s{n}", "title": f"S{n}", "kind": "photos"} for n in range(10)])
        self.assertEqual([s.key for s in remote.spec_for("cams").saver_sources], [f"s{n}" for n in range(8)])

    def test_saver_images_go_through_the_app(self):
        install = self.install()
        app = FakeApp(install, {"provide": [
            {"source": "cams", "id": "peak", "url": "/cam/peak.jpg", "label": "Peak", "caption": "",
             "refresh_seconds": 30},
            {"source": "cams", "id": "far", "url": "http://elsewhere/x.jpg", "label": "Far", "refresh_seconds": 30},
            {"source": "cams", "id": "proto", "url": "//elsewhere/x.jpg", "label": "Proto", "refresh_seconds": 30},
            {"source": "cams", "id": "nourl", "label": "No URL", "refresh_seconds": 30},
            {"source": "cams", "id": "stale", "url": "/cam/stale.jpg", "label": "No refresh"},
            {"source": "shots", "id": "s" * 200, "url": "/shots/1.jpg", "label": "L" * 200, "caption": "C" * 200},
            {"source": "video", "id": "v", "url": "/v.jpg"},
        ]})
        with mock.patch("broker.remote.requests.request", side_effect=app):
            images = provides.saver_images(["cams.cams", "cams.shots"])
        self.assertEqual(images["cams.cams"], [{"id": "peak", "url": "/apps/cams/_raw/cam/peak.jpg", "label": "Peak",
                                                "caption": "", "refresh_seconds": 30}])
        shot = images["cams.shots"][0]
        self.assertEqual(shot["url"], "/apps/cams/_raw/shots/1.jpg")
        self.assertEqual((len(shot["id"]), len(shot["label"]), len(shot["caption"])), (120, 120, 120))
        self.assertEqual(set(images), {"cams.cams", "cams.shots"})
        self.assertEqual([b["capability"] for _m, _p, b in app.calls if b and b.get("hook") == "provide"], ["saver"])

    def test_fix_saver_only_takes_app_paths(self):
        value = [{"id": "a", "url": "/a.jpg"}, {"id": "b", "url": "https://x/b.jpg"}, {"id": "c", "url": "//x/c.jpg"},
                 {"id": "d", "url": "\\\\x\\d.jpg"}, {"id": "e"}, "junk"]
        self.assertEqual(remote._fix_saver("cams", value), [{"id": "a", "url": "/apps/cams/_raw/a.jpg"}])
        self.assertEqual(remote._fix_saver("cams", {"not": "a list"}), [])
