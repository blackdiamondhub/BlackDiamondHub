"""Which apps guests can use (#469): the helper, the verified manifest binding
and the writes. The surfaces that ask it are tested in
``broker/tests/test_guest_gate.py`` and ``hub/tests/test_guest_surfaces.py``.

Test ids (T1, T25, ...) are the plan's on issue #469."""
import threading
import uuid
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import AnonymousUser, User
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from broker import remote, services, supervisor, visitor
from broker.models import AppInstall
from broker.tests.base import TEST_IMAGE, make_install, manifest, reset_broker, supervisor_runs_installs
from hub import guest_access
from hub.plugins import ADMIN, GUEST
from hub_settings.models import GuestShares

SUPERVISOR = {"BDH_SUPERVISOR_SOCKET": "/run/test.sock", "BDH_SUPERVISOR_TOKEN": "t" * 64}
REAL_ENABLED = supervisor.enabled  # some classes patch it; this reads the settings
ADMIN_ONLY_TILE = [{"title": "Cams", "url": "/cams/", "url_name": "x", "icon": "", "section": "lodge",
                    "modes": ["admin"]}]


def guest_app(app_id="cams", **kw):
    """A catalog app with a current manifest that has something for guests."""
    fields = {"runtime": AppInstall.CONTAINER, "version": "1.2.0", "manifest_fetched_at": timezone.now(),
              "manifest": manifest(id=app_id)}
    fields.update(kw)
    return make_install(app_id, **fields)


def set_shared(*ids):
    GuestShares.objects.update_or_create(pk=1, defaults={"apps": sorted(ids), "revision": 1})
    guest_access.invalidate()


def view(app_id="cams", image="img-a", version="1.2.0", **kw):
    return {"app_id": app_id, "status": "installed", "installed_version": version, "image": image,
            "upgrade_stage": None, **kw}


class GuestTestCase(TestCase):
    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        guest_access.invalidate()
        self.addCleanup(guest_access.invalidate)
        if not supervisor.enabled():
            supervisor_runs_installs(self)  # classes about verification turn the real one on

    def supervisor_says(self, *views, error=None):
        """The supervisor is on and lists ``views`` (or raises ``error``)."""
        on = mock.patch.object(supervisor, "enabled", return_value=True)
        on.start()
        self.addCleanup(on.stop)
        listing = mock.patch.object(supervisor, "list_apps",
                                    side_effect=error or (lambda: list(views)))
        listing.start()
        self.addCleanup(listing.stop)
        guest_access.invalidate()


class WhoTests(GuestTestCase):
    """T1: admin is an active staff account, everywhere."""

    def users(self):
        return {
            "anonymous": AnonymousUser(),
            "non-staff": User.objects.create_user("member"),
            "inactive staff": User.objects.create_user("old", is_staff=True, is_active=False),
            "staff": User.objects.create_user("admin", is_staff=True),
        }

    def test_only_active_staff_is_admin(self):
        got = {name: guest_access.is_admin(u) for name, u in self.users().items()}
        self.assertEqual(got, {"anonymous": False, "non-staff": False, "inactive staff": False, "staff": True})

    def test_home_page_sdk_identity_and_principal_agree(self):
        for name, user in self.users().items():
            if not user.is_authenticated or not user.is_active:
                continue
            with self.subTest(name):
                self.client.force_login(user)
                key = self.client.session.session_key
                mode = self.client.get("/").context["hub_mode"]
                who = visitor.principal(key, "hub.local:9100")
                want = ADMIN if user.is_staff else GUEST
                self.assertEqual((mode, who.mode, who.ident["mode"], who.admin), (want, want, want, user.is_staff))
                self.client.logout()

    def test_native_clients_are_anonymous_even_with_a_staff_cookie(self):
        self.client.force_login(User.objects.create_user("admin", is_staff=True))
        who = visitor.principal(self.client.session.session_key, "hub.local:9100", native=True)
        self.assertFalse(who.admin)
        self.assertEqual((who.session_key, who.ident["mode"]), ("", GUEST))
        self.assertNotIn("u", who.ident)


class AllowedTests(GuestTestCase):
    """T2 (the decision every surface asks): shared, hidden, missing,
    ineligible, disabled, updating, external; admins and the hub's own apps."""

    def test_matrix(self):
        guest_app("shared")
        guest_app("hidden")
        guest_app("ineligible", manifest=manifest(id="ineligible", tiles=ADMIN_ONLY_TILE, hooks=["status"]))
        guest_app("disabled", enabled=False)
        guest_app("updating", version_changed=timezone.now() + timedelta(seconds=1))
        guest_app("skewed", version="1.3.0")  # the stored manifest is 1.2.0's
        guest_app("nomanifest", manifest_fetched_at=None)
        make_install("external", manifest=manifest(id="external"))
        ids = ["shared", "ineligible", "disabled", "updating", "skewed", "nomanifest", "external", "missing"]
        set_shared(*ids)
        got = {a: guest_access.allowed(a, False) for a in [*ids, "hidden"]}
        self.assertEqual(got, {"shared": True, "hidden": False, "ineligible": False, "disabled": False,
                               "updating": False, "skewed": False, "nomanifest": False, "external": False,
                               "missing": False})
        self.assertTrue(all(guest_access.allowed(a, True) for a in got))
        self.assertFalse(guest_access.allowed("", False))

    def test_the_hubs_own_apps_are_always_allowed(self):
        local = sorted(guest_access.local_ids())
        self.assertTrue(local)
        self.assertTrue(all(guest_access.allowed(a, False) for a in local))

    def test_no_saved_list_fails_closed(self):
        guest_app()
        set_shared("cams")
        self.assertTrue(guest_access.allowed("cams", False))
        GuestShares.objects.all().delete()
        guest_access.invalidate()
        self.assertFalse(guest_access.allowed("cams", False))
        self.assertFalse(guest_access.has_list())

    def test_a_database_error_fails_closed(self):
        guest_app()
        set_shared("cams")
        with mock.patch.object(guest_access, "_load_shares", side_effect=RuntimeError("db down")):
            guest_access.invalidate()
            self.assertFalse(guest_access.allowed("cams", False))

    def test_visible_filters_specs_and_the_signature_follows(self):
        guest_app("a")
        guest_app("b")
        set_shared("a")
        specs = [mock.Mock(id="a"), mock.Mock(id="b")]
        self.assertEqual([s.id for s in guest_access.visible(specs, GUEST)], ["a"])
        self.assertEqual(len(guest_access.visible(specs, ADMIN)), 2)
        before = guest_access.view_signature(GUEST)
        admin = guest_access.view_signature(ADMIN)
        set_shared("a", "b")
        self.assertNotEqual(guest_access.view_signature(GUEST), before)
        self.assertEqual(guest_access.view_signature(ADMIN), admin)


