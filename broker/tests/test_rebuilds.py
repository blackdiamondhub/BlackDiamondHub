"""New builds of an app's running version (#505): the supervisor applies them
in its own 03:00 window to apps with auto-update on; the hub tells it each
app's setting (a settings-only PUT that never touches the version, the pin or
the install attempt), offers them to the admin and applies one on request."""
import json
from unittest.mock import patch

import httpx
from django.contrib.admin.sites import AdminSite
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from broker import catalog, services, supervisor
from broker.admin import AppInstallAdmin
from broker.models import AppInstall, AuditEntry

from .base import make_install, manifest, reset_broker
from .test_supervisor import SUPERVISOR, CatalogTestCase, FakeSupervisor, SupervisorMixin, catalog_data, version

IMG_A = "ghcr.io/blackdiamondhub/bdh-app-hello@sha256:" + "a" * 64
IMG_B = "ghcr.io/blackdiamondhub/bdh-app-hello@sha256:" + "b" * 64
IMG_C = "ghcr.io/blackdiamondhub/bdh-app-hello@sha256:" + "c" * 64
LEGACY_KEYS = {"version", "token", "slot", "network", "allow_lan", "time_zone", "hub_brand"}


def rebuild_state(version="1.0.0", image=IMG_A, **fields):
    return {"installed_version": version, "image": image, "pinned": False, "auto_update": True,
            "time_zone": "", "rebuild_available": False, "catalog_image": None, "rebuild_blocked": None,
            "rebuild_target": None, "rebuild_failed": None, "last_catalog_poll": None, **fields}


class NewSupervisor(FakeSupervisor):
    """Answers like bdh-supervisor with the nightly rebuild window
    (``rebuild_window`` in /healthz; PUT ``mode``, ``auto_update``). With
    ``flag`` 0 it is an older one that rejects the new fields with a 422."""

    def __init__(self):
        super().__init__()
        self.flag = 1
        self.state = {}
        self.refuse = None          # (status, kind) for the next rebuild PUT
        self.outcome = "ok"         # a rebuild's result: ok, download or verify
        self.drop_reply = False     # a rebuild PUT is applied but its answer is lost
        self.down_after_put = False  # ... and the supervisor can't be asked afterwards
        self.healthz_down = False

    def seed(self, app_id="hello", version="1.0.0", image=IMG_A, slot=1, network="none", **fields):
        self.apps[app_id] = {"version": version, "slot": slot, "network": network, "token": "x"}
        self.state[app_id] = rebuild_state(version, image, **fields)

    def offer(self, app_id="hello", image=IMG_B):
        self.state[app_id].update(rebuild_available=True, catalog_image=image)

    def view(self, app_id):
        out = super().view(app_id)
        out.update(self.state.get(app_id, {}))
        return out

    def puts(self):
        return [json.loads(r.content) for r in self.requests if r.method == "PUT"]

    def __call__(self, request):
        path, method = request.url.path, request.method
        if path == "/healthz":
            self.requests.append(request)
            if self.healthz_down:
                raise httpx.ConnectError("down")
            body = {"ok": True, "prepared": True, "hub_api": 2, "apps": len(self.apps)}
            if self.flag:
                body["rebuild_window"] = self.flag
            return httpx.Response(200, json=body)
        if self.down_after_put and any(r.method == "PUT" for r in self.requests):
            raise httpx.ConnectError("down")
        parts = path.strip("/").split("/")
        if method != "PUT" or len(parts) != 2 or parts[0] != "apps":
            return super().__call__(request)
        self.requests.append(request)
        app_id, body = parts[1], json.loads(request.content)
        extra = sorted(set(body) - LEGACY_KEYS)
        if extra and not self.flag:
            return httpx.Response(422, json={"detail": [{"type": "extra_forbidden", "loc": ["body", k],
                                                         "msg": "Extra inputs are not permitted"} for k in extra]})
        mode = body.get("mode", "install")
        st = self.state.setdefault(app_id, rebuild_state(body["version"]))
        if "auto_update" in body:
            st["auto_update"] = body["auto_update"]
        if "mode" in body:
            st["time_zone"] = body["time_zone"]
        if mode == "settings":
            rec = self.apps.setdefault(app_id, {"version": st["installed_version"]})
            rec.update({k: body[k] for k in ("token", "slot", "network", "allow_lan")})
            if self.status == "failed" and st["rebuild_failed"]:
                self.status = "installed"
            return httpx.Response(202, json=self.view(app_id))
        if mode == "rebuild":
            if self.refuse:
                code, kind = self.refuse
                return httpx.Response(code, json={"detail": f"refused: {kind}", "kind": kind})
            if body["version"] != st["installed_version"]:
                return httpx.Response(409, json={"detail": "version_mismatch", "kind": "version_mismatch",
                                                 "installed_version": st["installed_version"]})
            if not st["rebuild_available"]:
                return httpx.Response(409, json={"detail": "current", "kind": "current"})
            target = st["catalog_image"]
            staged = {**self.view(app_id), "status": "installing", "rebuild_target": {"image": target}}
            if self.outcome == "ok":
                st.update(image=target, rebuild_available=False, catalog_image=target, rebuild_target=None,
                          rebuild_failed=None, pinned=False)
            else:
                st.update(rebuild_failed={"image": target, "kind": self.outcome, "error": "nope",
                                          "at": "2026-12-05T11:00:00Z"}, rebuild_target=None)
                self.status = "failed"
            if self.drop_reply:
                raise httpx.ReadTimeout("lost")
            return httpx.Response(202, json=staged)
        # A plain install or update: today's behaviour (clears the pin).
        self.apps[app_id] = body
        st.update(installed_version=body["version"], pinned=False, rebuild_failed=None, rebuild_target=None)
        return httpx.Response(202, json=self.view(app_id))


