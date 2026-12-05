"""``/apps/_share/<sha>``: share attachments follow the guest list (#470).

An image is served only through an authorising (provider, share name): the
provider owns the blob, still declares the name (not a contract share), the
**latest** revision attaches it, and the visitor may use the provider or a
consumer granted that name. The visitor comes from the hub session alone.
Test ids (T1, ...) are the plan's on issue #470. The real ``GuestShares`` row
decides who guests are; nothing here uses ``open_to_guests``.
"""
import hashlib
import io
import time
import types
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from PIL import Image

from broker import lifecycle, remote, shares, supervisor
from broker.models import AppInstall, ShareGrant, ShareRevision
from broker.tests.base import TEST_IMAGE, make_install, manifest, reset_broker, supervisor_runs_installs
from hub import guest_access
from hub_settings.models import GuestShares

ICS = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"
EVENTS = {"name": "events", "type": "text/calendar", "title": "Sun Peaks events"}
POSTERS = {"name": "posters", "type": "text/calendar", "title": "Posters"}
UPCOMING = {"name": "upcoming", "type": "application/json", "title": "Upcoming",
            "contract": "calendar.upcoming/1"}
REAL_SUPERVISOR_VIEWS = guest_access.supervisor_views
DENIED_HEADERS = {"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "private, no-store",
                  "Vary": "Cookie"}


def png(color=(255, 0, 0), size=(4, 4)):
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "PNG")
    return out.getvalue()


def set_shared(*ids):
    GuestShares.objects.update_or_create(pk=1, defaults={"apps": sorted(ids), "revision": 1})
    guest_access.invalidate()


def app(app_id, shares_=(), **kw):
    fields = {"runtime": AppInstall.CONTAINER, "version": "1.2.0", "manifest_fetched_at": timezone.now(),
              "manifest": manifest(id=app_id, shares=list(shares_))}
    fields.update(kw)
    return make_install(app_id, **fields)


def after_ttl():
    """guest_access's clock, moved past ``CACHE_TTL``: what any process sees
    at most 2 s after a change, without anyone calling ``invalidate``."""
    real = time.monotonic
    return mock.patch.object(guest_access, "time",
                             types.SimpleNamespace(monotonic=lambda: real() + guest_access.CACHE_TTL + 0.5))


class BlobTestCase(TestCase):
    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        guest_access.invalidate()
        self.addCleanup(guest_access.invalidate)
        supervisor_runs_installs(self)
        set_shared()
        self.provider = app("sunpeaks", [EVENTS, POSTERS])
        self.consumer = app("calendar")
        self.other = app("cams")
        self.data = png()
        self.sha = self.attach("sunpeaks", "events", self.data)

    # --- fixtures --------------------------------------------------------------

    def attach(self, provider, name, data, keep=()):
        """Publish a new revision of ``provider``'s share ``name`` attaching ``data``
        (plus the shas in ``keep``); returns the image's sha."""
        sha = shares.put_blob(provider, "image/png", data) if data is not None else None
        main = shares.put_blob(provider, "text/calendar", ICS)
        latest = shares.latest(provider, name)
        attachments = {f"k{i}.png": s for i, s in enumerate(keep)}
        if sha:
            attachments["p.png"] = sha
        ShareRevision.objects.create(provider=provider, name=name, revision=(latest.revision if latest else 0) + 1,
                                     main_sha_id=shares.ShareBlob.objects.get(owner=provider, sha256=main).pk,
                                     attachments=attachments)
        return sha

    def grant(self, consumer="calendar", provider="sunpeaks", name="events"):
        return ShareGrant.objects.create(consumer=consumer, provider=provider, name=name)

    def declare(self, app_id, shares_):
        AppInstall.objects.filter(app_id=app_id).update(manifest=manifest(id=app_id, shares=list(shares_)))

    def staff(self, name="stefan", **kw):
        user = User.objects.create_user(name, password="x", is_staff=True, **kw)
        self.client.force_login(user)
        return user

    # --- requests --------------------------------------------------------------

    def fetch(self, sha=None, **extra):
        return self.client.get(f"/apps/_share/{sha or self.sha}", **extra)

    def assertServed(self, resp, guest_capable=True, data=None):
        self.assertEqual(resp.status_code, 200, resp.content[:200])
        self.assertEqual(resp.content, data or self.data)
        self.assertEqual(resp["Content-Type"], "image/png")
        self.assertIn("Cookie", resp["Vary"])
        self.assertEqual(resp["X-Content-Type-Options"], "nosniff")
        self.assertEqual(resp["Content-Security-Policy"], "sandbox; default-src 'none'")
        self.assertEqual(resp["Cross-Origin-Resource-Policy"], "same-site")
        if guest_capable:
            self.assertEqual(resp["Cache-Control"], "private, no-cache")
            self.assertEqual(resp["ETag"], f'"{hashlib.sha256(resp.content).hexdigest()}"')
        else:
            self.assertEqual(resp["Cache-Control"], "private, no-store")
            self.assertFalse(resp.has_header("ETag"))
        self.assertNotIn("public", resp["Cache-Control"])
        self.assertNotIn("immutable", resp["Cache-Control"])

    def assertDenied(self, resp):
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.content, b"Not found")
        for name, value in DENIED_HEADERS.items():
            self.assertEqual(resp[name], value, name)
        self.assertFalse(resp.has_header("ETag"))