class CrossProcessTests(GuestTestCase):
    """T16: a write made in another process reaches this one within CACHE_TTL."""

    def test_another_process_write_applies_within_two_seconds(self):
        self.assertLessEqual(guest_access.CACHE_TTL, 2.0)
        guest_app()
        set_shared()
        clock = [1000.0]
        with mock.patch.object(guest_access.time, "monotonic", lambda: clock[0]):
            guest_access.invalidate()
            self.assertFalse(guest_access.allowed("cams", False))
            # Another process: the row changes without this one's invalidate().
            GuestShares.objects.filter(pk=1).update(apps=["cams"], revision=2)
            clock[0] += guest_access.CACHE_TTL - 0.1
            self.assertFalse(guest_access.allowed("cams", False))  # still cached
            clock[0] += 0.2
            self.assertTrue(guest_access.allowed("cams", False))


@override_settings(**SUPERVISOR)
class VerifiedImageTests(GuestTestCase):
    """R4/R5: guests see an app only while its stored manifest is the running image's."""

    def test_t27_same_version_replacement_hides_until_refetched(self):
        guest_app(manifest_image="img-a")
        set_shared("cams")
        self.supervisor_says(view(image="img-a"))
        self.assertTrue(guest_access.allowed("cams", False))
        self.supervisor_says(view(image="img-b"))  # same version, another image
        self.assertFalse(guest_access.allowed("cams", False))
        self.assertEqual(guest_access.needs_verify(), ["cams"])

    def test_not_running_the_stored_version_hides(self):
        guest_app(manifest_image="img-a")
        set_shared("cams")
        for name, v in {"upgrading": view(upgrade_stage="pulled"), "installing": view(status="installing"),
                        "failed": view(status="failed"), "other version": view(version="1.3.0"),
                        "gone": view(app_id="other")}.items():
            with self.subTest(name):
                self.supervisor_says(v)
                self.assertFalse(guest_access.allowed("cams", False))

    def test_r4_migration_replacement_denial_and_recovery_on_start(self):
        # The seed is intent, not proof of the running image (R-4): a migrated
        # (never verified) app is hidden while the supervisor is on, a guest
        # never wakes it, and it comes back once a legitimate start verifies it.
        from broker import lifecycle

        guest_app(manifest_image=None, manifest=manifest(id="cams", version=None))
        set_shared("cams")
        self.supervisor_says(view(image="img-a"))
        self.assertFalse(guest_access.allowed("cams", False), "migrated, not verified yet")
        self.assertEqual(guest_access.needs_verify(), ["cams"])
        self.assertEqual(guest_access.legacy_shared(), ["cams"])
        # Same-version replacement while unverified: still hidden, and the
        # supervisor being down doesn't make it visible.
        self.supervisor_says(view(image="img-b"))
        self.assertFalse(guest_access.allowed("cams", False))
        self.supervisor_says(error=supervisor.SupervisorUnavailable("down"))
        self.assertFalse(guest_access.allowed("cams", False))
        # A guest's request is denied without a wake.
        self.supervisor_says(view(image="img-b"))
        with mock.patch.object(lifecycle, "ensure_running") as wake, \
                mock.patch.object(remote, "verify_later") as verify:
            self.assertFalse(guest_access.allowed("cams", False))
        wake.assert_not_called()
        verify.assert_not_called()
        # A legitimate start: the hub fetches the manifest from the running image.
        from django.db import connections

        with mock.patch.object(supervisor, "get_app", return_value=view(image="img-b")), \
                mock.patch.object(remote, "signed_request", return_value=Response(manifest(id="cams"))), \
                mock.patch.object(connections, "close_all"):
            remote._verify("cams")
        guest_access.invalidate()
        self.assertEqual(AppInstall.objects.get().manifest_image, "img-b")
        self.assertTrue(guest_access.allowed("cams", False))
        self.assertEqual(guest_access.needs_verify(), [])

    def test_r4_wake_legacy_wakes_only_legacy_shared_apps(self):
        import io

        from django.core.management import call_command

        guest_app("legacy", manifest_image=None)
        guest_app("hidden_legacy", manifest_image=None)
        guest_app("replaced", manifest_image="img-old")
        set_shared("legacy", "replaced")
        self.supervisor_says(view("legacy"), view("hidden_legacy"), view("replaced"))
        woke = {}

        def fetch(install, wake=True, **kw):
            woke[install.app_id] = wake
            raise remote.RemoteError("asleep")

        with mock.patch.object(remote, "fetch_manifest", side_effect=fetch):
            call_command("guest_verify", "--wake-legacy", stdout=io.StringIO(), stderr=io.StringIO())
        self.assertEqual(woke, {"legacy": True, "hidden_legacy": False, "replaced": False})
        woke.clear()
        with mock.patch.object(remote, "fetch_manifest", side_effect=fetch):
            call_command("guest_verify", stdout=io.StringIO(), stderr=io.StringIO())
        self.assertEqual(set(woke.values()), {False})

    def test_an_unverified_fetch_and_a_supervisor_error_hide(self):
        guest_app(manifest_image="")
        set_shared("cams")
        self.supervisor_says(view(image="img-a"))
        self.assertFalse(guest_access.allowed("cams", False))
        AppInstall.objects.update(manifest_image="img-a")
        self.supervisor_says(error=supervisor.SupervisorUnavailable("down"))
        self.assertFalse(guest_access.allowed("cams", False))

    def test_needs_verify_lists_every_unverified_enabled_app(self):
        guest_app("shared", manifest_image=None)
        guest_app("ok", manifest_image="img-a")
        guest_app("opted", manifest_image="", guest_opt_in=True)
        guest_app("other", manifest_image="")
        guest_app("off", manifest_image=None, enabled=False)
        set_shared("shared", "ok")
        self.supervisor_says(view("shared"), view("ok"), view("opted"), view("other"), view("off"))
        self.assertEqual(guest_access.needs_verify(), ["opted", "other", "shared"])


