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
from broker.tests.base import make_install, manifest, reset_broker
from hub import guest_access
from hub.plugins import ADMIN, GUEST
from hub_settings.models import GuestShares

SUPERVISOR = {"BDH_SUPERVISOR_SOCKET": "/run/test.sock", "BDH_SUPERVISOR_TOKEN": "t" * 64}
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

    def test_t29_a_manifest_from_before_the_check_is_trusted_until_refetched(self):
        guest_app(manifest_image=None, manifest=manifest(id="cams", version=None))
        set_shared("cams")
        self.supervisor_says(view(image="img-a"))
        self.assertTrue(guest_access.allowed("cams", False))
        self.assertEqual(guest_access.needs_verify(), ["cams"])
        # The supervisor being down doesn't change a trusted baseline...
        self.supervisor_says(error=supervisor.SupervisorUnavailable("down"))
        self.assertTrue(guest_access.allowed("cams", False))

    def test_an_unverified_fetch_and_a_supervisor_error_hide(self):
        guest_app(manifest_image="")
        set_shared("cams")
        self.supervisor_says(view(image="img-a"))
        self.assertFalse(guest_access.allowed("cams", False))
        AppInstall.objects.update(manifest_image="img-a")
        self.supervisor_says(error=supervisor.SupervisorUnavailable("down"))
        self.assertFalse(guest_access.allowed("cams", False))

    def test_needs_verify_lists_shared_and_opted_in_apps_only(self):
        guest_app("shared", manifest_image=None)
        guest_app("ok", manifest_image="img-a")
        guest_app("opted", manifest_image="", guest_opt_in=True)
        guest_app("other", manifest_image="")
        set_shared("shared", "ok")
        self.supervisor_says(view("shared"), view("ok"), view("opted"), view("other"))
        self.assertEqual(guest_access.needs_verify(), ["opted", "shared"])


class Response:
    def __init__(self, body):
        self.status_code, self.body = 200, body

    def json(self):
        return self.body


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

    def test_t25_old_upstream_is_unverified(self):
        for name, v in {"upgrade stage": view(upgrade_stage="pulled"), "other version": view(version="1.1.0")}.items():
            with self.subTest(name):
                row = self.fetch(v)
                self.assertEqual(row.manifest_image, "")
                self.assertTrue(row.guest_opt_in, "opt-in applied from an unverified fetch")
                self.assertEqual(guest_access.saved()[0], [])
                AppInstall.objects.filter(pk=row.pk).update(manifest_fetched_at=None)

    def test_t26_image_changing_during_the_fetch_is_unverified(self):
        row = self.fetch(view(image="img-a"), view(image="img-b"))
        self.assertEqual(row.manifest_image, "")
        self.assertTrue(row.guest_opt_in)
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
        with mock.patch.object(services, "_finish", return_value="nothing"):
            AppInstall.objects.filter(pk=self.install.pk).update(
                manifest={"id": "cams", "tiles": [{"title": "Lodge cameras"}]})
            jobs.inline = True
            self.addCleanup(setattr, jobs, "inline", False)
            jobs.start("cams", "Installing", services.finish, "cams", self.attempt)
        self.assertEqual(jobs.get("cams")["note"],
                         "Lodge cameras has nothing for guests, so it always needs sign-in.")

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
                mock.patch("appliances.remove.remove_all"):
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