class T1HiddenProviderTests(BlobTestCase):
    def test_t1_hidden_provider_is_404_for_guests_and_200_no_store_for_staff(self):
        self.assertDenied(self.fetch())
        User.objects.create_user("guest", password="x")
        self.client.login(username="guest", password="x")
        self.assertDenied(self.fetch())                     # signed in, not staff: a guest
        self.client.logout()
        self.staff()
        self.assertServed(self.fetch(), guest_capable=False)

    def test_t1_staff_copy_of_admin_only_image_never_revalidates(self):
        self.staff()
        resp = self.fetch(HTTP_IF_NONE_MATCH=f'"{self.sha}"')
        self.assertServed(resp, guest_capable=False)        # no 304 for a copy that mustn't be stored


class T2SharedProviderTests(BlobTestCase):
    def test_t2_shared_provider_etag_304_and_unshare(self):
        set_shared("sunpeaks")
        resp = self.fetch()
        self.assertServed(resp)
        cond = self.fetch(HTTP_IF_NONE_MATCH=resp["ETag"])
        self.assertEqual(cond.status_code, 304)
        self.assertEqual(cond.content, b"")
        self.assertEqual(cond["Cache-Control"], "private, no-cache")
        self.assertEqual(cond["ETag"], resp["ETag"])
        self.assertIn("Cookie", cond["Vary"])
        self.assertEqual(self.fetch(HTTP_IF_NONE_MATCH=f'W/"{self.sha}"').status_code, 304)
        self.assertEqual(self.fetch(HTTP_IF_NONE_MATCH="*").status_code, 304)
        self.assertEqual(self.fetch(HTTP_IF_NONE_MATCH='"other"').status_code, 200)
        # Unshare without anyone invalidating: within CACHE_TTL every process sees it.
        GuestShares.objects.filter(pk=1).update(apps=[], revision=2)
        with after_ttl():
            self.assertDenied(self.fetch())
            self.assertDenied(self.fetch(HTTP_IF_NONE_MATCH=resp["ETag"]))   # the conditional request too

    def test_t2_unverified_or_disabled_provider_is_hidden(self):
        set_shared("sunpeaks")
        AppInstall.objects.filter(app_id="sunpeaks").update(manifest_image=None)   # never verified
        guest_access.invalidate()
        self.assertDenied(self.fetch())
        AppInstall.objects.filter(app_id="sunpeaks").update(manifest_image=TEST_IMAGE, enabled=False)
        guest_access.invalidate()
        self.assertDenied(self.fetch())

    def test_t2_head_has_gets_headers(self):
        set_shared("sunpeaks")
        get, head = self.fetch(), self.client.head(f"/apps/_share/{self.sha}")
        self.assertEqual(head.status_code, 200)
        for name in ("Content-Type", "Cache-Control", "ETag", "Vary", "Cross-Origin-Resource-Policy",
                     "X-Content-Type-Options", "Content-Security-Policy"):
            self.assertEqual(head[name], get[name], name)