class SleepingSupervisor:
    """A supervisor for :class:`WakeIdleTests`: each app's view (``image``, ``desired``, ``running``); a
    conditional start (``if_desired``) only starts an app whose desired state matches, as the real one."""

    def __init__(self, test, transport=True, **apps):
        # Per app also ``on_fetch(app)`` (runs as the app answers a manifest fetch) and ``manifest``.
        self.apps = {a: {"image": "img-b", "desired": "idle", "running": False, **v} for a, v in apps.items()}
        self.starts = []
        for name, fake in (("enabled", lambda: True), ("list_apps", self.list_apps), ("get_app", self.get_app),
                           ("start", self.start)):
            patcher = mock.patch.object(supervisor, name, side_effect=fake)
            patcher.start()
            test.addCleanup(patcher.stop)
        fakes = [(remote, "verify_later", lambda app_id: None)] + ([(remote, "send_signed", self.send)] if transport else [])
        for target, name, fake in fakes:
            patcher = mock.patch.object(target, name, side_effect=fake)
            patcher.start()
            test.addCleanup(patcher.stop)
        guest_access.invalidate()

    def get_app(self, app_id, **kw):
        a = self.apps[app_id]
        return view(app_id, image=a["image"], desired=a["desired"], running=a["running"])

    def list_apps(self):
        return [{k: v for k, v in self.get_app(a).items() if k != "running"} for a in self.apps]  # as GET /apps

    def start(self, app_id, wait=True, if_desired=None, **kw):
        self.starts.append((app_id, if_desired))
        a = self.apps[app_id]
        if if_desired is not None and a["desired"] != if_desired:
            raise supervisor.Conflict(f"{app_id}: desired_changed")
        a.update(running=True, desired="running")
        return {"app_id": app_id, "running": True, "healthy": True}

    def send(self, install, send):
        import requests

        a = self.apps[install.app_id]
        if not a["running"]:
            raise requests.ConnectionError("no answer")
        if a.get("on_fetch"):
            a["on_fetch"](a)
        return Response(a.get("manifest") or manifest(id=install.app_id))


