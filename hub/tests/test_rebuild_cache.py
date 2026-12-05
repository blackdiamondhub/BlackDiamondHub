"""#505: nothing app-derived of a container app (hooks, providers, actions,
cached results) is used unless the supervisor's current view shows it running
the image its stored manifest was verified for."""
from unittest import mock

import requests
from django.core.cache import cache
from django.test import TestCase, override_settings

from broker import remote, supervisor
from broker.models import AppInstall
from broker.tests.base import make_install, manifest, open_to_guests, reset_broker
from broker.tests.test_remote import STATUS, FakeApp
from hub import provides, status

IMG_A = "ghcr.io/blackdiamondhub/bdh-app-cams@sha256:" + "a" * 64
IMG_B = "ghcr.io/blackdiamondhub/bdh-app-cams@sha256:" + "b" * 64
SOURCES = [{"key": "cams", "title": "Mountain cams", "kind": "photos"}]
PHOTOS = [{"source": "cams", "id": "peak", "url": "/cam/peak.jpg", "label": "Peak"}]


@override_settings(HUB_PLUGINS=())
class LiveImageGateTests(TestCase):
    def setUp(self):
        open_to_guests(self)
        reset_broker()
        cache.clear()
        self.addCleanup(reset_broker)
        self.addCleanup(cache.clear)
        self.install = make_install(
            runtime=AppInstall.CONTAINER, lifecycle="on_demand", version="1.2.0", manifest_image=IMG_A,
            manifest=manifest(wake_every=3600, provides=["saver"], saver_sources=SOURCES))
        self.live = IMG_A  # what the supervisor runs; None: it can't be asked
        self.app = FakeApp(self.install, {"status": STATUS, "provide": PHOTOS,
                                          "manifest": manifest(version="1.2.0", name="Cams B")})
        self.awake = True
        self.starts = 0
        self.during_call = None  # live image -> live image, applied as a call returns
        patches = [
            mock.patch("broker.remote.requests.request", side_effect=self.request),
            mock.patch("broker.supervisor.enabled", return_value=True),
            mock.patch("broker.supervisor.start", side_effect=self.start),
            mock.patch("broker.supervisor.get_app", side_effect=self.get_app),
            mock.patch("hub.guest_access.supervisor_views", side_effect=self.views),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def view(self):
        return {"app_id": "cams", "status": "installed", "installed_version": "1.2.0", "image": self.live,
                "upgrade_stage": None, "running": self.awake}

    def views(self):
        return None if self.live is None else {"cams": self.view()}

    def get_app(self, app_id):
        if self.live is None:
            raise supervisor.SupervisorUnavailable("down")
        return self.view()

    def request(self, *args, **kwargs):
        if not self.awake:
            raise requests.ConnectionError("refused")
        reply = self.app(*args, **kwargs)
        if self.during_call is not None:
            self.live = self.during_call(self.live)
        return reply

    def start(self, app_id, wait=False):
        self.starts += 1
        self.awake = True
        return {"healthy": True}

    def hook_calls(self):
        return [c for c in self.app.calls if c[1] == "/_bdh/hook"]

    def poll_status(self):
        cache.delete(status._fresh_key("status", "cams", "guest"))
        return status.home_data("guest")["status"].get("cams")

    def warm(self):
        self.assertEqual(self.poll_status()["text"], "2 cameras")
        self.assertEqual([i["id"] for i in provides.saver_images(["cams.cams"])["cams.cams"]], ["peak"])
        self.assertLessEqual({"status", "provide"}, {c[2].get("hook") for c in self.hook_calls()})
        self.app.calls.clear()

    def assert_nothing_served(self):
        self.assertIsNone(self.poll_status())
        self.assertEqual(provides.saver_images(["cams.cams"]), {})
        self.assertEqual(provides.saver_sources(), [])
        with self.assertRaises(remote.Held):
            remote.call_hook("cams", "status", wake=False)
        self.assertEqual(self.hook_calls(), [])
        self.assertEqual(self.starts, 0)

    def test_warm_results_of_a_are_not_served_once_b_runs(self):
        self.warm()
        self.live = IMG_B
        self.awake = False  # and idle: the manifest refetch mustn't wake it either
        self.assert_nothing_served()

    def test_warm_results_are_not_served_while_the_supervisor_is_unreachable(self):
        self.warm()
        self.live = None
        self.assert_nothing_served()

    def test_provider_request_while_stale_and_idle_neither_calls_nor_wakes(self):
        self.live, self.awake = IMG_B, False
        self.assertEqual(provides.saver_images(), {})
        self.assertEqual(provides.providers("saver"), [])
        self.assertEqual(self.app.calls, [])
        self.assertEqual(self.starts, 0)

    # Reviewer H1: the check also runs when a result is delivered, so a call
    # that was allowed to start can't hand over the other build's answer.

    def test_a_status_answered_while_b_took_over_is_not_served(self):
        self.during_call = lambda _live: IMG_B
        cache.delete(status._fresh_key("status", "cams", "guest"))
        data = status.home_data("guest")
        self.assertIsNone(data["status"].get("cams"))
        # status and shortcuts run side by side in the hook pool, so shortcuts
        # may pass its gate before status returns; what matters is that no
        # answer given while B took over is served.
        self.assertIn("status", [c[2]["hook"] for c in self.hook_calls()])
        self.assertNotIn("cams", [s["plugin"] for s in data["shortcuts"]])
        self.during_call = None
        self.live = IMG_A  # even back on A, the result wasn't kept
        cache.delete(status._fresh_key("status", "cams", "guest"))
        self.assertIsNone(cache.get(status._last_key("status", "cams", "guest")))

    def test_a_warm_status_is_not_served_when_the_view_goes_during_a_refresh(self):
        self.warm()
        self.during_call = lambda _live: None
        self.assertIsNone(self.poll_status())  # neither the new answer nor A's last good one

    def test_a_provider_answer_from_a_swapped_build_is_not_served(self):
        self.during_call = lambda _live: IMG_B
        self.assertEqual(provides.saver_images(["cams.cams"]), {})
        self.assertEqual([c[2]["hook"] for c in self.hook_calls()], ["provide"])

    def test_a_cached_answer_is_checked_again_when_it_is_delivered(self):
        self.warm()
        self.poll_status()
        # Jobs built while A ran; A's fresh entry is in the cache; B takes over
        # before the result is handed out.
        job = status._status_job(remote.spec_for("cams"), "guest")
        self.live = IMG_B
        self.assertEqual(status._gather([job], 1), {})
        self.live = None
        self.assertEqual(status._gather([job], 1), {})
        self.live = IMG_A
        self.assertIn(("status", "cams"), status._gather([job], 1))

    def test_no_cache_entry_of_a_held_app_is_read(self):
        # Ruling item 2: the gate runs before the fresh, last good, fallback
        # and Asleep cache reads, not only when a result is handed out.
        self.warm()
        self.poll_status()  # A's fresh and last good entries are in the cache
        job = status._status_job(remote.spec_for("cams"), "guest")
        real_get, read, fallbacks = cache.get, [], []
        calls, starts = len(self.hook_calls()), self.starts  # warming A called it

        def watched(key, *args, **kwargs):
            read.append(key)
            return real_get(key, *args, **kwargs)

        def fallback(kind, plugin_id, mode):
            fallbacks.append(plugin_id)
            return {"value": "A's", "updated": 0}

        for live in (IMG_B, None):
            self.live = live
            read.clear()
            with mock.patch.object(status.cache, "get", side_effect=watched):
                self.assertEqual(status._gather([job], 1, grace=0, fallback=fallback), {})
                with self.assertRaises(remote.Held):
                    status._run_hook(*job)
            self.assertEqual([k for k in read if k.startswith("hub:status:cams")], [], live)
        self.assertEqual((fallbacks, self.hook_calls()[calls:], self.starts), ([], [], starts))

    def _watch_reads(self):
        real_get, read = cache.get, []

        def watched(key, *args, **kwargs):
            read.append(key)
            return real_get(key, *args, **kwargs)

        return read, mock.patch.object(status.cache, "get", side_effect=watched)

    def test_a_view_lost_while_a_call_runs_reads_no_last_good_or_fallback(self):
        # Reviewer delta item 3: admitted while A ran; the view goes while the
        # pass waits on the call. Neither the grace nor the timeout path may
        # then read A's last good entry or ask the fallback.
        import time as _time

        self.warm()
        self.poll_status()
        job = status._status_job(remote.spec_for("cams"), "guest")

        def slow_hook(*args, **kwargs):
            self.live = None
            _time.sleep(0.6)
            return STATUS

        for grace in (0.05, None):
            self.live = IMG_A
            cache.delete(status._fresh_key("status", "cams", "guest"))
            fallbacks = []
            read, watching = self._watch_reads()
            with watching, mock.patch.object(status, "_resolve", return_value=slow_hook):
                got = status._gather([job], 0.2, grace=grace,
                                     fallback=lambda *a: fallbacks.append(a) or {"value": "A", "updated": 0})
            self.assertEqual(got, {}, grace)
            self.assertEqual([k for k in read if k.endswith(":last")], [], grace)
            self.assertEqual(fallbacks, [], grace)
            _time.sleep(0.7)  # let the call finish before the next round

    def test_a_view_lost_during_an_asleep_call_reads_no_fallback_and_wakes_nothing(self):
        self.warm()
        self.poll_status()
        job = status._status_job(remote.spec_for("cams"), "guest")
        calls, starts = len(self.hook_calls()), self.starts

        def asleep_hook(*args, **kwargs):
            self.live = None  # the view goes while the call runs
            raise remote.Asleep("cams", 3600)

        read, watching = self._watch_reads()
        # Run here, not in the hook pool: keep the test's own connection open.
        with watching, mock.patch.object(status, "_resolve", return_value=asleep_hook), \
                mock.patch.object(status, "close_old_connections"):
            with self.assertRaises(remote.Held):
                status._run_hook(*job)
        self.assertEqual([k for k in read if k.startswith("hub:status:cams")], [])
        self.assertEqual((self.hook_calls()[calls:], self.starts), ([], starts))

    def test_a_brief_loss_of_the_view_does_not_bring_back_the_old_spec(self):
        self.live, self.awake = IMG_B, False
        self.assertIsNone(self.poll_status())
        self.live = None
        self.assertIsNone(self.poll_status())
        self.live = IMG_B
        self.assertIsNone(self.poll_status())
        self.assertEqual((self.hook_calls(), self.starts), ([], 0))

    def test_dispatch_resumes_once_b_is_verified(self):
        self.live = IMG_B
        remote.fetch_manifest(self.install, wake=False)
        self.install.refresh_from_db()
        self.assertEqual((self.install.manifest_image, self.install.manifest["name"]), (IMG_B, "Cams B"))
        remote.installs_changed()
        self.assertEqual(self.poll_status()["text"], "2 cameras")

    def test_revision_changes_with_the_verified_image(self):
        before = remote.spec_from_manifest(self.install, self.install.manifest).revision
        self.install.manifest_image = IMG_B
        after = remote.spec_from_manifest(self.install, self.install.manifest).revision
        self.assertNotEqual(before, after)
        self.assertIn("a" * 12, before)
        self.assertIn("b" * 12, after)

    def test_external_apps_are_not_gated(self):
        external = make_install(app_id="ext", upstream="http://127.0.0.1:9201", manifest=manifest(id="ext"))
        self.live = None  # the supervisor can't be asked: only its containers are held
        self.assertTrue(remote.dispatchable(external))
        self.assertIsNotNone(remote.spec_for("ext").status)
        self.assertIsNone(remote.spec_for("cams").status)

    def test_no_supervisor_configured_is_not_gated(self):
        with mock.patch("hub.guest_access.supervisor_views", return_value="off"):
            self.assertTrue(remote.dispatchable(self.install))


class BuiltInGateTests(TestCase):
    def test_built_in_apps_are_not_gated(self):
        from hub.modes import plugins

        def served():
            reset_broker()
            return sorted(s.id for s in plugins() if s.status or s.provides)

        with mock.patch("hub.guest_access.supervisor_views", return_value="off"):
            off = served()
        with mock.patch("broker.supervisor.enabled", return_value=True), \
                mock.patch("hub.guest_access.supervisor_views", return_value=None):
            unreachable = served()
        if not off:
            self.skipTest("no built-in app with a status hook or provider on this site")
        self.assertEqual(unreachable, off)


@override_settings(HUB_PLUGINS=())
class FetchOrderTests(TestCase):
    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        self.install = make_install(runtime=AppInstall.CONTAINER, version="1.2.0", manifest_image=IMG_A,
                                    manifest=manifest(version="1.2.0", name="Cams A"))
        self.live = IMG_B
        self.app = FakeApp(self.install, {"manifest": manifest(version="1.2.0", name="Cams B")})
        patches = [
            mock.patch("broker.remote.requests.request", side_effect=self.app),
            mock.patch("broker.supervisor.enabled", return_value=True),
            mock.patch("broker.supervisor.get_app", side_effect=lambda _id: {
                "app_id": "cams", "status": "installed", "installed_version": "1.2.0", "image": self.live,
                "upgrade_stage": None, "running": True}),
            mock.patch("hub.guest_access.supervisor_views", side_effect=lambda: {"cams": {
                "app_id": "cams", "status": "installed", "installed_version": "1.2.0", "image": self.live,
                "upgrade_stage": None}}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_fetch_for_b_while_the_row_holds_a_records_b(self):
        remote.fetch_manifest(self.install)
        row = AppInstall.objects.get(pk=self.install.pk)
        self.assertEqual((row.manifest_image, row.manifest["name"]), (IMG_B, "Cams B"))

    def test_a_losing_fetch_writes_nothing(self):
        from django.utils import timezone

        def winner_writes_first(*args, **kwargs):
            # Another process verifies B while this fetch is in flight.
            AppInstall.objects.filter(pk=self.install.pk).update(
                manifest_image=IMG_B, manifest=manifest(version="1.2.0", name="Winner"),
                manifest_fetched_at=timezone.now())
            return self.app(*args, **kwargs)

        with mock.patch("broker.remote.requests.request", side_effect=winner_writes_first):
            with self.assertRaises(remote.Stale):
                remote.fetch_manifest(self.install)
        row = AppInstall.objects.get(pk=self.install.pk)
        self.assertEqual((row.manifest_image, row.manifest["name"]), (IMG_B, "Winner"))

    def test_the_loser_of_a_fetch_builds_from_the_winners_row(self):
        stale = AppInstall.objects.get(pk=self.install.pk)
        remote.fetch_manifest(self.install)  # B wins

        def lose(install, **kwargs):
            raise remote.Stale("cams manifest: the install changed while it was fetched")

        with mock.patch("broker.models.AppInstall.objects.filter", return_value=[stale]), \
                mock.patch("broker.remote.fetch_manifest", side_effect=lose):
            specs, _installs, _missing = remote._load(set())
        self.assertEqual([s.version for s in specs], ["1.2.0"])
        self.assertEqual(stale.manifest_image, IMG_B)  # reloaded, not the stale copy
        self.assertIn("b" * 12, specs[0].revision)