class T3PublishExceptionTests(BlobTestCase):
    """The admin granted the share to an app guests can use: the attachment
    travels with the data (#469's publish exception, kept by the lead)."""

    def test_t3_shared_consumer_with_grant(self):
        set_shared("calendar")
        self.assertDenied(self.fetch())                     # shared consumer, not granted
        grant = self.grant()
        self.assertServed(self.fetch())                     # grants are read live
        grant.delete()
        self.assertDenied(self.fetch())

    def test_t3_granted_consumer_must_be_usable_by_guests(self):
        self.grant()
        set_shared("calendar")
        self.assertServed(self.fetch())
        AppInstall.objects.filter(app_id="calendar").update(enabled=False)
        with after_ttl():
            self.assertDenied(self.fetch())                 # disabled
        AppInstall.objects.filter(app_id="calendar").update(enabled=True, manifest_image=None)
        guest_access.invalidate()
        self.assertDenied(self.fetch())                     # never verified
        AppInstall.objects.filter(app_id="calendar").update(manifest_image=TEST_IMAGE)
        guest_access.invalidate()
        self.assertServed(self.fetch())

    def test_t3_grant_for_an_uninstalled_consumer_or_a_local_app_id_never_counts(self):
        local = sorted(guest_access.local_ids())[0]         # guests can always use these
        set_shared(local)
        self.grant(consumer=local)                          # an in-process app id, not an install
        self.grant(consumer="gone")
        self.assertDenied(self.fetch())

    def collide(self, shares_=()):
        """A real catalog install whose id is an in-process app's: possible
        for any plugin id the hub doesn't reserve, e.g. an install made
        before the hub shipped a plugin of the same name."""
        from broker.models import is_reserved

        free = sorted(i for i in guest_access.local_ids() if not is_reserved(i))
        self.assertTrue(free, "every in-process id is reserved: no collision to test")
        local = free[0]
        self.assertTrue(guest_access.guest_can_use(local))  # the in-process app is open to guests
        app(local, shares_)
        guest_access.invalidate()
        return local

    def test_t3_colliding_install_as_grantee_gets_no_guest_access(self):
        local = self.collide()
        self.grant(consumer=local)
        self.assertDenied(self.fetch())                     # in-process access isn't inherited
        set_shared(local)                                   # listed, enabled, verified: still never
        self.assertTrue(guest_access.guest_can_use(local))
        self.assertDenied(self.fetch())
        with after_ttl():
            self.assertDenied(self.fetch(HTTP_IF_NONE_MATCH=f'"{self.sha}"'))
        set_shared(local, "calendar")
        self.grant()                                        # control: a real guest app's grant does count
        self.assertServed(self.fetch())
        ShareGrant.objects.filter(consumer="calendar").delete()
        self.staff()
        self.assertServed(self.fetch(), guest_capable=False)    # admins: no-store, no ETag

    def test_t3_colliding_install_as_provider_gets_no_guest_access(self):
        local = self.collide([EVENTS])
        data = png((3, 4, 5))
        sha = self.attach(local, "events", data)
        self.assertDenied(self.fetch(sha))                  # in-process access isn't inherited
        set_shared(local)                                   # listed, enabled, verified: still never
        self.assertTrue(guest_access.guest_can_use(local))
        self.assertDenied(self.fetch(sha))
        self.assertDenied(self.fetch(sha, HTTP_IF_NONE_MATCH=f'"{sha}"'))
        self.staff()
        self.assertServed(self.fetch(sha), guest_capable=False, data=data)


class T4DedupeTests(BlobTestCase):
    """The same bytes under two providers are two candidates; one hidden
    provider's copy never makes the other's visible, or the reverse."""

    def setUp(self):
        super().setUp()
        self.b = app("lodge", [EVENTS])
        self.assertEqual(self.attach("lodge", "events", self.data), self.sha)

    def test_t4_served_through_the_visible_provider(self):
        set_shared("lodge")
        self.assertServed(self.fetch())
        blob, guest_capable = shares.blob_for(self.sha, guest_access.ANONYMOUS)
        self.assertEqual((blob.owner, guest_capable), ("lodge", True))
        set_shared("sunpeaks")
        blob, guest_capable = shares.blob_for(self.sha, guest_access.ANONYMOUS)
        self.assertEqual((blob.owner, guest_capable), ("sunpeaks", True))

    def test_t4_hiding_b_denies(self):
        set_shared("lodge")
        self.assertServed(self.fetch())
        set_shared()
        self.assertDenied(self.fetch())

    def test_t4_removing_bs_declaration_denies(self):
        set_shared("lodge")
        self.declare("lodge", [])
        self.assertDenied(self.fetch())

    def test_t4_republishing_b_without_the_image_denies(self):
        set_shared("lodge")
        self.attach("lodge", "events", png((0, 0, 255)))
        self.assertDenied(self.fetch())

    def test_t4_admin_sees_it_while_either_provider_qualifies(self):
        self.staff()
        self.assertServed(self.fetch(), guest_capable=False)
        self.attach("lodge", "events", png((0, 0, 255)))
        self.assertServed(self.fetch(), guest_capable=False)     # still in sunpeaks' latest
        self.attach("sunpeaks", "events", png((0, 255, 255)))
        self.assertDenied(self.fetch())                          # in neither latest revision