@override_settings(**SUPERVISOR)
class WakeIdleTests(GuestTestCase):
    """bdh-app-announcements#13: the supervisor rebuilt an on-demand app while it slept (its nightly
    rebuild), so the hub held it (``remote.dispatchable``) and its home shortcuts vanished until someone
    opened it. The periodic pass starts one such app, only while the supervisor has it idle, to verify it."""

    def setUp(self):
        super().setUp()
        from appliances import bindings

        admit = mock.patch.object(bindings, "admit_running")
        self.admitted = admit.start()
        self.addCleanup(admit.stop)

    def asleep(self, app_id="announcements"):
        return guest_app(app_id, manifest_image="img-a", lifecycle="on_demand")

    def run_pass(self, *flags):
        import io

        from django.core.management import call_command

        out, err = io.StringIO(), io.StringIO()
        call_command("guest_verify", *flags, stdout=out, stderr=err)
        guest_access.invalidate()
        return out.getvalue() + err.getvalue()

    def test_an_app_rebuilt_while_asleep_comes_back_on_the_next_pass(self):
        from broker.models import AuditEntry

        install = self.asleep()
        sup = SleepingSupervisor(self, announcements={})
        self.assertFalse(remote.dispatchable(install), "rebuilt while asleep: held, shortcuts hidden")
        # Before the fix nothing woke it: a plain pass leaves it held.
        self.run_pass()
        self.assertEqual(sup.starts, [])
        self.assertEqual(guest_access.needs_verify(), ["announcements"])
        self.run_pass("--wake-idle")
        self.assertEqual(sup.starts, [("announcements", "idle")], "a conditional start, never a forced one")
        install.refresh_from_db()
        self.assertEqual(install.manifest_image, "img-b")
        self.assertTrue(remote.dispatchable(install), "its shortcuts, status and settings are back")
        self.assertEqual(guest_access.needs_verify(), [])
        self.admitted.assert_called_once()
        # The hub's start and the check, audited apart.
        self.assertEqual([(e.op, e.app_id, e.allowed) for e in AuditEntry.objects.order_by("id")],
                         [("app.wake", "announcements", True), ("app.verify", "announcements", True)])
        self.assertTrue(all(e.detail.startswith("actor=hub") for e in AuditEntry.objects.all()))

    def test_never_starts_an_app_an_admin_stopped_an_always_app_or_one_not_waiting(self):
        self.asleep("stopped_by_admin")
        guest_app("always_on", manifest_image="img-a", lifecycle="always")
        guest_app("verified", manifest_image="img-b", lifecycle="on_demand")
        sup = SleepingSupervisor(self, stopped_by_admin={"desired": "stopped"}, always_on={}, verified={})
        self.run_pass("--wake-idle")
        self.assertEqual(sup.starts, [])
        self.assertEqual(guest_access.needs_verify(), ["always_on", "stopped_by_admin"])

    def test_an_admin_stop_racing_the_start_wins(self):
        from broker.models import AuditEntry

        install = self.asleep()
        sup = SleepingSupervisor(self, announcements={})
        real = sup.start

        def stopped_meanwhile(app_id, **kw):
            sup.apps[app_id]["desired"] = "stopped"  # the admin's stop lands between the list and the start
            return real(app_id, **kw)

        supervisor.start.side_effect = stopped_meanwhile
        out = self.run_pass("--wake-idle")
        self.assertIn("not started", out)
        self.assertFalse(sup.apps["announcements"]["running"])
        self.assertEqual(len(sup.starts), 1)
        install.refresh_from_db()
        self.assertEqual(install.manifest_image, "img-a")
        self.admitted.assert_not_called()
        self.assertFalse(AuditEntry.objects.get(op="app.wake").allowed)
        self.assertFalse(AuditEntry.objects.filter(op="app.verify").exists(), "nothing was checked")

    def test_one_app_per_pass_and_one_that_wont_start_doesnt_keep_the_others_waiting(self):
        from broker.management.commands import guest_verify

        for app_id in ("a_broken", "b_app", "c_app"):
            self.asleep(app_id)
        sup = SleepingSupervisor(self, a_broken={}, b_app={}, c_app={})
        real = sup.start

        def start(app_id, **kw):
            if app_id == "a_broken":
                sup.starts.append((app_id, kw.get("if_desired")))
                return {"app_id": app_id, "running": False, "healthy": False}
            return real(app_id, **kw)

        supervisor.start.side_effect = start
        for n in range(4):
            with mock.patch.object(guest_verify.time, "time", return_value=n * guest_verify.PASS_EVERY + 1):
                self.run_pass("--wake-idle")
            self.assertEqual(len(sup.starts), n + 1, "at most one start per pass")
        self.assertEqual(guest_access.needs_verify(), ["a_broken"])
        self.assertEqual({app_id for app_id, _ in sup.starts}, {"a_broken", "b_app", "c_app"})

    def test_apps_on_the_home_screen_are_started_before_the_rest(self):
        # Generic, from the last accepted manifest: quick actions (shortcuts), tiles or a tile status.
        from broker.management.commands import guest_verify

        plain = {"tiles": [], "hooks": ["run_action"]}
        guest_app("a_plain", manifest_image="img-a", lifecycle="on_demand", manifest=manifest(id="a_plain", **plain))
        guest_app("b_plain", manifest_image="img-a", lifecycle="on_demand", manifest=manifest(id="b_plain", **plain))
        guest_app("y_tile", manifest_image="img-a", lifecycle="on_demand",
                  manifest=manifest(id="y_tile", hooks=["run_action"]))
        guest_app("z_quick", manifest_image="img-a", lifecycle="on_demand",
                  manifest=manifest(id="z_quick", tiles=[], hooks=["shortcuts", "run_shortcut"]))
        self.assertEqual([guest_verify.on_home(i) for i in AppInstall.objects.order_by("app_id")],
                         [False, False, True, True])
        sup = SleepingSupervisor(self, a_plain={}, b_plain={}, y_tile={}, z_quick={})
        for n in range(4):
            with mock.patch.object(guest_verify.time, "time", return_value=n * guest_verify.PASS_EVERY + 1):
                self.run_pass("--wake-idle")
        started = [app_id for app_id, _ in sup.starts]
        self.assertEqual(len(started), 4, "one start per pass")
        self.assertEqual(set(started[:2]), {"y_tile", "z_quick"}, "home-screen apps first")
        self.assertEqual(set(started[2:]), {"a_plain", "b_plain"})

    def test_a_held_app_with_quick_actions_is_picked_before_one_without(self):
        from broker.management.commands import guest_verify

        # "a_" sorts first, so a plain rotation would pick it on this pass.
        guest_app("a_none", manifest_image="img-a", lifecycle="on_demand",
                  manifest=manifest(id="a_none", tiles=[], hooks=[]))
        guest_app("b_quick", manifest_image="img-a", lifecycle="on_demand",
                  manifest=manifest(id="b_quick", tiles=[], hooks=["shortcuts", "run_shortcut"]))
        sup = SleepingSupervisor(self, a_none={}, b_quick={})
        with mock.patch.object(guest_verify.time, "time", return_value=1):
            self.run_pass("--wake-idle")
        self.assertEqual(sup.starts, [("b_quick", "idle")])
        self.assertEqual(guest_access.needs_verify(), ["a_none"])
    def snapshot(self, install):
        install.refresh_from_db()
        return (install.manifest, install.manifest_image, install.granted_permissions, install.manifest_fetched_at)

    def test_a_start_the_supervisor_made_is_never_repeated_by_the_transport(self):
        # Reviewer item 2: one conditional start; the check doesn't wake. The start "succeeds" but the
        # app isn't up yet: before, the transport's connection-error retry sent a second start.
        from broker.models import AuditEntry

        install = self.asleep()
        sup = SleepingSupervisor(self, announcements={})
        before = self.snapshot(install)

        def started_but_not_up(app_id, **kw):
            sup.starts.append((app_id, kw.get("if_desired")))
            return {"app_id": app_id, "running": True, "healthy": True}

        supervisor.start.side_effect = started_but_not_up
        self.run_pass("--wake-idle")
        self.assertEqual(sup.starts, [("announcements", "idle")])
        self.assertEqual(self.snapshot(install), before)
        self.admitted.assert_not_called()
        self.assertEqual([(e.op, e.allowed) for e in AuditEntry.objects.order_by("id")],
                         [("app.wake", True), ("app.verify", False)])

    def test_an_app_someone_opened_meanwhile_is_checked_without_a_hub_wake(self):
        from broker.models import AuditEntry

        install = self.asleep()
        sup = SleepingSupervisor(self, announcements={})
        real, asked = sup.get_app, []

        def opened_meanwhile(app_id, **kw):
            asked.append(app_id)
            if len(asked) == 3:  # after the plain check found it stopped (its image, then _ready)
                sup.apps[app_id]["running"] = True  # an admin opened it: the page started it
            return real(app_id, **kw)

        supervisor.get_app.side_effect = opened_meanwhile
        self.run_pass("--wake-idle")
        self.assertEqual(sup.starts, [], "already running: no start")
        install.refresh_from_db()
        self.assertEqual(install.manifest_image, "img-b")
        self.admitted.assert_called_once()
        self.assertFalse(AuditEntry.objects.filter(op="app.wake").exists(), "no hub wake to record")
        self.assertTrue(AuditEntry.objects.get(op="app.verify").allowed)

    def test_a_build_that_changes_during_the_check_is_not_verified(self):
        # Reviewer item 3b: the start succeeds, the image changes while the manifest is fetched.
        from broker.models import AuditEntry

        install = self.asleep()
        sup = SleepingSupervisor(self, announcements={
            "on_fetch": lambda a: a.update(image="img-c"),
            "manifest": manifest(id="announcements", name="Other build", permissions=["alerts", "speakers"])})
        before = self.snapshot(install)
        self.run_pass("--wake-idle")
        self.assertEqual(len(sup.starts), 1)
        self.assertEqual(self.snapshot(install), before)  # the old manifest and grants stand
        self.assertFalse(remote.dispatchable(install), "still held")
        self.assertEqual(guest_access.needs_verify(), ["announcements"])
        self.admitted.assert_not_called()
        self.assertEqual([(e.op, e.allowed) for e in AuditEntry.objects.order_by("id")],
                         [("app.wake", True), ("app.verify", False)])

    def failing_home_app_and_a_plain_one(self, failure):
        from broker.management.commands import guest_verify

        self.asleep("a_home")  # tiles, status and quick actions
        guest_app("b_plain", manifest_image="img-a", lifecycle="on_demand",
                  manifest=manifest(id="b_plain", tiles=[], hooks=["run_action"]))
        apps = {"a_home": {}, "b_plain": {}}
        if failure == "verify":
            apps["a_home"]["on_fetch"] = lambda a: a.update(image=a["image"] + "x")  # never the same build twice
        sup = SleepingSupervisor(self, **apps)
        if failure == "start":
            real = sup.start

            def broken(app_id, **kw):
                if app_id == "a_home":
                    sup.starts.append((app_id, kw.get("if_desired")))
                    return {"app_id": app_id, "running": False, "healthy": False}
                return real(app_id, **kw)

            supervisor.start.side_effect = broken
        for n in range(2):
            with mock.patch.object(guest_verify.time, "time", return_value=n * guest_verify.PASS_EVERY + 1):
                self.run_pass("--wake-idle")
        self.assertEqual([app_id for app_id, _ in sup.starts], ["a_home", "b_plain"])
        self.assertEqual(guest_access.needs_verify(), ["a_home"])

    def test_a_home_app_that_wont_start_doesnt_starve_the_rest(self):
        self.failing_home_app_and_a_plain_one("start")

    def test_a_home_app_that_fails_its_check_doesnt_starve_the_rest(self):
        self.failing_home_app_and_a_plain_one("verify")

    @override_settings(HUB_PLUGINS=())
    def test_the_quick_action_is_off_home_while_held_and_back_after_the_pass(self):
        # Reviewer item 3a, end to end through the transport: home_data before and after the command.
        import requests
        from django.core.cache import cache

        from broker.tests.test_remote import SHORTCUTS, FakeApp
        from hub import status
        from hub.modes import plugins

        cache.clear()
        self.addCleanup(cache.clear)
        install = self.asleep()
        sup = SleepingSupervisor(self, transport=False, announcements={})
        app = FakeApp(install, {"manifest": manifest(id="announcements"), "shortcuts": SHORTCUTS})

        def transport(*args, **kwargs):
            if not sup.apps["announcements"]["running"]:
                raise requests.ConnectionError("no answer")
            return app(*args, **kwargs)

        patcher = mock.patch("broker.remote.requests.request", side_effect=transport)
        patcher.start()
        self.addCleanup(patcher.stop)

        def quick_actions():
            return [(s["plugin"], s["id"]) for s in status.home_data(ADMIN)["shortcuts"]]

        with self.assertLogs("broker.remote", "INFO") as logs:
            self.assertEqual(quick_actions(), [])
            self.assertEqual(quick_actions(), [])
            plugins()
        held = [r for r in logs.output if "announcements: held until" in r]
        self.assertEqual(len(held), 1, "logged once per hold")
        self.run_pass("--wake-idle")
        self.assertEqual(quick_actions(), [("announcements", "lights")])
    def test_the_hub_runs_every_periodic_pass_with_wake_idle(self):
        from pathlib import Path

        script = (Path(__file__).resolve().parents[2] / "docker" / "entrypoint.sh").read_text()
        passes = [line for line in script.splitlines() if "manage.py guest_verify" in line]
        self.assertEqual(len(passes), 2, passes)
        for line in passes:
            self.assertIn("--wake-idle", line)

