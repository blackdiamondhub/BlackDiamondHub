"""New builds of an app's running version (#505): the supervisor applies them
in its own 03:00 window to apps with auto-update on; the hub tells it each
app's setting (a settings-only PUT that never touches the version, the pin or
the install attempt), offers them to the admin and applies one on request."""
import base64
import json
from unittest.mock import patch

import httpx
from django.contrib.admin.sites import AdminSite
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from broker import catalog, services, supervisor, tokens
from broker.admin import AppInstallAdmin
from broker.models import AppInstall, AuditEntry

from .base import G, make_install, manifest, reset_broker, sequential_generations, skip_sleep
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
        self.finish_after = 0       # GETs of the app a staged rebuild stays installing for
        self.no_target = False      # a rebuild's 202 doesn't say which build it staged
        self.staged = None          # (app_id, target, GETs left)
        self.during_put = None      # called as a rebuild PUT is taken (another writer's turn)
        self.lost_put = None        # a rebuild PUT times out unapplied; called first (what happens meanwhile)
        # POST /apps/{id}/dispatch (hub M2): forwarded only to the build named, as one step under the
        # app's lock (so no swap between the check and the answer). ``app`` answers it:
        # ``app(app_id, body) -> (status, json)``; ``after_answer`` runs once the answer is taken
        # (a swap after it). ``dispatch_flag`` 0 is a supervisor without the route.
        self.dispatch_flag = 1
        self.app = None
        self.after_answer = None
        self.stopped = set()
        self.dispatched = []
        self.answer_token = None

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

    def _dispatch(self, request, app_id):
        self.requests.append(request)
        if not self.dispatch_flag:
            return httpx.Response(404, json={"detail": "Not Found"})
        body = json.loads(request.content)
        st = self.state.get(app_id)
        if st is None:
            return httpx.Response(404, json={"error": "app_not_found", "app": app_id, "detail": f"unknown app {app_id}"})
        if body["image"].rsplit("@", 1)[-1] != (st["image"] or "").rsplit("@", 1)[-1]:
            return httpx.Response(409, json={"detail": "another build", "kind": "image_mismatch"})
        if app_id in self.stopped:
            return httpx.Response(409, json={"detail": "not running", "kind": "not_running"})
        self.dispatched.append(body)
        status, out = self.app(app_id, body) if self.app else (200, {})
        # Who answered: the fingerprint of the token the app's container runs (the one the hub last
        # sent it), or ``answer_token`` (a container recreated with another one).
        token = self.answer_token if self.answer_token is not None else (self.apps.get(app_id) or {}).get("token")
        reply = {"status": status, "content_type": "application/json", "image": st["image"],
                 "token_fp": tokens.fingerprint(token or ""),
                 "body": base64.b64encode(json.dumps(out).encode()).decode()}
        if self.after_answer:
            self.after_answer()
        return httpx.Response(200, json=reply)

    def rebuild_puts(self):
        return [b for b in self.puts() if b.get("mode") == "rebuild"]

    def _settle(self, app_id, target):
        st = self.state[app_id]
        if self.outcome == "ok":
            st.update(image=target, rebuild_available=False, catalog_image=target, rebuild_target=None,
                      rebuild_failed=None, pinned=False)
            self.status = "installed"
        else:
            st.update(rebuild_failed={"image": target, "kind": self.outcome, "error": "nope",
                                      "at": "2026-12-05T11:00:00Z"}, rebuild_target=None)
            self.status = "failed"

    def _tick(self, path):
        if not self.staged or path != f"/apps/{self.staged[0]}":
            return
        app_id, target, left = self.staged
        if left > 0:
            self.staged = (app_id, target, left - 1)
            return
        self.staged = None
        self._settle(app_id, target)

    def __call__(self, request):
        path, method = request.url.path, request.method
        if method == "GET":
            self._tick(path)
        if path == "/healthz":
            self.requests.append(request)
            if self.healthz_down:
                raise httpx.ConnectError("down")
            body = {"ok": True, "prepared": True, "hub_api": 2, "apps": len(self.apps)}
            if self.flag:
                body["rebuild_window"] = self.flag
            if self.evidence:
                body["container_evidence"] = True
            if self.dispatch_flag:
                body["dispatch"] = self.dispatch_flag
            return httpx.Response(200, json=body)
        if self.down_after_put and any(r.method == "PUT" for r in self.requests):
            raise httpx.ConnectError("down")
        parts = path.strip("/").split("/")
        if method == "POST" and len(parts) == 3 and parts[2] == "dispatch":
            return self._dispatch(request, parts[1])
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
            if self.lost_put:
                self.lost_put()
                raise httpx.ReadTimeout("lost before it was taken")
            if not st["rebuild_available"]:
                return httpx.Response(409, json={"detail": "current", "kind": "current"})
            if self.during_put:
                self.during_put()
            target = st["catalog_image"]
            want = body.get("expect_image")
            if want and want.rsplit("@", 1)[-1] != (target or "").rsplit("@", 1)[-1]:
                return httpx.Response(409, json={"detail": f"the catalog now has {target}", "kind": "digest_changed"})
            staged = {**self.view(app_id), "status": "installing", "rebuild_target": {"image": target}}
            if self.no_target:
                staged["rebuild_target"] = None
            if self.finish_after:
                st["rebuild_target"] = {"image": target}
                self.status = "installing"
                self.staged = (app_id, target, self.finish_after)
            else:
                self._settle(app_id, target)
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
        sequential_generations(self)
        keys = [services.ASKS_MORE_KEY.format(a) for a in ("hello", "other")]
        cache.delete_many(keys)
        self.addCleanup(cache.delete_many, keys)
        skip_sleep(self)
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
        self.assertIn(f"started {IMG_A} -> {IMG_B}", self.ops()[0][2])  # N1: from -> to
        self.assertEqual(self.sup.rebuild_puts()[0]["expect_image"], IMG_B)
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
            cache.clear()  # needs_approval withdraws the offer (ux round 2); see test_apps_rebuild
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

    def test_a_queued_build_is_checked_again_before_anything_is_sent(self):
        # H2: Update all lists the build, then (before its turn) the catalog
        # entry starts asking for more, is yanked, or the offer goes.
        self.make()
        for change, kind in ((dict(permissions=["alerts", "speakers"]), "needs_approval"),
                             (dict(yanked=True), "not_eligible"),
                             (dict(hub_api=3), "not_eligible")):
            self.publish(version("1.0.0", image=IMG_B))
            self.sup.offer()
            self.assertEqual(len(services.pending_updates(views=services.views_by_id())), 1)
            self.publish(version("1.0.0", image=IMG_B, **change))
            with self.assertRaises(services.RebuildRefused) as ctx:
                services.update_build("hello")
            self.assertEqual(ctx.exception.kind, kind)
        self.sup.state["hello"]["rebuild_available"] = False  # the supervisor no longer offers one
        self.publish(version("1.0.0", image=IMG_B))
        with self.assertRaises(services.RebuildRefused):
            services.update_build("hello")
        self.assertEqual(self.sup.rebuild_puts(), [])
        self.assertEqual(self.fetched, [])
        self.assertTrue(all(not ok for _op, ok, _d in self.ops()))

    def test_a_queued_build_in_update_all_is_refused_not_sent(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()
        views = services.views_by_id()
        self.publish(version("1.0.0", image=IMG_B, yanked=True))
        results = services.update_all(views=views)  # the list was made before the change
        self.assertFalse(results.get("hello", "").startswith("updated"), results)
        self.assertEqual(self.sup.rebuild_puts(), [])
        # ... and when the list still holds it, the send rechecks and refuses.
        self.publish(version("1.0.0", image=IMG_B))
        listed = services.pending_updates(views=views)
        self.publish(version("1.0.0", image=IMG_B, yanked=True))
        with patch.object(services, "pending_updates", return_value=listed):
            results = services.update_all(views=views)
        self.assertTrue(results["hello"].startswith("failed"), results)
        self.assertEqual(self.sup.rebuild_puts(), [])

    def test_a_lost_reply_while_staged_follows_the_target(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()
        self.sup.drop_reply, self.sup.finish_after = True, 2
        services.update_build("hello")
        self.assertEqual(self.sup.state["hello"]["image"], IMG_B)
        self.assertIn(f"updated to {IMG_B}", self.ops()[-1][2])

    def test_a_lost_reply_and_another_build_staged_is_unknown_not_updated(self):
        # Ruling item 5: after the lost answer the supervisor shows another
        # build staged (the nightly pass's, say): nothing ties it to this request.
        self.publish(version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()

        def nightly_staged_another():
            self.sup.state["hello"]["rebuild_target"] = {"image": IMG_C}
            self.sup.status = "installing"

        self.sup.lost_put = nightly_staged_another
        with self.assertRaises(services.OutcomeUnknown):
            services.update_build("hello")
        self.assertIn("outcome unknown", self.ops()[-1][2])
        self.assertFalse(any("updated to" in d or "started" in d for _op, _ok, d in self.ops()))
        self.assertEqual(self.fetched, [])

    def test_a_lost_reply_with_nothing_changed_yet_is_unknown_not_not_updated(self):
        # Ruling item 5: the PUT may still be waiting for the supervisor's
        # lock (admitted later): an unchanged view is not "Not updated".
        self.publish(version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()
        self.sup.lost_put = lambda: None
        with self.assertRaises(services.OutcomeUnknown):
            services.update_build("hello")
        self.assertIn("outcome unknown (no reply)", self.ops()[-1][2])
        # ... and an install with no target in the view is no better.
        self.sup.lost_put = lambda: setattr(self.sup, "status", "installing")
        with self.assertRaises(services.OutcomeUnknown):
            services.update_build("hello")

    def test_losing_the_supervisor_after_its_202_is_unknown_not_not_updated(self):
        # Ruling item 5: acknowledged, then every GET fails. An unreachable supervisor may be
        # restarting: the wait asks again until its deadline, then the outcome is unknown.
        self.publish(version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()
        self.sup.down_after_put = True
        with self.assertRaises(services.OutcomeUnknown):
            services.update_build("hello")
        self.assertIn("outcome unknown (hello: the supervisor couldn't say how the install went within ",
                      self.ops()[-1][2])
        self.assertIn(f"started {IMG_A} -> {IMG_B}", self.ops()[0][2])

    def test_a_build_that_never_left_is_not_updated(self):
        # A refused connection: the PUT never reached it, so "Not updated" is true.
        self.publish(version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()
        with patch.object(supervisor, "put_app", side_effect=supervisor.NotSent("refused")):
            with self.assertRaises(supervisor.NotSent):
                services.update_build("hello")

    def test_a_newer_build_published_after_the_check_is_refused_then_offered(self):
        # Ruling item 3: two catalog snapshots for the same version. The hub
        # checked IMG_B; by the PUT the catalog has IMG_C.
        self.publish(version("1.0.0", image=IMG_B))
        record = self.make()
        self.sup.offer()

        def published():
            self.served = catalog_data(version("1.0.0", image=IMG_C))
            self.sup.offer(image=IMG_C)

        self.sup.during_put = published
        with self.assertRaises(services.RebuildRefused) as ctx:
            services.update_build("hello")
        self.assertEqual(ctx.exception.kind, "digest_changed")
        self.assertEqual(self.sup.rebuild_puts()[-1]["expect_image"], IMG_B)
        self.assertEqual((self.sup.state["hello"]["image"], self.fetched), (IMG_A, []))
        self.assertIn("digest_changed", self.ops()[-1][2])
        self.sup.during_put = None
        # Not retried; the next look (a reload) offers the newer build, which installs.
        offer = services.rebuild_offer(AppInstall.objects.get(pk=record.pk), self.sup.view("hello"))
        self.assertEqual(offer["entry"]["image"], IMG_C)
        self.assertEqual(len(self.sup.rebuild_puts()), 1)
        services.update_build("hello")
        self.assertEqual(self.sup.state["hello"]["image"], IMG_C)

    def test_a_reply_without_a_target_is_unknown_not_updated(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()
        self.sup.no_target = True
        with self.assertRaises(services.OutcomeUnknown):
            services.update_build("hello")
        self.assertIn("outcome unknown (build not reported)", self.ops()[-1][2])
        self.assertFalse(any(ok and "updated to" in d for _op, ok, d in self.ops()))

    def test_still_installing_at_the_deadline_is_unknown(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()
        self.sup.finish_after = 1000
        with self.assertRaises(services.OutcomeUnknown):
            services.update_build("hello", timeout=0)
        self.assertIn("outcome unknown", self.ops()[-1][2])

    def test_the_admin_is_audited(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()
        services.update_build("hello", by="stefan")
        self.assertTrue(all(d.endswith(" by stefan") for _op, _ok, d in self.ops()))
        self.sup.state["hello"].update(image=IMG_A)
        self.sup.offer()
        services.update_all(views=services.views_by_id(), by="stefan")
        self.assertEqual(len(self.ops()), 4)
        self.assertTrue(all(d.endswith(" by stefan") for _op, _ok, d in self.ops()))

    def test_pinned_apps_are_never_in_update_all_or_the_nightly_pass(self):
        from io import StringIO

        from django.core.management import call_command

        self.publish(version("1.1.0", image=IMG_C), version("1.0.0", image=IMG_B))
        self.make("1.1.0", live="1.0.0")
        self.sup.state["hello"]["pinned"] = True
        self.sup.offer()
        self.assertEqual(services.pending_updates(views=services.views_by_id()), [])
        self.assertEqual(services.update_all(views=services.views_by_id()), {})
        with patch("broker.management.commands.app_autoupdate.local_hour", return_value=3):
            call_command("app_autoupdate", "--nightly", stdout=StringIO(), stderr=StringIO())
        self.assertEqual([b for b in self.sup.puts() if b.get("mode") != "settings"], [])
        self.assertEqual(self.sup.state["hello"]["installed_version"], "1.0.0")

    def test_the_nightly_pass_waits_when_the_supervisor_cant_list_its_apps(self):
        from io import StringIO

        from django.core.management import call_command

        self.publish(version("1.1.0"), version("1.0.0"))
        self.make()
        err = StringIO()
        with patch.object(supervisor, "list_apps", side_effect=supervisor.SupervisorUnavailable("down")), \
                patch("broker.management.commands.app_autoupdate.local_hour", return_value=3):
            call_command("app_autoupdate", "--nightly", stdout=StringIO(), stderr=err)
        self.assertIn("app list is unavailable", err.getvalue())
        self.assertEqual([b for b in self.sup.puts() if b.get("mode") != "settings"], [])

    def test_the_nightly_pass_skips_an_unknown_supervisor_then_recovers(self):
        # Ruling item 7: UNKNOWN is not OLD; a pinned app could be moved by a
        # pass that couldn't see the pin. Once it answers NEW, the pass runs.
        from io import StringIO

        from django.core.management import call_command

        self.publish(version("1.1.0"), version("1.0.0"))
        self.make()
        self.sup.healthz_down = True
        err = StringIO()
        with patch("broker.management.commands.app_autoupdate.local_hour", return_value=3):
            call_command("app_autoupdate", "--nightly", stdout=StringIO(), stderr=err)
        self.assertIn("can't be asked", err.getvalue())
        self.assertEqual(self.sup.puts(), [])
        self.assertEqual(AppInstall.objects.get().version, "1.0.0")
        self.sup.healthz_down = False
        with patch("broker.management.commands.app_autoupdate.local_hour", return_value=3):
            call_command("app_autoupdate", "--nightly", stdout=StringIO(), stderr=StringIO())
        self.assertEqual(AppInstall.objects.get().version, "1.1.0")
        self.assertEqual(self.sup.state["hello"]["installed_version"], "1.1.0")

    def test_a_bulk_update_leaves_out_an_app_the_supervisor_doesnt_list(self):
        self.publish(version("1.1.0"), version("1.0.0"))
        self.make()
        views = services.bulk_views()
        self.assertIn("hello", views)
        views.pop("hello")
        self.assertEqual(services.pending_updates(views=views), [])
        self.assertEqual(services.update_all(views=views), {})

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


class OwnedSettingsTests(RebuildTestCase):
    """H3: only the operation that owns ``auto_update`` writes or sends it;
    H4: a new token stands only once the supervisor was sent it."""

    def test_a_stale_record_in_an_update_never_sends_or_writes_the_old_setting(self):
        self.publish(version("1.1.0"), version("1.0.0"))
        stale = self.make()
        self.assertTrue(stale.auto_update)
        AppInstall.objects.filter(pk=stale.pk).update(auto_update=False)  # the switch, meanwhile
        services.upgrade(stale, catalog.find("hello", "1.1.0"))
        self.assertIs(self.sup.puts()[-1]["auto_update"], False)
        self.assertFalse(AppInstall.objects.get().auto_update)

    def test_switched_off_between_the_list_and_the_update_moves_nothing(self):
        # A nightly pass lists the app, then the admin turns auto-update off before the pass reaches it:
        # the pass reads the switch again under the app's lease and sends nothing (the e2e setup race too).
        self.publish(version("1.1.0"), version("1.0.0"))
        self.make()
        real = services.pending_updates

        def listed_then_switched_off(*args, **kwargs):
            listed = real(*args, **kwargs)
            self.assertEqual([r.app_id for r, _, _ in listed], ["hello"])  # never vacuous
            AppInstall.objects.update(auto_update=False)
            return listed

        sent = len(self.sup.puts())
        with patch.object(services, "pending_updates", listed_then_switched_off):
            results = services.update_all(only_auto=True, views=services.bulk_views(), builds=False,
                                          hub_driven=True, by="nightly")
        self.assertEqual(results, {"hello": "skipped: auto-update off"})
        self.assertEqual(len(self.sup.puts()), sent)
        record = AppInstall.objects.get()
        self.assertEqual((record.version, record.auto_update), ("1.0.0", False))
        self.assertEqual(self.sup.state["hello"]["installed_version"], "1.0.0")
        # An admin's own Update all is not an automatic pass: it still updates.
        self.assertEqual(services.update_all(views=services.bulk_views(), builds=False), {"hello": "updated 1.1.0"})

    def test_the_nightly_turn_off_still_owns_it(self):
        self.publish(version("1.1.0"), version("1.0.0"))
        self.make()
        services.update_to_locked("hello", "1.1.0", disable_autoupdate=True)
        self.assertIs(self.sup.puts()[-1]["auto_update"], False)
        self.assertFalse(AppInstall.objects.get().auto_update)

    def test_the_switch_waits_for_a_running_update(self):
        from django.contrib.auth import get_user_model
        from django.contrib.messages import get_messages
        from django.urls import reverse

        from broker import leases

        self.publish(version())
        self.make()
        staff = get_user_model().objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(staff)
        lease = leases.acquire("hello", "update")  # another worker's update
        try:
            response = self.client.post(reverse("hub_settings_app_auto_update", args=["hello"]), {})
        finally:
            lease.release()
        self.assertEqual([str(m) for m in get_messages(response.wsgi_request)],
                         ["Not changed: Hello is updating. Update automatically is still on."])
        self.assertTrue(AppInstall.objects.get().auto_update)
        self.assertEqual(self.sup.puts(), [])
        self.assertFalse(AuditEntry.objects.filter(op="apps.auto_update").exists())

    def test_a_token_is_not_changed_when_the_supervisor_cant_be_asked(self):
        self.publish(version())
        self.make()
        self.sup.healthz_down = True
        with self.assertRaises(supervisor.SupervisorUnavailable):
            services.rotate_token("hello")
        row = AppInstall.objects.get()
        self.assertEqual((row.generation, row.settings_pending), (G(1), False))
        self.assertEqual(self.sup.puts(), [])

    def test_a_token_that_never_left_is_put_back(self):
        self.publish(version())
        self.make()
        with patch.object(services, "_send", side_effect=supervisor.NotSent("refused connection")):
            with self.assertRaises(supervisor.NotSent):
                services.rotate_token("hello")
        row = AppInstall.objects.get()
        self.assertEqual((row.generation, row.settings_pending), (G(1), False))

    def test_a_refused_token_is_put_back(self):
        # Ruling item 4: only a definite refusal rolls it back.
        self.publish(version())
        self.make()
        refused = [supervisor.Invalid("no", 422), supervisor.NotFound("gone", 404),
                   supervisor.Conflict("slot taken", 409, {"kind": "slot_taken"})]
        for exc in refused:
            with patch.object(services, "_send", side_effect=exc):
                with self.assertRaises(type(exc)):
                    services.rotate_token("hello")
            row = AppInstall.objects.get()
            self.assertEqual((row.generation, row.settings_pending), (G(1), False), exc)

    def test_an_unclear_failure_leaves_the_token_pending(self):
        # Ruling item 4: a 5xx, a malformed 2xx, a 401 or a 409 that doesn't
        # say why may have been applied: kept for the nightly resend.
        self.publish(version())
        self.make()
        unclear = [supervisor.SupervisorError("boom", 500), supervisor.SupervisorError("supervisor reply isn't JSON", 200),
                   supervisor.SupervisorError("supervisor refused the token (HTTP 401)", 401),
                   supervisor.Conflict("?", 409)]
        for n, exc in enumerate(unclear):
            AppInstall.objects.filter(app_id="hello").update(settings_pending=False)
            with patch.object(services, "_send", side_effect=exc):
                with self.assertRaises(services.OutcomeUnknown):
                    services.rotate_token("hello")
            row = AppInstall.objects.get()
            self.assertEqual((row.generation, row.settings_pending), (G(2 + n), True), exc)

    def test_a_pending_token_change_refuses_a_new_one(self):
        self.publish(version())
        self.make()
        with patch.object(services, "_send", side_effect=supervisor.SupervisorError("boom", 500)):
            with self.assertRaises(services.OutcomeUnknown):
                services.rotate_token("hello")
        puts = len(self.sup.puts())
        self.sup.state["hello"]["running"] = True  # the supervisor says it runs
        with self.assertRaises(services.TokenChangePending) as ctx:
            services.rotate_token("hello")
        self.assertEqual(str(ctx.exception),
                         "Not changed: the last token change is still finishing. The current token still works. "
                         "Try again in a minute.")
        row = AppInstall.objects.get()
        self.assertEqual((row.generation, row.settings_pending, row.previous_generation, len(self.sup.puts())),
                         (G(2), True, G(1), puts))
        # Token ruling: while pending, the app works with either token.
        from broker.tokens import authenticate, token_for

        old, new = token_for(AppInstall(app_id="hello", generation=G(1))), token_for(row)
        self.assertEqual(authenticate(old).app_id, "hello")
        services.backfill_auto_update()  # the nightly resend delivers it: still not in use
        row = AppInstall.objects.get()
        self.assertEqual((row.settings_pending, row.previous_generation), (True, G(1)))
        self.assertEqual(authenticate(new).app_id, "hello")  # the app signs with it: confirmed
        row = AppInstall.objects.get()
        self.assertEqual((row.settings_pending, row.previous_generation), (False, None))
        self.assertIsNone(authenticate(old))  # retired once confirmed
        services.rotate_token("hello")
        self.assertEqual(AppInstall.objects.get().generation, G(3))
        self.assertEqual(authenticate(new).app_id, "hello")  # taken, not in use yet: still accepted

    def test_a_pending_token_change_of_an_asleep_or_unknown_app_says_when_it_finishes(self):
        self.publish(version())
        self.make()
        with patch.object(services, "_send", side_effect=supervisor.SupervisorError("boom", 500)):
            with self.assertRaises(services.OutcomeUnknown):
                services.rotate_token("hello")
        asleep = ("Not changed: the last token change finishes when Hello next starts. "
                  "The current token still works.")
        self.sup.state["hello"]["running"] = False
        with self.assertRaises(services.TokenChangePending) as ctx:
            services.rotate_token("hello")
        self.assertEqual(str(ctx.exception), asleep)
        self.sup.state["hello"].pop("running")  # no state in the reply: unknown
        self.sup.evidence = False
        with self.assertRaises(services.TokenChangePending) as ctx:
            services.rotate_token("hello")
        self.assertEqual(str(ctx.exception), asleep)
        with patch.object(supervisor, "get_app", side_effect=supervisor.SupervisorUnavailable("down")):
            with self.assertRaises(services.TokenChangePending) as ctx:
                services.rotate_token("hello")
        self.assertEqual(str(ctx.exception), asleep)
        self.assertEqual(AppInstall.objects.get().generation, G(2))

    def test_a_taken_token_change_keeps_the_old_token_until_the_app_uses_the_new_one(self):
        # Reviewer delta item 5: the supervisor's 202 means it stored the token
        # and spawned the restart, not that the app runs it. The old container
        # still serving keeps working both ways until the new token is seen.
        from broker.tokens import authenticate, signing_tokens, token_for

        self.publish(version())
        self.make()
        old = token_for(AppInstall.objects.get())
        services.rotate_token("hello")  # 202
        row = AppInstall.objects.get()
        new = token_for(row)
        self.assertEqual(self.sup.apps["hello"]["token"], new)
        self.assertEqual((row.generation, row.settings_pending, row.previous_generation), (G(2), True, G(1)))
        self.assertEqual([t for t, _g in signing_tokens(row)], [old, new])  # hub→app: old first
        self.assertEqual(authenticate(old).app_id, "hello")  # app→hub from the old container
        self.assertTrue(AppInstall.objects.get().settings_pending)
        services.put_settings(AppInstall.objects.get())  # another 202 confirms nothing either
        self.assertTrue(AppInstall.objects.get().settings_pending)
        self.assertEqual(authenticate(new).app_id, "hello")  # the restarted app signs with the new one
        row = AppInstall.objects.get()
        self.assertEqual((row.settings_pending, row.previous_generation), (False, None))
        self.assertIsNone(authenticate(old))
        self.assertEqual([t for t, _g in signing_tokens(row)], [new])

    def test_a_put_back_token_change_retires_the_new_token(self):
        from broker.tokens import authenticate, token_for

        self.publish(version())
        self.make()
        old = token_for(AppInstall.objects.get())
        new = token_for(AppInstall(app_id="hello", generation=G(2)))
        seen = []

        def refused(record, *args):
            seen.append((authenticate(old) is not None, authenticate(new) is not None))
            raise supervisor.Invalid("no", 422)

        with patch.object(services, "_send", side_effect=refused):
            with self.assertRaises(supervisor.Invalid):
                services.rotate_token("hello")
        self.assertEqual(seen, [(True, True)])  # both while it was being sent
        row = AppInstall.objects.get()
        self.assertEqual((row.generation, row.settings_pending, row.previous_generation), (G(1), False, None))
        self.assertEqual(authenticate(old).app_id, "hello")
        self.assertIsNone(authenticate(new))

    def test_only_a_pending_change_keeps_the_previous_token(self):
        # A stray previous generation without a pending change is never accepted.
        from broker.tokens import authenticate, previous_token, token_for

        self.publish(version())
        self.make()
        AppInstall.objects.update(generation=G(2), previous_generation=G(1), settings_pending=False)
        row = AppInstall.objects.get()
        self.assertEqual(previous_token(row), "")
        self.assertIsNone(authenticate(token_for(AppInstall(app_id="hello", generation=G(1)))))

    def test_an_old_supervisor_never_gets_a_token_change(self):
        self.publish(version())
        self.make()
        self.sup.flag = 0
        with self.assertRaises(supervisor.Unsupported):
            services.rotate_token("hello")
        row = AppInstall.objects.get()
        self.assertEqual((row.generation, row.settings_pending, self.sup.puts()), (G(1), False, []))

    def test_a_token_sent_without_an_answer_stays_pending_and_is_resent(self):
        self.publish(version())
        self.make()
        lost = supervisor.SupervisorUnavailable("timed out")
        with patch.object(services, "_send", side_effect=[lost] * (services.TOKEN_RESENDS + 1)):
            with self.assertRaises(services.OutcomeUnknown):
                services.rotate_token("hello")
        row = AppInstall.objects.get()
        self.assertEqual((row.generation, row.settings_pending), (G(2), True))
        self.assertEqual(services.backfill_auto_update(), ["hello"])  # the next pass resends it
        row = AppInstall.objects.get()
        self.assertEqual((row.generation, row.settings_pending), (G(2), True))  # delivered, not yet in use
        from broker.tokens import token_for

        self.assertEqual(self.sup.apps["hello"]["token"], token_for(row))
        self.assertEqual(self.sup.puts()[-1]["mode"], "settings")

    def test_a_resend_that_gets_through_delivers_it(self):
        self.publish(version())
        self.make()
        real = services._send
        calls = []

        def flaky(*a, **kw):
            calls.append(1)
            if len(calls) == 1:
                raise supervisor.SupervisorUnavailable("timed out")
            return real(*a, **kw)

        with patch.object(services, "_send", side_effect=flaky):
            services.rotate_token("hello")  # no OutcomeUnknown: the supervisor has it
        row = AppInstall.objects.get()
        self.assertEqual((row.generation, row.settings_pending, len(calls)), (G(2), True, 2))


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


class BuildGenerationTests(RebuildTestCase):
    """A token generation identifies ONE build. An update or a rebuild the hub asks for mints the attempt's
    one generation, recorded (generation → build) before the request, so the new container's first broker
    call already carries a token tied to its build. A put-back or a rollback goes back to an existing
    generation: nothing is minted or overwritten. Every change goes through settings_pending."""

    def issued(self):
        from broker.models import IssuedGeneration

        return sorted(IssuedGeneration.objects.filter(app_id="hello").values_list("generation", "image"))

    def watch_puts(self):
        """What the hub had recorded for the token in each PUT, at the moment it was sent."""
        seen, real = [], supervisor.put_app

        def put_app(app_id, **kw):
            row = AppInstall.objects.get(app_id=app_id)
            sent = [g for g in (row.generation, row.previous_generation) if g and
                    tokens.app_token(tokens.settings.SECRET_KEY, app_id, g) == kw["token"]]
            seen.append((kw.get("mode"), sent[0] if sent else None,
                         tokens.image_of(app_id, sent[0]) if sent else None, row.settings_pending))
            return real(app_id, **kw)

        patcher = patch.object(supervisor, "put_app", side_effect=put_app)
        patcher.start()
        self.addCleanup(patcher.stop)
        return seen

    def test_a_rebuild_sends_a_token_recorded_for_the_new_build_before_the_request(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()
        seen = self.watch_puts()
        services.update_build("hello")
        self.assertEqual(seen[0], (supervisor.REBUILD, G(2), IMG_B, True))
        self.assertEqual(self.issued(), [(G(1), ""), (G(2), IMG_B)])  # one mint for the attempt
        row = AppInstall.objects.get()
        self.assertEqual((row.generation, row.previous_generation, row.settings_pending), (G(2), G(1), True))
        # The new container signs with it: confirmed, the old build's token retired.
        self.assertEqual(tokens.authenticate(tokens.token_for(row)), row)
        row.refresh_from_db()
        self.assertEqual((row.settings_pending, row.previous_generation), (False, None))

    def test_an_update_sends_a_token_recorded_for_the_new_version_before_the_request(self):
        self.publish(version("1.1.0", image=IMG_C), version("1.0.0", image=IMG_A))
        self.make()
        seen = self.watch_puts()
        services.update_to("hello", "1.1.0")
        installs = [s for s in seen if s[0] == supervisor.INSTALL]
        self.assertEqual(installs[0], (supervisor.INSTALL, G(2), IMG_C, True))
        self.assertEqual(self.issued(), [(G(1), ""), (G(2), IMG_C)])

    def test_a_retry_of_the_same_build_mints_nothing_more(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()
        self.sup.drop_reply = self.sup.down_after_put = True
        with self.assertRaises(services.OutcomeUnknown):
            services.update_build("hello")
        # A lost reply: it may have been taken, so the new token stays (pending) and is resent.
        row = AppInstall.objects.get()
        self.assertEqual((row.generation, row.previous_generation, row.settings_pending), (G(2), G(1), True))
        self.sup.drop_reply = self.sup.down_after_put = False
        self.sup.state["hello"]["image"] = IMG_A
        self.sup.offer()
        from broker.models import AppLease

        AppLease.objects.all().delete()  # the lost attempt's lease, held for its unknown outcome, ended
        services.update_build("hello")
        self.assertEqual(self.issued(), [(G(1), ""), (G(2), IMG_B)])

    def test_a_request_never_taken_puts_the_existing_generation_back(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()
        for refusal in ("not sent", "refused"):
            with self.subTest(refusal):
                if refusal == "not sent":
                    with patch.object(supervisor, "put_app", side_effect=supervisor.NotSent("refused")), \
                            self.assertRaises(supervisor.NotSent):
                        services.update_build("hello")
                else:
                    self.sup.refuse = (409, "version_mismatch")
                    with self.assertRaises(services.RebuildRefused):
                        services.update_build("hello")
                    self.sup.refuse = None
                row = AppInstall.objects.get()
                self.assertEqual((row.generation, row.previous_generation, row.settings_pending),
                                 (G(1), None, False))
        # Each attempt minted once; the put-back minted and overwrote nothing.
        self.assertEqual(self.issued(), [(G(1), ""), (G(2), IMG_B), (G(3), IMG_B)])

    def test_a_failed_build_goes_back_to_the_generation_of_the_build_that_still_runs(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.make()
        self.sup.offer()
        self.sup.outcome = "verify"
        seen = self.watch_puts()
        with self.assertRaises(services.InstallFailed):
            services.update_build("hello")
        # The settings put back carry the old build's token (an existing generation: no mint).
        self.assertEqual([s[:3] for s in seen], [(supervisor.REBUILD, G(2), IMG_B), (supervisor.SETTINGS, G(1), "")])
        self.assertEqual(self.issued(), [(G(1), ""), (G(2), IMG_B)])
        row = AppInstall.objects.get()
        self.assertEqual((row.generation, row.previous_generation, row.settings_pending), (G(1), G(2), True))
        # The old build is seen using its token: confirmed, the failed build's retired.
        tokens.authenticate(tokens.token_for(row))
        row.refresh_from_db()
        self.assertEqual((row.generation, row.previous_generation, row.settings_pending), (G(1), None, False))

    def test_a_failed_update_goes_back_to_the_old_versions_generation(self):
        self.publish(version("1.1.0", image=IMG_C), version("1.0.0", image=IMG_A))
        self.make()
        seen = self.watch_puts()
        with patch.object(services, "_finish", side_effect=services.InstallFailed("nope")), \
                self.assertRaises(services.InstallFailed):
            services.update_to("hello", "1.1.0")
        self.assertEqual([s[:3] for s in seen], [(supervisor.INSTALL, G(2), IMG_C), (supervisor.INSTALL, G(1), "")])
        self.assertEqual(self.issued(), [(G(1), ""), (G(2), IMG_C)])
        row = AppInstall.objects.get()
        self.assertEqual((row.version, row.generation, row.previous_generation), ("1.0.0", G(1), G(2)))

    def test_a_rotation_keeps_the_build(self):
        record = self.make(admitted_image=IMG_A)
        with patch.object(services, "_send"):
            services.rotate_token("hello")
        self.assertEqual(self.issued(), [(G(1), IMG_A), (G(2), IMG_A)])
        self.assertEqual(AppInstall.objects.get(pk=record.pk).settings_pending, True)


class SaveFieldsTests(TestCase):
    """A stale AppInstall instance never writes back the manifest or the image
    it was verified for (a verified fetch may have replaced them since)."""

    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        sequential_generations(self)

    def winner(self, record):
        AppInstall.objects.filter(pk=record.pk).update(
            manifest=manifest(id="hello", version="1.0.0", name="B"), manifest_image=IMG_B,
            manifest_fetched_at=timezone.now())

    def test_a_full_save_of_an_existing_row_is_refused(self):
        # H6: the backstop needs explicit fields; a stale full save can't
        # write back the manifest or the image the winner verified.
        record = make_install("hello", runtime=AppInstall.CONTAINER, version="1.0.0", manifest_image=IMG_A,
                              manifest_fetched_at=timezone.now())
        stale = AppInstall.objects.get(pk=record.pk)
        self.winner(record)
        stale.auto_update = False
        for call in (lambda: stale.save(), lambda: stale.save(force_update=True), lambda: stale.save(using="default"),
                     lambda: stale.save(False, False), lambda: stale.save(False, True, "default"),
                     lambda: stale.save(False, False, None, None)):
            with self.assertRaises(TypeError):
                call()
        row = AppInstall.objects.get(pk=record.pk)
        self.assertEqual((row.manifest_image, row.manifest["name"], row.auto_update), (IMG_B, "B", True))
        AppInstall(app_id="other", runtime=AppInstall.CONTAINER, version="1.0.0").save()  # a new row still saves

    def test_a_stale_token_or_settings_change_keeps_it_too(self):
        record = make_install("hello", runtime=AppInstall.CONTAINER, version="1.0.0", manifest_image=IMG_A,
                              manifest_fetched_at=timezone.now())
        stale = AppInstall.objects.get(pk=record.pk)
        self.winner(record)
        stale.generation += 1
        stale.save(update_fields=["generation", "updated"])
        with patch.object(services, "_send"), \
                patch.object(supervisor, "capabilities", return_value=supervisor.NEW):
            services.rotate_token("hello")
        row = AppInstall.objects.get(pk=record.pk)
        self.assertEqual((row.manifest_image, row.generation), (IMG_B, G(3)))

    def test_setting_a_manifest_on_purpose_still_saves_it(self):
        record = make_install("hello", runtime=AppInstall.CONTAINER, version="1.0.0")
        record = AppInstall.objects.get(pk=record.pk)
        record.manifest = manifest(id="hello", name="Mine")
        record.save(update_fields=["manifest"])
        self.assertEqual(AppInstall.objects.get(pk=record.pk).manifest["name"], "Mine")

    def test_the_admin_change_form_saves_only_what_changed(self):
        from django.contrib.auth import get_user_model
        from django.forms import MultiWidget
        from django.urls import reverse

        record = make_install("hello", runtime=AppInstall.CONTAINER, version="1.0.0", manifest_image=IMG_A,
                              manifest_fetched_at=timezone.now())
        admin = AppInstallAdmin(AppInstall, AdminSite())
        for field in ("manifest", "manifest_image", "manifest_fetched_at", "generation", "install_attempt",
                      "auto_update", "settings_pending"):
            self.assertIn(field, admin.get_readonly_fields(None, record))
        root = get_user_model().objects.create_superuser("root", password="pw")
        self.client.force_login(root)
        url = reverse("admin:broker_appinstall_change", args=[record.pk])
        page = self.client.get(url)  # the admin opens the form (a copy from before the winner's fetch)
        self.assertEqual(page.status_code, 200)
        form = page.context["adminform"].form
        data = {"_save": "Save"}
        for bound in form:  # what the browser posts back for the rendered form
            value = bound.field.prepare_value(bound.value())
            widget = bound.field.widget
            if isinstance(widget, MultiWidget):
                for i, part in enumerate(widget.decompress(value)):
                    data[f"{bound.html_name}_{i}"] = "" if part is None else str(part)
            elif value is not None and value is not False:
                data[bound.html_name] = "on" if value is True else value
            if bound.field.show_hidden_initial:  # fields with a callable default
                data[bound.html_initial_name] = data.get(bound.html_name, "")
        self.winner(record)  # a verified fetch for B lands while the form is open
        data.pop("enabled", None)  # the admin turns the app off
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302, getattr(response, "context", None)
                         and response.context["adminform"].form.errors)
        row = AppInstall.objects.get(pk=record.pk)
        self.assertEqual((row.enabled, row.manifest_image, row.manifest["name"]), (False, IMG_B, "B"))