class T5CurrentRevisionTests(BlobTestCase):
    def test_t5_only_the_latest_revision_counts(self):
        set_shared("sunpeaks")
        self.assertServed(self.fetch())
        newer = self.attach("sunpeaks", "events", png((0, 255, 0)))
        self.assertEqual(ShareRevision.objects.filter(provider="sunpeaks", name="events").count(), 2)
        self.assertDenied(self.fetch())                     # before gc removes anything
        self.assertServed(self.fetch(newer), data=png((0, 255, 0)))
        self.staff()
        self.assertDenied(self.fetch())                     # admins too

    def test_t5_kept_in_a_later_revision_stays(self):
        set_shared("sunpeaks")
        self.attach("sunpeaks", "events", png((0, 255, 0)), keep=[self.sha])
        self.assertServed(self.fetch())


class T6ContractTests(BlobTestCase):
    def test_t6_contract_share_never_authorises(self):
        app("feeds", [UPCOMING])
        sha = self.attach("feeds", "upcoming", png((9, 9, 9)))
        self.grant(provider="feeds", name="upcoming")
        set_shared("feeds", "calendar")
        self.assertDenied(self.fetch(sha))
        self.staff()
        self.assertDenied(self.fetch(sha))


class T7WrongNameTests(BlobTestCase):
    def test_t7_grant_on_another_name_doesnt_count(self):
        set_shared("calendar")
        grant = self.grant(name="posters")
        self.assertDenied(self.fetch())
        grant.name = "events"
        grant.save()
        self.assertServed(self.fetch())                     # read live: well within 2 s

    def test_t7_attachment_under_an_undeclared_name(self):
        set_shared("sunpeaks")
        sha = self.attach("sunpeaks", "old-name", png((1, 2, 3)))
        self.assertDenied(self.fetch(sha))


class T8DeclarationTests(BlobTestCase):
    def test_t8_removed_declaration_denies_until_restored(self):
        set_shared("calendar")
        self.grant()
        self.assertServed(self.fetch())
        self.declare("sunpeaks", [POSTERS])                 # the rows stay, the declaration is gone
        self.assertDenied(self.fetch())
        self.declare("sunpeaks", [EVENTS, POSTERS])
        self.assertServed(self.fetch())

    def test_t8_declaration_turned_into_a_contract(self):
        set_shared("sunpeaks")
        self.declare("sunpeaks", [dict(UPCOMING, name="events")])
        self.assertDenied(self.fetch())


class T9ClaimedIdentityTests(BlobTestCase):
    """Nothing but the hub session says who is asking."""

    def test_t9_claims_are_ignored(self):
        self.staff()
        self.assertServed(self.fetch(), guest_capable=False)
        real = self.client.cookies["sessionid"].value
        self.client.logout()
        from bdh_sdk.identity import signed_headers

        signed = signed_headers("x" * 32, "GET", f"/apps/_share/{self.sha}",
                                identity={"user": "stefan", "is_staff": True, "mode": "admin"})
        claims = [
            {"HTTP_COOKIE": "cams_session=admin; bdh_admin=1"},
            {"HTTP_COOKIE": "sessionid=" + "f" * 32},
            {"HTTP_COOKIE": "sessionid=" + real},           # signed out: the session is gone
            {"HTTP_X_BDH_IDENTITY": '{"user": "stefan", "is_staff": true, "mode": "admin"}',
             "HTTP_X_BDH_SIGNATURE": "deadbeef"},
            {f"HTTP_{k.upper().replace('-', '_')}": v for k, v in signed.items()},
            {"HTTP_REFERER": "http://hub.local:8000/settings/"},
            {"HTTP_X_FORWARDED_USER": "stefan"},
        ]
        for extra in claims:
            with self.subTest(sorted(extra)):
                self.client.cookies.clear()
                self.assertDenied(self.fetch(**extra))
        self.assertDenied(self.client.get(f"/apps/_share/{self.sha}?as=admin&mode=admin"))