class Response:
    def __init__(self, body):
        self.status_code, self.body = 200, body

    def json(self):
        return self.body


class NoSupervisorTests(TestCase):
    """Round 3, reviewer 4: with the supervisor off or misconfigured nothing
    can say which image a catalog app runs, so guests get none (fail closed).
    The hub's own apps stay; admins keep every app."""

    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        guest_access.invalidate()
        self.addCleanup(guest_access.invalidate)
        guest_app(manifest_image=TEST_IMAGE)
        set_shared("cams")

    def test_r4_fail_closed_when_the_supervisor_is_off_or_misconfigured(self):
        cases = {
            "neither": {"BDH_SUPERVISOR_SOCKET": "", "BDH_SUPERVISOR_TOKEN": ""},
            "no socket": {"BDH_SUPERVISOR_SOCKET": "", "BDH_SUPERVISOR_TOKEN": "t" * 64},
            "no token": {"BDH_SUPERVISOR_SOCKET": "/run/test.sock", "BDH_SUPERVISOR_TOKEN": ""},
        }
        for name, conf in cases.items():
            with self.subTest(name), override_settings(**conf):
                guest_access.invalidate()
                self.assertEqual(guest_access.supervisor_views(), "off")
                self.assertFalse(guest_access.verified("cams"))
                self.assertFalse(guest_access.allowed("cams", False))
                self.assertEqual(guest_access.visible([mock.Mock(id="cams")], GUEST), [])
                self.assertTrue(guest_access.allowed("cams", True), "admins keep it")
                local = sorted(guest_access.local_ids())
                self.assertTrue(local and all(guest_access.allowed(a, False) for a in local))

    def test_r4_fail_closed_when_the_supervisor_socket_is_wrong(self):
        # Configured but unreachable (a wrong path): same as down.
        with override_settings(BDH_SUPERVISOR_SOCKET="/nonexistent/bdh.sock", BDH_SUPERVISOR_TOKEN="t" * 64):
            guest_access.invalidate()
            self.assertIsNone(guest_access.supervisor_views())
            self.assertFalse(guest_access.allowed("cams", False))

    def test_r4_the_same_app_is_allowed_once_the_supervisor_vouches(self):
        with override_settings(**SUPERVISOR), \
                mock.patch.object(supervisor, "list_apps", return_value=[view(image=TEST_IMAGE)]):
            guest_access.invalidate()
            self.assertTrue(guest_access.allowed("cams", False))