class NewSupervisorMixin(SupervisorMixin):
    supervisor_class = NewSupervisor


@override_settings(**SUPERVISOR)
class CapabilityTests(NewSupervisorMixin, SimpleTestCase):
    def put(self, mode, **kw):
        return supervisor.put_app("hello", version="1.0.0", token="a" * 64, slot=1, network="none",
                                  time_zone="", legacy_time_zone="UTC", mode=mode, **kw)

    def test_only_real_answers_are_cached(self):
        self.assertEqual(supervisor.capabilities(), supervisor.NEW)
        probes = len(self.sup.requests)
        self.assertEqual(supervisor.capabilities(), supervisor.NEW)
        self.assertEqual(len(self.sup.requests), probes)  # cached
        supervisor.forget_capabilities()
        self.sup.healthz_down = True
        self.assertEqual(supervisor.capabilities(), supervisor.UNKNOWN)
        self.assertEqual(supervisor.capabilities(), supervisor.UNKNOWN)
        self.assertEqual(len(self.sup.requests), probes + 2)  # a failed probe is never cached
        self.sup.healthz_down, self.sup.flag = False, 0
        self.assertEqual(supervisor.capabilities(), supervisor.OLD)

    def test_bodies_by_capability(self):
        self.put(supervisor.SETTINGS, auto_update=False)
        self.assertEqual(self.sup.puts()[-1]["mode"], "settings")
        self.assertIs(self.sup.puts()[-1]["auto_update"], False)
        self.assertEqual(self.sup.puts()[-1]["time_zone"], "")
        self.put(supervisor.SETTINGS)  # no auto_update: the stored value stays
        self.assertNotIn("auto_update", self.sup.puts()[-1])
        self.assertIs(self.sup.state["hello"]["auto_update"], False)
        supervisor.forget_capabilities()
        self.sup.flag = 0
        self.put(supervisor.SETTINGS, auto_update=True)
        self.assertEqual(set(self.sup.puts()[-1]), LEGACY_KEYS)  # an old one gets today's body
        self.assertEqual(self.sup.puts()[-1]["time_zone"], "UTC")
        with self.assertRaises(supervisor.Unsupported):
            self.put(supervisor.REBUILD)

    def test_a_failed_probe_defers_settings_but_not_installs(self):
        self.sup.healthz_down = True
        with self.assertRaises(supervisor.SupervisorUnavailable):
            self.put(supervisor.SETTINGS, auto_update=True)
        self.assertEqual(self.sup.puts(), [])
        self.put(supervisor.INSTALL, auto_update=True)
        self.assertEqual(set(self.sup.puts()[-1]), LEGACY_KEYS)

    def test_a_stale_flag_retries_once_as_a_legacy_put(self):
        self.assertEqual(supervisor.capabilities(), supervisor.NEW)
        self.sup.flag = 0  # the supervisor was rolled back to an older one
        self.put(supervisor.SETTINGS, auto_update=False)
        bodies = self.sup.puts()
        self.assertEqual(len(bodies), 2)
        self.assertIn("mode", bodies[0])
        self.assertEqual(set(bodies[1]), LEGACY_KEYS)
        self.assertEqual(supervisor.capabilities(), supervisor.OLD)  # the flag was invalidated

    def test_a_rebuild_never_falls_back_to_a_legacy_put(self):
        self.assertEqual(supervisor.capabilities(), supervisor.NEW)
        self.sup.flag = 0
        with self.assertRaises(supervisor.Invalid):
            self.put(supervisor.REBUILD)
        self.assertEqual(len(self.sup.puts()), 1)