@override_settings(HUB_ADMIN_STAY_USER="household")
class T10AdminStayTests(BlobTestCase):
    """An admin stay signs anonymous LAN requests in as ``household``; even a
    staff stay user doesn't make a blob request an admin."""

    def setUp(self):
        super().setUp()
        from hub.tests import test_hub

        User.objects.create_user("household", is_staff=True)
        self.addCleanup(test_hub.HOOK_STATE.clear)
        test_hub.HOOK_STATE["stay"] = test_hub.Stay("Household", checkout=timezone.now() + timedelta(days=2),
                                                    admin=True)
        cache.clear()
        self.addCleanup(cache.clear)

    def test_t10_anonymous_during_a_staff_admin_stay_is_a_guest(self):
        from broker import views
        from hub.tests.test_hub import STAY_PLUGINS

        with self.settings(HUB_PLUGINS=STAY_PLUGINS):
            home = self.client.get("/")
            self.assertEqual(home.context["user"].username, "household")    # the stay is active
            resp = self.fetch()
            self.assertDenied(resp)
            request = resp.wsgi_request
            self.assertTrue(request.user.is_staff)                          # what _who would trust
            self.assertTrue(views._who(request).admin)
            self.assertFalse(views._session_principal(request).admin)


class T11SessionTests(BlobTestCase):
    def test_t11_inactive_staff_is_a_guest(self):
        user = self.staff()
        self.assertServed(self.fetch(), guest_capable=False)
        User.objects.filter(pk=user.pk).update(is_active=False)
        self.assertDenied(self.fetch())

    def test_t11_stale_auth_hash_is_a_guest(self):
        user = self.staff()
        self.assertServed(self.fetch(), guest_capable=False)
        user.set_password("changed")
        user.save()
        self.assertDenied(self.fetch())

    def test_t11_staff_flag_removed(self):
        user = self.staff()
        User.objects.filter(pk=user.pk).update(is_staff=False)
        self.assertDenied(self.fetch())