@override_settings(**SUPERVISOR)
class FetchManifestTests(GuestTestCase):
    """R4/R5 (T25, T26, T13): the manifest write is bound to the running image
    and the install attempt."""

    def setUp(self):
        super().setUp()
        self.install = guest_app(manifest_fetched_at=None, manifest=None, guest_opt_in=True)
        AppInstall.objects.filter(pk=self.install.pk).update(guest_opt_in_attempt=self.install.install_attempt)
        self.install.refresh_from_db()
        self.views = []
        self.served = manifest(id="cams")
        on = mock.patch.object(supervisor, "enabled", return_value=True)
        on.start()
        self.addCleanup(on.stop)
        get = mock.patch.object(supervisor, "get_app", side_effect=lambda app_id: self.views.pop(0))
        get.start()
        self.addCleanup(get.stop)
        req = mock.patch.object(remote, "signed_request", side_effect=self.answer)
        req.start()
        self.addCleanup(req.stop)
        set_shared()

    def answer(self, install, method, path, **kw):
        return Response(self.served)

    def fetch(self, *views, **kw):
        self.views = list(views)
        remote.fetch_manifest(self.install, **kw)
        self.install.refresh_from_db()
        guest_access.invalidate()
        return self.install

    def test_verified_fetch_stores_the_image_and_applies_the_opt_in(self):
        row = self.fetch(view(image="img-a"), view(image="img-a"))
        self.assertEqual((row.manifest_image, row.guest_opt_in), ("img-a", False))
        self.assertEqual(self.install.guest_result, "shared")
        self.assertEqual(guest_access.saved()[0], ["cams"])

    def unchanged(self):
        """The row's fields as the setUp left them: an unverified fetch writes none (R-5)."""
        return dict(AppInstall.objects.filter(pk=self.install.pk).values(
            "manifest", "manifest_fetched_at", "manifest_image", "requested_permissions", "network",
            "lifecycle", "memory_mb", "guest_opt_in", "guest_opt_in_attempt").get())

    def test_r5_unverified_fetch_writes_nothing(self):
        # T25 (old upstream) and T26 (image changed during the fetch), and the
        # supervisor not answering: no field changes, no opt-in applied.
        self.served = manifest(id="cams", permissions=["alerts"], network="lan", lifecycle="always",
                               memory_mb=200)
        before = self.unchanged()
        cases = {"upgrade stage": [view(upgrade_stage="pulled")], "other version": [view(version="1.1.0")],
                 "image changed": [view(image="img-a"), view(image="img-b")],
                 "supervisor down": [supervisor.SupervisorUnavailable("down")]}
        for name, views in cases.items():
            with self.subTest(name):
                def get_app(app_id, views=list(views)):
                    item = views.pop(0)
                    if isinstance(item, Exception):
                        raise item
                    return item

                with mock.patch.object(supervisor, "get_app", side_effect=get_app), \
                        self.assertRaises(remote.Unverified):
                    remote.fetch_manifest(self.install)
                self.assertEqual(self.unchanged(), before)
                self.assertEqual(guest_access.saved()[0], [])

    def test_t26_image_changing_during_the_fetch_keeps_it_hidden(self):
        with self.assertRaises(remote.Unverified):
            self.fetch(view(image="img-a"), view(image="img-b"))
        set_shared("cams")
        self.supervisor_views_now(view(image="img-b"))
        self.assertFalse(guest_access.allowed("cams", False))

    def supervisor_views_now(self, *views):
        with mock.patch.object(supervisor, "list_apps", return_value=list(views)):
            guest_access.invalidate()
            guest_access.supervisor_views()

    def test_an_unverified_fetch_doesnt_drop_a_shared_app(self):
        set_shared("cams")
        self.served = manifest(id="cams", tiles=ADMIN_ONLY_TILE, hooks=["status"])
        with self.assertRaises(remote.Unverified):
            self.fetch(view(image="img-a"), view(image="img-b"))
        self.assertEqual(guest_access.saved()[0], ["cams"])  # nothing applied from it
        self.fetch(view(image="img-a"), view(image="img-a"))
        self.assertEqual(guest_access.saved()[0], [], "a verified narrowing drops it")

    def test_opt_in_on_an_app_with_nothing_for_guests(self):
        self.served = manifest(id="cams", tiles=ADMIN_ONLY_TILE, hooks=["status"])
        row = self.fetch(view(image="img-a"), view(image="img-a"))
        self.assertEqual((self.install.guest_result, row.guest_opt_in), ("nothing", False))
        self.assertEqual(guest_access.saved()[0], [])

    def test_t28_a_fetch_for_an_older_attempt_writes_nothing(self):
        old = self.install.install_attempt
        AppInstall.objects.filter(pk=self.install.pk).update(install_attempt=uuid.uuid4())
        self.views = [view(), view()]
        with self.assertRaises(remote.Stale):
            remote.fetch_manifest(self.install, attempt=old)
        row = AppInstall.objects.get(pk=self.install.pk)
        self.assertEqual((row.manifest, row.manifest_image, row.guest_opt_in), (None, None, True))
        self.assertEqual(guest_access.saved()[0], [])

    def test_a_slow_fetch_never_replaces_a_later_one(self):
        later = timezone.now() + timedelta(seconds=5)
        AppInstall.objects.filter(pk=self.install.pk).update(manifest_fetched_at=later, manifest={"id": "cams"},
                                                             manifest_image="img-b")
        self.views = [view(), view()]
        with self.assertRaises(remote.Stale):
            remote.fetch_manifest(self.install)
        self.assertEqual(AppInstall.objects.get().manifest_image, "img-b")

    def test_an_update_landing_mid_fetch_writes_nothing(self):
        def bump(install, method, path, **kw):
            AppInstall.objects.filter(pk=install.pk).update(version="1.3.0")
            return Response(self.served)

        self.views = [view(), view()]
        with mock.patch.object(remote, "signed_request", side_effect=bump):
            with self.assertRaises(remote.Stale):
                remote.fetch_manifest(self.install)
        self.assertIsNone(AppInstall.objects.get().manifest)

    def test_r3d_missing_supervisor_config_fetch_writes_nothing_and_keeps_the_opt_in(self):
        """Round 3 delta, item 3: a catalog container is never treated as
        unmanaged because the supervisor is off or half-configured. The fetch
        is unverified: no stored field changes and the install opt-in is not
        used up. A genuinely external app is still unmanaged (control)."""
        self.served = manifest(id="cams", permissions=["alerts"], network="lan", lifecycle="always",
                               memory_mb=200)
        before = self.unchanged()
        self.assertTrue(before["guest_opt_in"])
        cases = {
            "neither": {"BDH_SUPERVISOR_SOCKET": "", "BDH_SUPERVISOR_TOKEN": ""},
            "socket only": {"BDH_SUPERVISOR_SOCKET": "/run/test.sock", "BDH_SUPERVISOR_TOKEN": ""},
            "token only": {"BDH_SUPERVISOR_SOCKET": "", "BDH_SUPERVISOR_TOKEN": "t" * 64},
        }
        for name, conf in cases.items():
            with self.subTest(name), override_settings(**conf), \
                    mock.patch.object(supervisor, "enabled", new=REAL_ENABLED), \
                    mock.patch.object(supervisor, "get_app") as get_app:
                self.assertFalse(supervisor.enabled())
                self.assertIsNone(remote.running_image(self.install))
                with self.assertRaises(remote.Unverified):
                    remote.fetch_manifest(self.install)
                get_app.assert_not_called()
                self.assertEqual(self.unchanged(), before)
                self.assertEqual(guest_access.saved()[0], [])
        # Control: an external app (not a supervisor container) is unmanaged.
        AppInstall.objects.filter(pk=self.install.pk).update(runtime=AppInstall.EXTERNAL)
        self.install.refresh_from_db()
        with override_settings(BDH_SUPERVISOR_SOCKET="", BDH_SUPERVISOR_TOKEN=""), \
                mock.patch.object(supervisor, "enabled", new=REAL_ENABLED):
            self.assertEqual(remote.running_image(self.install), "")
            remote.fetch_manifest(self.install)
        row = AppInstall.objects.get(pk=self.install.pk)
        self.assertIsNotNone(row.manifest)
        self.assertIsNone(row.manifest_image)