class RebuildMixin(NewSupervisorMixin):
    """A NewSupervisor, a served catalog and the hub's fetch of the new build's
    manifest recorded; for TestCase and the live-server (Selenium) tests."""

    def setUp(self):
        super().setUp()
        reset_broker()
        self.addCleanup(reset_broker)
        patcher = patch.object(services, "sleep", lambda s: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fetched = []
        patcher = patch("broker.remote.fetch_manifest", side_effect=self.fetch)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fetch(self, install, **kw):
        # What the row says when the new build's manifest is fetched.
        row = AppInstall.objects.get(pk=install.pk)
        self.fetched.append((row.version, self.sup.state[install.app_id]["image"]))

    def publish(self, *versions):
        self.served = catalog_data(*versions)
        catalog.refresh(force=True)

    def make(self, version_="1.0.0", live=None, **kw):
        record = make_install("hello", runtime=AppInstall.CONTAINER, version=version_, approved_network="none",
                              manifest=manifest(id="hello", version=version_), requested=["alerts"],
                              grants=["alerts"], **kw)
        self.sup.seed("hello", version=live or version_, slot=record.slot)
        return record

    def ops(self):
        return [(a.op, a.allowed, a.detail) for a in AuditEntry.objects.filter(app_id="hello").order_by("id")]


@override_settings(**SUPERVISOR)
class RebuildTestCase(RebuildMixin, CatalogTestCase, TestCase):
    pass


class RebuildServiceTests(RebuildTestCase):
    def test_admin_update_installs_the_new_build_of_the_running_version(self):
        self.publish(version("1.0.0", image=IMG_B))
        record = self.make()
        self.sup.offer()
        offer = services.rebuild_offer(record, self.sup.view("hello"))
        self.assertEqual((offer["version"], offer["manual"]), ("1.0.0", False))
        services.update_build("hello")
        rebuild = [b for b in self.sup.puts() if b.get("mode") == "rebuild"]
        self.assertEqual([b["version"] for b in rebuild], ["1.0.0"])
        self.assertEqual(self.sup.state["hello"]["image"], IMG_B)
        self.assertEqual(self.fetched, [("1.0.0", IMG_B)])
        self.assertEqual([(op, ok) for op, ok, _d in self.ops()],
                         [("apps.update_build", True), ("apps.update_build", True)])
        self.assertIn(f"started {IMG_B}", self.ops()[0][2])
        self.assertIn(f"updated to {IMG_B}", self.ops()[1][2])
        before = record.install_attempt
        record.refresh_from_db()
        self.assertEqual((record.version, record.install_attempt), ("1.0.0", before))

    def test_pinned_after_a_rollback_builds_the_live_version_and_the_row_follows(self):
        # D6: the hub says 1.1.0, the supervisor rolled back to 1.0.0 and pinned it.
        self.publish(version("1.1.0", image=IMG_C), version("1.0.0", image=IMG_B))
        record = self.make("1.1.0", live="1.0.0")
        self.sup.state["hello"]["pinned"] = True
        self.sup.offer()
        offer = services.rebuild_offer(record, self.sup.view("hello"))
        self.assertEqual((offer["version"], offer["manual"]), ("1.0.0", True))
        services.update_build("hello")
        self.assertEqual([b["version"] for b in self.sup.puts() if b.get("mode") == "rebuild"], ["1.0.0"])
        # The row followed the live version before the manifest was fetched.
        self.assertEqual(self.fetched, [("1.0.0", IMG_B)])
        self.assertEqual(AppInstall.objects.get().version, "1.0.0")

    def test_a_newer_version_wins_but_the_admin_can_still_build_the_live_one(self):
        # D4: a newer version is the update; the build of 1.0.0 is manual only.
        self.publish(version("1.1.0", image=IMG_C), version("1.0.0", image=IMG_B))
        record = self.make()
        self.sup.offer()
        views = services.views_by_id()
        self.assertEqual([(r.app_id, e["version"], k) for r, e, k in services.pending_updates(views=views)],
                         [("hello", "1.1.0", services.NEW_VERSION)])
        self.assertTrue(services.rebuild_offer(record, views["hello"])["manual"])
        services.update_build("hello")
        self.assertEqual(self.sup.state["hello"]["image"], IMG_B)
        self.assertEqual(AppInstall.objects.get().version, "1.0.0")

    def test_the_supervisor_refuses_under_its_lock(self):
        self.publish(version("1.0.0", image=IMG_B))
        record = self.make()
        self.sup.offer()
        for kind in ("version_mismatch", "needs_approval", "upgrading", "current"):
            self.sup.refuse = (409, kind)
            with self.assertRaises(services.RebuildRefused) as ctx:
                services.update_build("hello")
            self.assertEqual(ctx.exception.kind, kind)
        self.sup.refuse = (503, "catalog_unavailable")
        with self.assertRaises(services.RebuildRefused) as ctx:
            services.update_build("hello")
        self.assertEqual(ctx.exception.kind, "catalog_unavailable")
        self.assertTrue(all(not ok for _op, ok, _d in self.ops()))
        before = record.install_attempt
        record.refresh_from_db()
        self.assertEqual((record.version, record.install_attempt), ("1.0.0", before))
        self.assertEqual(self.fetched, [])

    def test_a_build_asking_for_more_is_never_offered(self):
        self.publish(version("1.0.0", image=IMG_B, permissions=["alerts", "speakers"]))
        record = self.make()
        self.sup.offer()
        self.assertIsNone(services.rebuild_offer(record, self.sup.view("hello")))
        self.assertEqual(services.pending_updates(views=services.views_by_id()), [])

    def test_a_failed_build_says_why_and_resyncs_the_old_one(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.make()
        for outcome in ("download", "verify"):
            self.sup.status = "installed"
            self.sup.state["hello"].update(rebuild_failed=None, image=IMG_A)
            self.sup.offer()
            self.sup.outcome = outcome
            with self.assertRaises(services.InstallFailed) as ctx:
                services.update_build("hello")
            self.assertEqual(ctx.exception.kind, outcome)
            self.assertEqual(self.sup.puts()[-1]["mode"], "settings")  # put back, version and pin kept
            self.assertEqual(self.sup.status, "installed")
            self.assertEqual(self.sup.state["hello"]["image"], IMG_A)
        self.assertEqual(self.fetched, [])
        self.assertIn("failed (verify)", self.ops()[-1][2])

    def test_a_failed_app_with_its_image_is_offered_manually(self):
        self.publish(version("1.0.0", image=IMG_B))
        record = self.make()
        self.sup.status = "failed"
        self.sup.offer()
        self.assertTrue(services.rebuild_offer(record, self.sup.view("hello"))["manual"])

    def test_an_old_supervisor_is_never_asked(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.make()
        self.sup.flag = 0
        with self.assertRaises(supervisor.Unsupported):
            services.update_build("hello")
        self.assertEqual(self.sup.puts(), [])
        self.assertIsNone(services.views_by_id())

    def test_a_lost_reply_is_followed_not_reported_as_not_updated(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()
        self.sup.drop_reply = True
        services.update_build("hello")
        self.assertEqual(self.sup.state["hello"]["image"], IMG_B)
        self.assertEqual(self.fetched, [("1.0.0", IMG_B)])

    def test_a_lost_reply_with_the_supervisor_gone_is_unknown(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()
        self.sup.drop_reply = self.sup.down_after_put = True
        with self.assertRaises(services.OutcomeUnknown):
            services.update_build("hello")
        self.assertIn("outcome unknown", self.ops()[-1][2])

    def test_update_all_includes_builds_whatever_the_auto_update_setting(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.make(auto_update=False)
        self.sup.offer()
        views = services.views_by_id()
        self.assertEqual(services.pending_updates(only_auto=True, views=views), [])  # nightly: the supervisor's
        self.assertEqual(services.update_all(views=views), {"hello": "updated 1.0.0 (new build)"})
        self.assertEqual(self.sup.state["hello"]["image"], IMG_B)


class SettingsSyncTests(RebuildTestCase):
    """Contract 1: a settings-only PUT never changes the desired version,
    never clears the pin and never resets the hub's install attempt."""

    def test_backfill_across_a_rollback_mismatch(self):
        self.publish(version("1.1.0"), version("1.0.0"))
        record = self.make("1.1.0", live="1.0.0", auto_update=False)
        self.sup.state["hello"]["pinned"] = True
        attempt = record.install_attempt
        self.assertEqual(services.backfill_auto_update(), ["hello"])
        body = self.sup.puts()[-1]
        self.assertEqual((body["mode"], body["auto_update"]), ("settings", False))
        st = self.sup.state["hello"]
        self.assertEqual((st["installed_version"], st["pinned"], st["auto_update"]), ("1.0.0", True, False))
        record.refresh_from_db()
        self.assertEqual((record.version, record.install_attempt), ("1.1.0", attempt))
        self.assertEqual(services.backfill_auto_update(), [])  # in step now: nothing sent
        self.assertEqual(len(self.sup.puts()), 1)

    def test_backfill_needs_a_supervisor_confirmed_new(self):
        self.publish(version())
        self.make(auto_update=False)
        self.sup.flag = 0
        self.assertEqual(services.backfill_auto_update(), [])
        supervisor.forget_capabilities()
        self.sup.flag, self.sup.healthz_down = 1, True
        self.assertEqual(services.backfill_auto_update(), [])
        self.assertEqual(self.sup.puts(), [])

    def test_a_failed_probe_then_a_new_supervisor_with_a_pinned_mismatch(self):
        self.publish(version("1.1.0"), version("1.0.0"))
        record = self.make("1.1.0", live="1.0.0", auto_update=False)
        self.sup.state["hello"]["pinned"] = True
        self.sup.healthz_down = True
        self.assertIsNone(services.put_settings(record))  # deferred, nothing sent
        self.assertEqual(self.sup.puts(), [])
        self.sup.healthz_down = False
        services.put_settings(record)
        self.assertEqual(self.sup.puts()[-1]["mode"], "settings")
        st = self.sup.state["hello"]
        self.assertEqual((st["installed_version"], st["pinned"], st["auto_update"]), ("1.0.0", True, False))

    def test_rotate_token_and_resync_are_settings_syncs(self):
        self.publish(version("1.1.0"), version("1.0.0"))
        record = self.make("1.1.0", live="1.0.0")
        self.sup.state["hello"]["pinned"] = True
        attempt = record.install_attempt
        services.rotate_token("hello")
        services.resync(AppInstall.objects.get())
        self.assertEqual([b["mode"] for b in self.sup.puts()], ["settings", "settings"])
        self.assertEqual((self.sup.state["hello"]["installed_version"], self.sup.state["hello"]["pinned"]),
                         ("1.0.0", True))
        self.assertEqual(AppInstall.objects.get().install_attempt, attempt)

    def test_the_toggle_syncs_without_touching_the_version(self):
        from django.contrib.auth import get_user_model
        from django.urls import reverse

        self.publish(version("1.1.0"), version("1.0.0"))
        record = self.make("1.1.0", live="1.0.0")
        self.sup.state["hello"]["pinned"] = True
        attempt = record.install_attempt
        staff = get_user_model().objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(staff)
        self.client.post(reverse("hub_settings_app_auto_update", args=["hello"]), {})
        body = self.sup.puts()[-1]
        self.assertEqual((body["mode"], body["auto_update"]), ("settings", False))
        self.assertEqual((self.sup.state["hello"]["installed_version"], self.sup.state["hello"]["pinned"]),
                         ("1.0.0", True))
        record.refresh_from_db()
        self.assertEqual((record.version, record.install_attempt, record.auto_update), ("1.1.0", attempt, False))
        self.assertTrue(AuditEntry.objects.filter(app_id="hello", op="apps.auto_update").exists())


class AutoupdateCommandTests(RebuildTestCase):
    def test_every_pass_syncs_before_the_hour_check(self):
        from io import StringIO

        from django.core.management import call_command

        self.publish(version())
        self.make(auto_update=False)
        with patch("broker.management.commands.app_autoupdate.local_hour", return_value=14):
            call_command("app_autoupdate", "--nightly", stdout=StringIO(), stderr=StringIO())
        self.assertEqual(self.sup.puts()[-1]["mode"], "settings")
        self.assertIs(self.sup.state["hello"]["auto_update"], False)

    def test_a_sync_failure_never_stops_the_version_pass(self):
        from io import StringIO

        from django.core.management import call_command

        self.publish(version("1.1.0"), version())
        self.make()
        err = StringIO()
        with patch.object(services, "backfill_auto_update", side_effect=RuntimeError("x")):
            call_command("app_autoupdate", stdout=StringIO(), stderr=err)
        self.assertIn("auto-update sync failed", err.getvalue())
        self.assertEqual(AppInstall.objects.get().version, "1.1.0")


class SaveFieldsTests(TestCase):
    """A stale AppInstall instance never writes back the manifest or the image
    it was verified for (a verified fetch may have replaced them since)."""

    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)

    def winner(self, record):
        AppInstall.objects.filter(pk=record.pk).update(
            manifest=manifest(id="hello", version="1.0.0", name="B"), manifest_image=IMG_B,
            manifest_fetched_at=timezone.now())

    def test_a_stale_full_save_keeps_the_winners_manifest(self):
        record = make_install("hello", runtime=AppInstall.CONTAINER, version="1.0.0", manifest_image=IMG_A,
                              manifest_fetched_at=timezone.now())
        stale = AppInstall.objects.get(pk=record.pk)
        self.winner(record)
        stale.auto_update = False
        stale.save()
        row = AppInstall.objects.get(pk=record.pk)
        self.assertEqual((row.manifest_image, row.manifest["name"], row.auto_update), (IMG_B, "B", False))

    def test_a_stale_token_or_settings_change_keeps_it_too(self):
        record = make_install("hello", runtime=AppInstall.CONTAINER, version="1.0.0", manifest_image=IMG_A,
                              manifest_fetched_at=timezone.now())
        stale = AppInstall.objects.get(pk=record.pk)
        self.winner(record)
        stale.generation += 1
        stale.save(update_fields=["generation", "updated"])
        with patch.object(services, "_send"):
            services.rotate_token("hello")
        row = AppInstall.objects.get(pk=record.pk)
        self.assertEqual((row.manifest_image, row.generation), (IMG_B, 3))

    def test_setting_a_manifest_on_purpose_still_saves_it(self):
        record = make_install("hello", runtime=AppInstall.CONTAINER, version="1.0.0")
        record = AppInstall.objects.get(pk=record.pk)
        record.manifest = manifest(id="hello", name="Mine")
        record.save()
        self.assertEqual(AppInstall.objects.get(pk=record.pk).manifest["name"], "Mine")

    def test_the_admin_change_form_saves_only_what_changed(self):
        from django.contrib.auth import get_user_model

        record = make_install("hello", runtime=AppInstall.CONTAINER, version="1.0.0", manifest_image=IMG_A,
                              manifest_fetched_at=timezone.now())
        admin = AppInstallAdmin(AppInstall, AdminSite())
        for field in ("manifest", "manifest_image", "manifest_fetched_at", "generation", "install_attempt"):
            self.assertIn(field, admin.get_readonly_fields(None, record))
        request = RequestFactory().post("/")
        request.user = get_user_model().objects.create_superuser("root", password="pw")
        stale = AppInstall.objects.get(pk=record.pk)
        self.winner(record)
        Form = admin.get_form(request, stale, change=True)
        data = {}
        for bound in Form(instance=stale):  # as the browser posts the rendered form
            value = bound.value()
            data[bound.name] = "" if value is None else value
            if bound.field.show_hidden_initial:  # fields with a callable default
                data[bound.html_initial_name] = data[bound.name]
        data["auto_update"] = False
        form = Form(data=data, instance=stale)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.changed_data, ["auto_update"])
        admin.save_model(request, form.save(commit=False), form, change=True)
        row = AppInstall.objects.get(pk=record.pk)
        self.assertEqual((row.auto_update, row.manifest_image, row.manifest["name"]), (False, IMG_B, "B"))