class T12UniformAndNoWakeTests(BlobTestCase):
    WAKERS = [(lifecycle, "ensure_running"), (lifecycle, "touch"), (lifecycle, "_start"), (lifecycle, "_probe"),
              (remote, "_wake"), (remote, "_ready"), (remote, "signed_request"), (remote, "call_hook"),
              (remote, "fetch_manifest"), (remote, "verify_later"),
              (supervisor, "start"), (supervisor, "astart"), (supervisor, "restart"), (supervisor, "activity"),
              (supervisor, "aactivity"), (supervisor, "hold"), (supervisor, "wake_at"), (supervisor, "put_app"),
              (supervisor, "get_app"), (supervisor, "health")]

    def no_wake(self):
        mocks = []
        for owner, name in self.WAKERS:
            patcher = mock.patch.object(owner, name, side_effect=AssertionError(f"{name} called"))
            mocks.append((name, patcher.start()))
            self.addCleanup(patcher.stop)
        return mocks

    def assertNoWake(self, mocks):
        for name, m in mocks:
            self.assertFalse(m.called, name)

    def denial_causes(self):
        """Each request is denied for a different reason (plan §1)."""
        app("feeds", [UPCOMING])
        contract_sha = self.attach("feeds", "upcoming", png((9, 9, 9)))
        old = self.sha
        self.attach("sunpeaks", "events", png((0, 255, 0)), keep=[])
        main = shares.put_blob("sunpeaks", "text/calendar", b"BEGIN:VCALENDAR\r\nX:1\r\nEND:VCALENDAR\r\n")
        unused = shares.put_blob("sunpeaks", "image/png", png((7, 7, 7)))
        undeclared = self.attach("sunpeaks", "nope", png((5, 5, 5)))
        hidden = shares.latest("sunpeaks", "events").attachments["p.png"]
        return {"bad sha": "nothex", "short": "a" * 63, "upper": self.sha.upper(), "no row": "0" * 64,
                "main file": main, "unattached": unused, "contract": contract_sha, "undeclared name": undeclared,
                "older revision": old, "hidden audience": hidden}

    def test_t12_every_denial_is_byte_identical_and_wakes_nothing(self):
        mocks = self.no_wake()
        causes = self.denial_causes()
        hidden = causes.pop("hidden audience")
        seen = set()

        def check(cause, sha):
            with self.subTest(cause):
                resp = self.fetch(sha)
                self.assertDenied(resp)
                seen.add((resp.status_code, resp.content, tuple(sorted(resp.items()))))

        check("hidden audience", hidden)                    # a guest: the app is hidden
        self.staff()                                        # the rest fail even for an admin
        self.assertServed(self.fetch(hidden), guest_capable=False, data=png((0, 255, 0)))
        for cause, sha in causes.items():
            check(cause, sha)
        self.assertEqual(len(seen), 1, seen)
        self.assertNoWake(mocks)

    def test_t12_success_and_304_wake_nothing(self):
        mocks = self.no_wake()
        set_shared("sunpeaks")
        resp = self.fetch()
        self.assertServed(resp)
        self.assertEqual(self.fetch(HTTP_IF_NONE_MATCH=resp["ETag"]).status_code, 304)
        self.staff()
        self.assertServed(self.fetch(), guest_capable=True)
        self.assertNoWake(mocks)

    def test_t12_cold_cache_reads_the_app_list_once_and_wakes_nothing(self):
        # The real supervisor_views, not the suite's stand-in: a cold cache may
        # ask the supervisor for its app list (read-only), nothing more. The
        # last case is a denial decided by that list (another image runs).
        def views(other_image=False):
            return [{"app_id": row.app_id, "status": "installed", "installed_version": row.version,
                     "image": "img-other" if other_image else (row.manifest_image or ""), "upgrade_stage": None}
                    for row in AppInstall.objects.all()]

        mocks = self.no_wake()
        for shared, other_image, expect in ((["sunpeaks"], False, 200), ([], False, 404),
                                            (["calendar"], False, 404), (["sunpeaks"], True, 404)):
            with self.subTest(shared=shared, other_image=other_image), \
                    mock.patch.object(guest_access, "supervisor_views", REAL_SUPERVISOR_VIEWS), \
                    mock.patch.object(supervisor, "enabled", return_value=True), \
                    mock.patch.object(supervisor, "list_apps", return_value=views(other_image)) as listed:
                set_shared(*shared)                          # invalidate(): every cache is cold
                resp = self.fetch()
                self.assertEqual(resp.status_code, expect)
                if expect == 404:
                    self.assertDenied(resp)
                self.assertLessEqual(listed.call_count, 1)
                if other_image:
                    self.assertEqual(listed.call_count, 1)   # the denial came from the cold lookup
        self.assertNoWake(mocks)
    def test_t12_only_get_and_head(self):
        set_shared("sunpeaks")
        for method in ("post", "put", "delete", "patch"):
            with self.subTest(method):
                resp = getattr(self.client, method)(f"/apps/_share/{self.sha}")
                self.assertEqual(resp.status_code, 405)
                self.assertEqual(resp["Allow"], "GET, HEAD")
                self.assertEqual(resp["Cache-Control"], "private, no-store")

class T17CollectedAfterCheckTests(BlobTestCase):
    """Cleanup may delete the row between the access check and the deferred
    read of ``data``: that is the uniform 404, never a 500 (#486 review)."""

    def collect_after_check(self):
        real = shares.blob_for

        def then_collect(sha, who):
            found = real(sha, who)
            if found:
                shares.ShareBlob.objects.filter(pk=found[0].pk).delete()
            return found
        return mock.patch.object(shares, "blob_for", then_collect)

    def test_t17_row_deleted_before_the_read_is_the_uniform_404(self):
        set_shared("sunpeaks")
        with self.collect_after_check():
            self.assertDenied(self.fetch())
        self.assertDenied(self.fetch())                     # and gone for good

    def test_t17_admin_only_copy_deleted_before_the_read_is_the_uniform_404(self):
        self.staff()
        with self.collect_after_check():
            self.assertDenied(self.fetch())

    def test_t17_a_304_never_reads_the_deferred_data(self):
        set_shared("sunpeaks")
        with self.collect_after_check():
            resp = self.fetch(HTTP_IF_NONE_MATCH=f'"{self.sha}"')
        self.assertEqual(resp.status_code, 304)
        self.assertEqual(resp["ETag"], f'"{self.sha}"')