@override_settings(**SUPERVISOR)
class FinishTests(GuestTestCase):
    """R4/R5 T28: an async install's finish is bound to the attempt it started."""

    def setUp(self):
        super().setUp()
        self.install = guest_app(manifest=None, manifest_fetched_at=None)
        self.attempt = self.install.install_attempt
        wait = mock.patch.object(services, "wait_installed", side_effect=AssertionError("must not wait"))
        wait.start()
        self.addCleanup(wait.stop)

    def test_finish_after_a_reinstall_is_a_no_op(self):
        newer = uuid.uuid4()
        AppInstall.objects.filter(pk=self.install.pk).update(
            install_attempt=newer, guest_opt_in=True, guest_opt_in_attempt=self.attempt)
        services.finish("cams", self.attempt)
        row = AppInstall.objects.get()
        self.assertEqual((row.install_attempt, row.manifest, row.guest_opt_in), (newer, None, True))
        # ... and attempt A's opt-in is never applied to B's manifest.
        self.assertIsNone(guest_access.on_manifest(row, manifest(id="cams"), newer))
        self.assertEqual(guest_access.saved()[0], [])

    def test_s_nothing_note_names_the_app_by_its_title(self):
        """S-nothing: the install-complete line says "<App> has nothing for guests", by its tile title."""
        from broker import jobs
        jobs.clear()
        self.addCleanup(jobs.clear)
        with mock.patch.object(services, "_finish", return_value=(services.VERIFIED, "nothing")):
            AppInstall.objects.filter(pk=self.install.pk).update(
                manifest={"id": "cams", "tiles": [{"title": "Lodge cameras", "url": "/cams/", "section": "lodge"}]})
            jobs.inline = True
            self.addCleanup(setattr, jobs, "inline", False)
            jobs.start("cams", "Installing", services.finish, "cams", self.attempt)
        self.assertEqual(jobs.get("cams")["note"],
                         "Lodge cameras has nothing for guests, so it always needs sign-in.")
        self.assertEqual(jobs.get("cams")["info"]["result"], services.VERIFIED)
        # Shown once (UX 7): the Manage page takes it.
        self.assertEqual(jobs.take_note("cams"), "Lodge cameras has nothing for guests, so it always needs sign-in.")
        self.assertEqual(jobs.take_note("cams"), "")

    def run_job(self, attempt):
        from broker import jobs

        jobs.clear()
        self.addCleanup(jobs.clear)
        jobs.inline = True
        self.addCleanup(setattr, jobs, "inline", False)
        jobs.start("cams", "Installing", services.finish, "cams", attempt)
        return jobs.get("cams")

    def test_r5_finish_result_says_pending_until_verified(self):
        with mock.patch.object(services, "_finish", return_value=(services.PENDING, None)):
            job = self.run_job(self.attempt)
        self.assertEqual(job["info"]["result"], services.PENDING)
        self.assertFalse(job.get("note"))

    def test_r5_stale_completion(self):
        # Attempt A's finish arrives after attempt B started: it writes
        # nothing (view or manifest) and says it was superseded.
        newer = uuid.uuid4()
        AppInstall.objects.filter(pk=self.install.pk).update(install_attempt=newer, upstream="http://b")
        with mock.patch.object(services, "_load_manifest", side_effect=AssertionError("must not fetch")):
            job = self.run_job(self.attempt)
        self.assertEqual(job["info"]["result"], services.SUPERSEDED)
        row = AppInstall.objects.get()
        self.assertEqual((row.install_attempt, row.upstream, row.manifest), (newer, "http://b", None))
        # And when the attempt advances during the finish (after the wait):
        services.wait_installed.side_effect = None
        services.wait_installed.return_value = {"upstream": "http://a"}
        AppInstall.objects.filter(pk=self.install.pk).update(install_attempt=self.attempt)

        def advance(app_id, timeout):
            AppInstall.objects.filter(app_id=app_id).update(install_attempt=newer)
            return {"upstream": "http://a"}

        services.wait_installed.side_effect = advance
        job = self.run_job(self.attempt)
        self.assertEqual(job["info"]["result"], services.SUPERSEDED)
        self.assertEqual(AppInstall.objects.get().upstream, "http://b")

    def test_r5_late_opt_in_ignored(self):
        # The opt-in is written with its own attempt (services._put); one
        # recorded for an attempt the row has moved past is never applied.
        with mock.patch.object(supervisor, "put_app", return_value={}):
            services._put(self.install, opt_in=True)
        a = AppInstall.objects.get()
        self.assertEqual((a.guest_opt_in, a.guest_opt_in_attempt), (True, a.install_attempt))
        with mock.patch.object(supervisor, "put_app", return_value={}):
            services._put(self.install, opt_in=False)  # a reinstall without the opt-in
        b = AppInstall.objects.get()
        self.assertNotEqual(b.install_attempt, a.install_attempt)
        self.assertEqual((b.guest_opt_in, b.guest_opt_in_attempt), (False, None))
        # A late write of A's opt-in onto B's row is ignored by B's manifest.
        AppInstall.objects.filter(pk=b.pk).update(guest_opt_in=True, guest_opt_in_attempt=a.install_attempt)
        self.assertIsNone(guest_access.on_manifest(b, manifest(id="cams"), b.install_attempt))
        self.assertEqual(guest_access.saved()[0], [])

    def test_finish_after_an_uninstall_doesnt_recreate_the_row(self):
        AppInstall.objects.all().delete()
        self.assertIsNone(services.finish("cams", self.attempt))
        self.assertFalse(AppInstall.objects.exists())

    def test_apply_view_for_an_old_attempt_writes_nothing(self):
        AppInstall.objects.filter(pk=self.install.pk).update(install_attempt=uuid.uuid4(), upstream="http://new")
        self.assertFalse(services._apply_view(self.install, {"upstream": "http://old"}, self.attempt))
        self.assertEqual(AppInstall.objects.get().upstream, "http://new")

    def test_uninstall_takes_the_app_off_the_list(self):
        AppInstall.objects.filter(pk=self.install.pk).update(manifest=manifest(id="cams"),
                                                             manifest_fetched_at=timezone.now())
        set_shared("cams")
        with mock.patch.object(supervisor, "delete_app", return_value={"deleted": "cams"}), \
                mock.patch("appliances.remove.finish_pending"):
            services.uninstall("cams")
        self.assertEqual(guest_access.saved()[0], [])


class WriteTests(GuestTestCase):
    """T12: writes go through the locked row, with a revision for bulk saves."""

    def test_share_and_hide_are_audited_and_bump_the_revision(self):
        from broker.models import AuditEntry

        guest_app()
        _apps, rev, _row = guest_access.saved()
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(guest_access.share("cams", True, by="admin"))
        self.assertFalse(guest_access.share("cams", True, by="admin"))
        self.assertEqual(guest_access.saved()[:2], (["cams"], rev + 1))
        self.assertTrue(guest_access.allowed("cams", False))
        with self.captureOnCommitCallbacks(execute=True):
            guest_access.share("cams", False, by="admin")
        self.assertFalse(guest_access.allowed("cams", False))
        actions = list(AuditEntry.objects.filter(app_id="cams").values_list("op", flat=True))
        self.assertEqual(sorted(actions), ["guest.hide", "guest.share"])

    def test_ineligible_and_missing_apps_cant_be_shared(self):
        guest_app("admin_only", manifest=manifest(id="admin_only", tiles=ADMIN_ONLY_TILE, hooks=["status"]))
        make_install("external", manifest=manifest(id="external"))
        for app_id in ("admin_only", "external", "missing"):
            with self.assertRaises(guest_access.NotEligible):
                guest_access.share(app_id, True, by="admin")
        _apps, rev, _row = guest_access.saved()
        with self.assertRaises(guest_access.NotEligible):
            guest_access.save_all(["admin_only"], expected_revision=rev, by="admin")
        self.assertEqual(guest_access.saved()[0], [])

    def test_stale_bulk_save_is_a_conflict(self):
        guest_app("a")
        guest_app("b")
        _apps, rev, _row = guest_access.saved()
        guest_access.share("a", True, by="other tab")
        with self.assertRaises(guest_access.Conflict):
            guest_access.save_all(["b"], expected_revision=rev, by="admin")
        self.assertEqual(guest_access.saved()[0], ["a"])


class ConcurrentShareTests(TransactionTestCase):
    """T12: two admins sharing at once both land (the row is locked)."""

    def test_two_threads(self):
        reset_broker()
        for app_id in ("a", "b"):
            guest_app(app_id)
        GuestShares.objects.update_or_create(pk=1, defaults={"apps": [], "revision": 0})
        barrier = threading.Barrier(2)
        errors = []

        def go(app_id):
            try:
                barrier.wait(5)
                guest_access.share(app_id, True, by=app_id)
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=go, args=(a,)) for a in ("a", "b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(errors, [])
        row = GuestShares.objects.get(pk=1)
        self.assertEqual((row.apps, row.revision), (["a", "b"], 2))
