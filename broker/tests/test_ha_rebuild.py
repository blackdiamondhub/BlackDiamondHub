"""#584: every app's Home Assistant write grants were dropped when the hub
first judged the build an app runs against a catalog that had already moved
on to a newer same-version rebuild (the supervisor applies those only in its
nightly window). The running build was the hub's own admitted build; the
hub treated it as a foreign one (reconcile_running), and the admin had no
way to turn unlimited access back on (apply_access never re-grants it).

Class tests: no rebuild, admission or reconcile path changes an app's grants
while it runs a build the hub admitted for its version after the bound one;
a real unexpected build still loses its writes, and says so on Manage; the
admin can turn the access back on."""
import hashlib
from unittest import mock

import httpx
from django.contrib.auth import get_user_model
from django.urls import reverse

from broker import catalog, ha_policy, services, supervisor
from broker.models import AdmittedBuild, AppInstall, AuditEntry
from broker.tokens import token_for
from hub_settings import ha_access

from .test_ha_access import KITCHEN, LEGACY, v, version
from .test_ha_bound import BoundBase
from .test_supervisor import catalog_data

MINE = "blackdiamondhub"


def build(tag):
    """A distinct same-version build of hello (a rebuild on a new base)."""
    return "ghcr.io/blackdiamondhub/bdh-app-hello@sha256:" + hashlib.sha256(tag.encode()).hexdigest()


class RebuildBase(BoundBase):
    def setUp(self):
        super().setUp()
        self.running = version("1.0.0")["image"]
        self.catalog = self.running
        self.sup.image_for = lambda app_id, ver: self.running
        self.sup.catalog_image_for = lambda app_id, ver: self.catalog

    def installed(self, perm):
        """1.0.0 installed with ``perm`` granted, the access bound to its build,
        which the hub admitted from its own publisher."""
        self.publish(v("1.0.0", perm))
        services.install("hello")
        token = token_for(self.record())
        self.assertEqual(self.light(token).status_code, 200)
        self.assertEqual(self.record().ha_image, self.running)
        self.admit(self.running)
        return token

    def admit(self, image, publisher=MINE):
        """What appliances.bindings.admit_running records for the build that runs."""
        rec = self.record()
        AppInstall.objects.filter(pk=rec.pk).update(publisher=publisher, admitted_image=image)
        AdmittedBuild.objects.create(install_id=rec.pk, app_id="hello", image=image, publisher=publisher)

    def rebuilt(self, image, *, catalog, publisher=MINE):
        """The supervisor's own same-version rebuild to ``image``, admitted by
        the hub; the catalog then names ``catalog`` (None: no build known)."""
        self.running = image
        self.catalog = catalog
        supervisor.forget_views()
        self.admit(image, publisher)

    def seen(self, how, token):
        if how == "call":
            return self.light(token)
        services.reconcile_all()
        return None

    def assert_kept(self, grants, image):
        record = self.record()
        self.assertEqual(ha_policy.current_grants(record), grants)
        self.assertEqual(record.ha_image, image)
        self.assertIsNone(record.ha_dropped)
        self.assertFalse(AuditEntry.objects.filter(app_id="hello", op="ha.reconciled").exists())

    def assert_dropped(self, token, build_change=True):
        self.assertNotEqual(self.light(token).status_code, 200)
        record = self.record()
        self.assertEqual(ha_policy.current_grants(record), [])
        self.assertTrue(record.ha_dropped)
        self.assertEqual(record.ha_dropped["build"], build_change)
        self.assertTrue(AuditEntry.objects.filter(app_id="hello", op="ha.reconciled").exists())
        return record


class AdmittedRebuildKeepsGrantsTests(RebuildBase):
    """The class: whichever way the hub sees the rebuild, and wherever the
    catalog is by then, an admitted newer build of the version keeps the grants."""

    def check_class(self, perm):
        token = self.installed(perm)
        n = 0
        for catalog in ("same", "ahead", "unknown"):
            for how in ("call", "reconcile_all"):
                n += 1
                with self.subTest(catalog=catalog, how=how):
                    image = build(f"{perm}-{n}")
                    self.rebuilt(image, catalog={"same": image, "ahead": build(f"next-{n}"),
                                                 "unknown": ""}[catalog])
                    resp = self.seen(how, token)
                    if resp is not None:
                        self.assertEqual(resp.status_code, 200, resp.content)
                    self.assert_kept([perm], image)
                    self.assertEqual(self.light(token).status_code, 200)
        self.assertTrue(AuditEntry.objects.filter(app_id="hello", op="ha.build_adopted").exists())

    def test_limited_access_survives_every_admitted_rebuild(self):
        self.check_class(KITCHEN)

    def test_unlimited_access_survives_every_admitted_rebuild(self):
        self.check_class(LEGACY)

    def first_sight(self, perm):
        # The Dec 7 sweep: broker 0017 left ha_image empty, the catalog had a
        # newer rebuild of the same version, the container still ran the
        # admitted one.
        self.installed(perm)
        AppInstall.objects.filter(app_id="hello").update(ha_image=None)
        self.catalog = build("catalog-head")
        supervisor.forget_views()
        services.reconcile_all()
        self.assert_kept([perm], self.running)

    def test_the_first_sight_of_an_unbound_row_while_the_catalog_moved_on(self):
        self.first_sight(KITCHEN)

    def test_the_first_sight_of_an_unbound_unlimited_row_while_the_catalog_moved_on(self):
        self.first_sight(LEGACY)

    def test_the_old_supervisor_never_drops_an_admitted_rebuild(self):
        token = self.installed(KITCHEN)
        self.sup.evidence = False  # no container evidence: never adopted, never dropped
        self.rebuilt(build("old-sup"), catalog=build("old-sup-next"))
        services.reconcile_all()
        self.assertEqual(ha_policy.current_grants(self.record()), [KITCHEN])
        self.assertIsNone(self.record().ha_dropped)
        self.assertEqual(self.reason(self.light(token)), "not_ready")


class UnexpectedBuildStillDropsTests(RebuildBase):
    def test_an_older_build_coming_back_drops_and_says_so_on_manage(self):
        token = self.installed(KITCHEN)
        first = self.running
        self.rebuilt(build("newer"), catalog=build("newer"))
        self.assertEqual(self.light(token).status_code, 200)
        # The older build runs again; even admitted again, it was admitted first.
        self.rebuilt(first, catalog=build("newer"))
        record = self.assert_dropped(token)
        self.assertEqual(record.ha_image, first)
        note = ha_access.dropped_note(record)
        self.assertEqual(note["text"], "The hub turned off Home Assistant control for "
                         f"{ha_access.card(record)['name']} after the app changed.")
        self.assertIn("a build of v1.0.0 you hadn't approved", note["detail"])
        self.assertTrue(note["detail"].startswith("Turned off ("), note["detail"])
        self.assertNotIn("sha256", note["text"] + note["detail"])
        self.assertEqual(ha_access.list_flag(record), ("Home Assistant control turned off", True))
        self.assertEqual(ha_access.card(record)["dropped"], dict(note, restore=False))
        # When and which version: under Details for support, not in the headline (UX).
        self.assertEqual(ha_access.card(record)["support"][0], note["detail"])

    def test_a_build_from_another_publisher_is_not_adopted(self):
        token = self.installed(KITCHEN)
        self.rebuilt(build("theirs"), catalog=build("theirs-next"), publisher="someone-else")
        self.assert_dropped(token)

    def test_a_build_the_hub_never_admitted_is_not_adopted(self):
        token = self.installed(KITCHEN)
        self.running, self.catalog = build("unadmitted"), build("unadmitted-next")
        supervisor.forget_views()
        self.assert_dropped(token)

    def test_a_pinned_rollback_is_not_adopted_even_when_admitted(self):
        token = self.installed(KITCHEN)
        self.sup.pinned = True
        self.rebuilt(build("pinned"), catalog=build("pinned"))
        self.assert_dropped(token)


class PublisherChangeTests(RebuildBase):
    """Review 1: a build admitted since a publisher change never keeps the
    grants, even when it is the supervisor's catalog head."""

    def check(self, how):
        token = self.installed(KITCHEN)
        theirs = build(f"theirs-{how}")
        self.rebuilt(theirs, catalog=theirs, publisher="someone-else")  # the head, admitted from them
        resp = self.seen(how, token)
        if resp is not None:
            self.assertNotEqual(resp.status_code, 200)
        record = self.record()
        self.assertEqual(ha_policy.current_grants(record), [])
        self.assertTrue(record.ha_dropped)
        self.assertEqual(record.ha_image, theirs)

    def test_on_an_apps_own_call(self):
        self.check("call")

    def test_on_the_sweep(self):
        self.check("reconcile_all")


class BackfilledAdmissionTests(RebuildBase):
    """Mercer Island's flights (#584, after the fix shipped): the access was
    bound to a build whose only admission record was backfilled by migration
    0011, before the hub recorded publishers. A blank publisher there is
    unknown, never another publisher. Only evidence from no later than the
    bound build's admission ties a later build to it; without that the build
    waits (grants kept, writes refused), never dropped (#586 review)."""

    def backfilled(self, image, *, recorded_before=""):
        """``image``'s admission record as migration 0011 left it: no publisher;
        ``recorded_before``: a publisher the hub recorded for the install
        before it."""
        rec = self.record()
        rows = [r for r in AdmittedBuild.objects.filter(install_id=rec.pk)
                if r.image.rsplit("@", 1)[-1] == image.rsplit("@", 1)[-1]]
        self.assertTrue(rows)
        gen = rows[0].generation
        AdmittedBuild.objects.filter(pk__in=[r.pk for r in rows]).delete()
        if recorded_before:
            AdmittedBuild.objects.create(install_id=rec.pk, app_id="hello", image=build("earlier"),
                                         publisher=recorded_before)
        AdmittedBuild.objects.create(install_id=rec.pk, app_id="hello", image=image, publisher="",
                                     generation=gen)

    def bound_to_backfilled(self, *, recorded_before="", since=MINE):
        """Installed and bound to a backfilled build; then (``since``) another
        build admitted from that publisher, as every hub re-admitted its apps
        once it recorded publishers."""
        token = self.installed(LEGACY)
        bound = self.running
        self.backfilled(bound, recorded_before=recorded_before)
        if since:
            self.admit(build("admitted-since"), since)
        return token, bound

    def waiting(self, bound, token):
        UnverifiedBuildTests.assert_waiting(self, LEGACY, bound, token)
        self.assertTrue(self.record().ha_paused)

    # -- evidence from no later than the bound build's admission ties it --------------------

    def check_kept(self, how):
        token, _ = self.bound_to_backfilled(recorded_before=MINE)
        rebuilt = build(f"rebuilt-{how}")
        self.rebuilt(rebuilt, catalog=rebuilt)  # admitted from the install's publisher
        resp = self.seen(how, token)
        if resp is not None:
            self.assertEqual(resp.status_code, 200, resp.content)
        self.assert_kept([LEGACY], rebuilt)
        self.assertEqual(self.light(token).status_code, 200)

    def test_recorded_before_it_a_rebuild_keeps_the_grants_on_an_apps_own_call(self):
        self.check_kept("call")

    def test_recorded_before_it_a_rebuild_keeps_the_grants_on_the_sweep(self):
        self.check_kept("reconcile_all")

    def test_recorded_before_it_from_another_publisher_drops(self):
        token, _ = self.bound_to_backfilled(recorded_before="someone-else")
        self.rebuilt(build("mine"), catalog=build("mine"))
        self.assert_dropped(token)

    # -- without it, the build waits ---------------------------------------------------------

    def test_the_publishers_later_admissions_never_vouch_for_it(self):
        # Mercer Island's flights: three admissions from its publisher since, none before.
        token, bound = self.bound_to_backfilled()
        self.admit(build("admitted-since-2"))
        self.rebuilt(build("rebuilt"), catalog=build("rebuilt"))
        services.reconcile_all()
        self.waiting(bound, token)

    def test_a_new_publishers_second_build_never_inherits_the_grants(self):
        # Review 1: the replacement's first build waits; its next one, with the first now
        # in between, must wait too.
        token, bound = self.bound_to_backfilled(since="")
        for tag in ("theirs-1", "theirs-2", "theirs-3"):
            with self.subTest(tag):
                self.rebuilt(build(tag), catalog=build(tag), publisher="someone-else")
                services.reconcile_all()
                self.waiting(bound, token)

    def test_it_waits_even_when_both_catalogs_have_moved_ahead(self):
        # Review 2: neither the supervisor's head nor the hub's current copy lists the
        # build that runs; it is still the hub's own admission, so it waits, never drops.
        token, bound = self.bound_to_backfilled()
        self.rebuilt(build("running"), catalog=build("supervisor-ahead"))
        self.served = UnverifiedBuildTests.listed(self, image=build("hub-ahead"), perm=LEGACY)
        services.reconcile_all()
        self.assertLess(catalog.confirmed_age(), services.CATALOG_CURRENT_FOR)
        self.waiting(bound, token)

    # -- positive evidence still drops ---------------------------------------------------------

    def test_another_publisher_admitted_since_drops(self):
        token, _ = self.bound_to_backfilled()
        self.rebuilt(build("theirs"), catalog=build("theirs"), publisher="someone-else")
        self.assert_dropped(token)

    def test_the_backfilled_build_coming_back_drops(self):
        token, first = self.bound_to_backfilled(recorded_before=MINE)
        self.rebuilt(build("newer"), catalog=build("newer"))
        self.assertEqual(self.light(token).status_code, 200)
        self.rebuilt(first, catalog=build("newer"))  # older, and admitted first
        self.assert_dropped(token)

class UnverifiedBuildTests(RebuildBase):
    """A build of the approved version the hub can neither tie (its own
    admission) nor rule out (positive evidence): the grants and the binding
    stay, every Home Assistant write from it is refused (legacy ones too),
    and once the hub can tell it works again with no admin action. Drops
    only on positive evidence from a catalog confirmed now (#584 review)."""

    def unknown_build_runs(self, perm, *, head=None):
        """``head``: the supervisor's catalog head (default: another build)."""
        token = self.installed(perm)
        bound = self.record().ha_image
        self.running = build(f"applied-unseen-{perm}")
        self.catalog = build("catalog-head") if head is None else head
        supervisor.forget_views()
        return token, bound

    def assert_waiting(self, perm, bound, token=None):
        record = self.record()
        self.assertEqual(ha_policy.current_grants(record), [perm])
        self.assertEqual(record.ha_image, bound)
        self.assertIsNone(record.ha_dropped)
        self.assertFalse(AuditEntry.objects.filter(app_id="hello", op="ha.reconciled").exists())
        if token is not None:
            sent = (len(self.ha.posted), len(self.ha.legacy))
            self.assertEqual(self.reason(self.light(token)), "not_ready")
            self.assertEqual((len(self.ha.posted), len(self.ha.legacy)), sent)  # nothing reached HA
            self.assertEqual(ha_policy.current_grants(self.record()), [perm])  # still kept

    def listed(self, image=None, publisher=MINE, ver="1.0.0", perm=KITCHEN):
        data = catalog_data(v(ver, perm) | {"image": image or self.running})
        data["apps"]["hello"]["repo"] = f"{publisher}/bdh-app-hello"
        return data

    def catalog_down(self):
        self.served = httpx.ConnectError("no route to GitHub")

    def recovers(self, perm, token):
        """The hub's catalog answers and lists the build; the hub admits it."""
        self.served = self.listed(perm=perm)
        catalog.refresh(force=True)
        self.admit(self.running)
        services.reconcile_all()
        record = self.record()
        self.assertEqual(ha_policy.current_grants(record), [perm])
        self.assertEqual(record.ha_image, self.running)
        self.assertIsNone(record.ha_dropped)
        self.assertEqual(self.light(token).status_code, 200)

    # -- the catalog can't be read (lead ruling 2, review 4) --------------------------------

    def outage(self, perm):
        token, bound = self.unknown_build_runs(perm)
        self.catalog_down()
        services._deferred_logged.clear()
        with self.assertLogs("broker.services", "WARNING") as logs:
            self.assertEqual(services.reconcile_all(), [])
        self.assertIn("isn't current", "\n".join(logs.output))
        self.assert_waiting(perm, bound, token)
        self.recovers(perm, token)

    def test_limited_access_waits_through_a_catalog_outage_then_works_again(self):
        self.outage(KITCHEN)

    def test_unlimited_access_waits_through_a_catalog_outage_and_nothing_reaches_ha(self):
        self.outage(LEGACY)

    def test_with_no_catalog_copy_at_all_it_waits(self):
        token, bound = self.unknown_build_runs(KITCHEN)
        catalog.reset()
        self.catalog_down()
        with mock.patch("broker.catalog.snapshot", lambda: None):
            services.reconcile_all()
            self.assert_waiting(KITCHEN, bound, token)

    # -- review 3: a recent copy from before the rebuild, then a failed refresh -------------

    def test_a_failed_refresh_never_turns_a_recent_copys_silence_into_a_drop(self):
        token, bound = self.unknown_build_runs(LEGACY)
        catalog.refresh(force=True)  # a good copy, minutes old, from before the rebuild was published
        self.assertLess(catalog.confirmed_age(), services.CATALOG_CURRENT_FOR)
        self.assertIsNone(catalog.by_image("hello", self.running))
        self.catalog_down()  # the sweep's own refresh fails
        services.reconcile_all()
        self.assertEqual(catalog.confirmed_age(), float("inf"))
        self.assert_waiting(LEGACY, bound, token)
        self.recovers(LEGACY, token)

    def test_another_process_never_drops_on_a_copy_the_sweeps_refresh_couldnt_confirm(self):
        # Round 2, item 3: app_autoupdate (the sweep) and the broker answering the app's calls
        # are separate processes sharing the cache dir; the broker's copy is minutes old and
        # its own last fetch answered. The sweep's refresh fails: the broker must wait too.
        token, bound = self.unknown_build_runs(LEGACY, head="")
        catalog.refresh(force=True)  # minutes old, from before the rebuild was published
        self.catalog_down()
        services.reconcile_all()  # the sweep's refresh fails
        catalog._cache.update(failed=0.0, ok=catalog._disk_mtime())  # the broker never saw that failure
        self.assertEqual(catalog.confirmed_age(), float("inf"))
        self.assert_waiting(LEGACY, bound, token)  # its call is refused, nothing dropped
        self.recovers(LEGACY, token)
        self.assertLess(catalog.confirmed_age(), services.CATALOG_CURRENT_FOR)  # an answer clears it

    def test_a_refresh_that_answers_after_another_processes_failure_is_current_again(self):
        catalog.refresh(force=True)
        self.catalog_down()
        with self.assertRaises(catalog.CatalogError):
            catalog.refresh(force=True)
        catalog._cache.update(failed=0.0)  # read from a process that didn't fail itself
        self.assertEqual(catalog.confirmed_age(), float("inf"))
        self.served = self.listed()
        catalog.refresh(force=True)
        self.assertLess(catalog.confirmed_age(), services.CATALOG_CURRENT_FOR)

    # -- what the admin sees while it waits (UX) ---------------------------------------------

    def apps_page(self):
        users = get_user_model().objects
        admin = users.filter(username="stefan").first() or users.create_superuser("stefan", "s@example.com", "pw")
        self.client.force_login(admin)
        return self.client.get(reverse("hub_settings_apps")).content.decode()

    def manage_note(self):
        from django.template.loader import render_to_string

        c = ha_access.card(self.record())
        return c["name"], render_to_string("hub_settings/_ha_card.html", {"ha_card": c, "app": {"id": "hello"}})

    def test_a_pause_says_so_on_manage_at_once_and_on_the_apps_list_after_the_next_check(self):
        token, bound = self.unknown_build_runs(LEGACY)
        self.catalog_down()
        with self.assertRaises(catalog.CatalogError):
            catalog.refresh(force=True)  # the broker's own refresh fails: its copy can't speak for the build
        self.assertEqual(self.reason(self.light(token)), "not_ready")  # the app's call finds it first
        name, page = self.manage_note()
        self.assertIn(f"Home Assistant control is paused for {name}. Your choices are saved. The hub will "
                      "check the running version again.", page)
        self.assertNotIn("turned off", page)
        self.assertIn("Saved permission: Control anything in Home Assistant.", page)  # UX: not "Can control"
        self.assertNotIn("Can control anything in Home Assistant.", page)
        self.assertNotIn("Home Assistant control paused", self.apps_page())  # not on the first check
        services.reconcile_all()  # the next normal check still can't tell
        self.assertEqual(ha_access.list_flag(self.record()), ("Home Assistant control paused", False))
        self.assertIn("Home Assistant control paused", self.apps_page())
        self.assert_waiting(LEGACY, bound)
        self.recovers(LEGACY, token)  # the pause ends: both clear, no admin action
        self.assertIsNone(self.record().ha_paused)
        self.assertNotIn("is paused", self.manage_note()[1])
        self.assertNotIn("Home Assistant control paused", self.apps_page())

    def test_a_pause_the_sweep_finds_first_is_listed_from_its_second_check(self):
        token, bound = self.unknown_build_runs(KITCHEN)
        self.catalog_down()
        services.reconcile_all()
        self.assertTrue(self.record().ha_paused)
        self.assertNotEqual(ha_access.list_flag(self.record()), ("Home Assistant control paused", False))
        services.reconcile_all()
        self.assertEqual(ha_access.list_flag(self.record()), ("Home Assistant control paused", False))

    def test_a_pause_that_ends_in_a_drop_shows_only_the_drop(self):
        token, _ = self.unknown_build_runs(KITCHEN, head="")
        self.catalog_down()
        services.reconcile_all()
        services.reconcile_all()
        self.assertTrue(self.record().ha_paused)
        self.served = self.listed(ver="0.9.0")  # the catalog answers: another version's build
        services.reconcile_all()
        self.assert_dropped(token)
        record = self.record()
        self.assertIsNone(record.ha_paused)
        self.assertEqual(ha_access.list_flag(record), ("Home Assistant control turned off", True))
        self.assertNotIn("is paused", self.manage_note()[1])

    # -- review 1: the supervisor's head is never proof on its own --------------------------

    def head_listed_unadmitted(self, how):
        token, bound = self.unknown_build_runs(KITCHEN, head=build("applied-unseen-" + KITCHEN))
        self.served = self.listed()
        catalog.refresh(force=True)
        self.seen(how, token)
        self.assert_waiting(KITCHEN, bound, token)
        self.recovers(KITCHEN, token)

    def test_the_supervisors_head_listed_but_unadmitted_waits_on_a_call(self):
        self.head_listed_unadmitted("call")

    def test_the_supervisors_head_listed_but_unadmitted_waits_on_the_sweep(self):
        self.head_listed_unadmitted("reconcile_all")

    def test_the_supervisors_head_the_hubs_copy_doesnt_list_yet_waits(self):
        # The supervisor's copy is newer than the hub's (fetched on its own schedule).
        token, bound = self.unknown_build_runs(KITCHEN, head=build("applied-unseen-" + KITCHEN))
        services.reconcile_all()
        self.assert_waiting(KITCHEN, bound, token)

    def test_the_supervisors_head_listed_for_another_publisher_drops(self):
        token, _ = self.unknown_build_runs(KITCHEN, head=build("applied-unseen-" + KITCHEN))
        self.served = self.listed(publisher="someone-else")
        services.reconcile_all()
        self.assert_dropped(token)

    def test_a_listed_build_for_another_version_drops(self):
        token, _ = self.unknown_build_runs(KITCHEN)
        self.served = self.listed(ver="0.9.0")
        services.reconcile_all()
        self.assert_dropped(token)

    # -- review 2: no supervisor head doesn't skip the hub's own evidence --------------------

    def test_no_supervisor_head_and_a_current_copy_that_doesnt_list_it_drops(self):
        token, _ = self.unknown_build_runs(KITCHEN, head="")
        services.reconcile_all()  # its refresh answers: the copy is current, and silent on the build
        self.assert_dropped(token)

    def test_no_supervisor_head_and_no_usable_evidence_waits(self):
        token, bound = self.unknown_build_runs(KITCHEN, head="")
        self.catalog_down()
        services.reconcile_all()
        self.assert_waiting(KITCHEN, bound, token)

    def test_an_apps_call_never_drops_on_an_older_copy(self):
        # Between sweeps the app's own call has only a copy from the last one: it waits.
        token, bound = self.unknown_build_runs(KITCHEN, head="")
        with mock.patch("broker.catalog.confirmed_age", lambda: services.CATALOG_CURRENT_FOR + 1):
            self.assert_waiting(KITCHEN, bound, token)

    def test_known_evidence_drops_even_while_the_catalog_is_down(self):
        token = self.installed(KITCHEN)
        first = self.running
        self.rebuilt(build("newer"), catalog=build("newer"))
        self.assertEqual(self.light(token).status_code, 200)
        self.catalog_down()
        self.rebuilt(first, catalog=build("newer"))  # an older build the hub admitted before
        self.assert_dropped(token)

class ApproveAgainTests(RebuildBase):
    def dropped(self, perm):
        """Writes dropped for a build the hub never admitted."""
        token = self.installed(perm)
        self.running, self.catalog = build("foreign"), build("newest")
        supervisor.forget_views()
        self.assert_dropped(token)
        return token

    def restore(self):
        """What a Permissions form loaded after the drop carries."""
        return services.restore_token(self.record())

    def admin(self):
        admin = get_user_model().objects.create_superuser("stefan", "s@example.com", "pw")
        self.client.force_login(admin)

    def post(self, perms, **extra):
        resp = self.client.post(reverse("hub_settings_app_permissions", args=["hello"]),
                                {"perm": perms, **extra})
        self.assertIn(resp.status_code, (200, 302))

    def test_the_permissions_switch_turns_unlimited_access_back_on(self):
        token = self.dropped(LEGACY)
        services.set_permissions("hello", ["alerts", LEGACY], keep_scoped_ha=True, restore=self.restore())
        record = self.record()
        self.assertEqual(ha_policy.current_grants(record), [LEGACY])
        self.assertIsNone(record.ha_dropped)
        self.assertIsNone(ha_access.dropped_note(record))
        self.assertEqual(self.light(token).status_code, 200)

    def test_the_manage_form_loaded_after_the_drop_turns_it_back_on(self):
        import re

        token = self.dropped(LEGACY)
        self.admin()
        page = self.client.get(reverse("hub_settings_app_manage", args=["hello"])).content.decode()
        found = re.search(r'name="ha_restore" value="([^"]+)"', page)
        self.assertIsNotNone(found, "the Permissions form carries the drop it was loaded after")
        self.post(["alerts", LEGACY], ha_restore=found.group(1))
        self.assertEqual(ha_policy.current_grants(self.record()), [LEGACY])
        self.assertEqual(self.light(token).status_code, 200)

    # Review 5: only an explicit, fresh choice restores.
    def test_a_form_loaded_before_the_drop_never_turns_it_back_on(self):
        self.dropped(LEGACY)
        self.admin()
        self.post(["alerts", LEGACY])  # the switch was on when that form was loaded
        record = self.record()
        self.assertEqual(ha_policy.current_grants(record), [])
        self.assertTrue(record.ha_dropped)

    def test_a_form_from_an_earlier_drop_never_turns_a_later_one_back_on(self):
        self.dropped(LEGACY)
        earlier = self.restore()
        info = dict(self.record().ha_dropped, at="2099-01-01T00:00:00+00:00")
        AppInstall.objects.filter(app_id="hello").update(ha_dropped=info)  # dropped again since
        self.admin()
        self.post(["alerts", LEGACY], ha_restore=earlier)
        self.assertEqual(ha_policy.current_grants(self.record()), [])

    # Round 2, item 5: the form names the build too.
    def test_a_form_loaded_before_another_build_was_bound_never_turns_it_on_for_that_one(self):
        self.dropped(LEGACY)
        stale = self.restore()
        AppInstall.objects.filter(app_id="hello").update(ha_image=build("bound-since"))
        self.assertNotEqual(self.restore(), stale)
        self.admin()
        self.post(["alerts", LEGACY], ha_restore=stale)
        record = self.record()
        self.assertEqual(ha_policy.current_grants(record), [])
        self.assertTrue(record.ha_dropped)

    def test_a_form_loaded_before_an_update_never_turns_it_on_for_the_new_version(self):
        token = self.dropped(LEGACY)
        stale = self.restore()
        # The hub updates it to 1.1.0 (still asking for the same unlimited access) while its
        # writes are off: the drop note stays, the access binds to 1.1.0's build.
        self.publish(v("1.1.0", LEGACY), v("1.0.0", LEGACY))
        self.running = self.catalog = version("1.1.0")["image"]
        services.update_to("hello", approve=True)
        record = self.record()
        self.assertEqual((record.version, record.ha_image), ("1.1.0", version("1.1.0")["image"]))
        self.assertTrue(record.ha_dropped)
        self.assertEqual(ha_policy.current_grants(record), [])
        self.admin()
        self.post(["alerts", LEGACY], ha_restore=stale)
        self.assertEqual(ha_policy.current_grants(self.record()), [])
        # A form loaded now, on 1.1.0, does: the admin chose it for the build that runs.
        self.post(["alerts", LEGACY], ha_restore=self.restore())
        self.assertEqual(ha_policy.current_grants(self.record()), [LEGACY])
        self.assertEqual(self.light(token_for(self.record())).status_code, 200)

    # Round 3, item 5: the supervisor's own same-version rebuild while writes are off moves
    # neither the binding nor the token generation; the build the form was loaded on does.
    def test_a_form_loaded_before_the_supervisor_rebuilt_it_never_turns_it_on_for_the_rebuild(self):
        self.dropped(LEGACY)
        record = self.record()
        before = (record.version, record.ha_image, record.generation)
        stale = self.restore()
        self.assertTrue(stale)
        self.rebuilt(build("rebuilt-same-version"), catalog=build("rebuilt-same-version"))  # admitted, same version
        services.reconcile_all()  # writes are off: the sweep leaves the binding alone
        record = self.record()
        self.assertEqual((record.version, record.ha_image, record.generation), before)
        self.assertNotEqual(self.restore(), stale)
        self.admin()
        self.post(["alerts", LEGACY], ha_restore=stale)
        record = self.record()
        self.assertEqual(ha_policy.current_grants(record), [])
        self.assertTrue(record.ha_dropped)
        # A form loaded on the rebuild does: the admin chose it for the build that runs.
        self.post(["alerts", LEGACY], ha_restore=self.restore())
        self.assertEqual(ha_policy.current_grants(self.record()), [LEGACY])

    def test_no_restore_while_the_running_build_cant_be_told(self):
        self.dropped(LEGACY)
        token = self.restore()
        with mock.patch("broker.services._view_now", lambda *a, **k: None):  # supervisor down at Save
            self.assertEqual(services.restore_token(self.record()), "")
            services.set_permissions("hello", ["alerts", LEGACY], keep_scoped_ha=True, restore=token)
        self.assertEqual(ha_policy.current_grants(self.record()), [])
        self.assertTrue(self.record().ha_dropped)

    def test_an_unrelated_save_on_a_fresh_form_leaves_it_off(self):
        self.dropped(LEGACY)
        self.admin()
        self.post(["alerts"], ha_restore=self.restore())  # the switch left off
        record = self.record()
        self.assertEqual(ha_policy.current_grants(record), [])
        self.assertTrue(record.ha_dropped)

    def test_not_once_the_hub_stops_accepting_unlimited_access(self):
        self.dropped(LEGACY)
        ha_policy.set_legacy_accept(False)
        services.set_permissions("hello", ["alerts", LEGACY], keep_scoped_ha=True, restore=self.restore())
        self.assertEqual(ha_policy.current_grants(self.record()), [])
        self.assertTrue(self.record().ha_dropped)

    def test_not_while_the_hub_blocks(self):
        self.dropped(LEGACY)
        ha_policy._store_mode("enforce")
        services.set_permissions("hello", ["alerts", LEGACY], keep_scoped_ha=True, restore=self.restore())
        self.assertEqual(ha_policy.current_grants(self.record()), [])

    def test_one_the_admin_turns_off_afterwards_stays_off(self):
        self.dropped(LEGACY)
        token = self.restore()
        services.set_permissions("hello", ["alerts", LEGACY], keep_scoped_ha=True, restore=token)
        services.set_permissions("hello", ["alerts"], keep_scoped_ha=True)
        services.set_permissions("hello", ["alerts", LEGACY], keep_scoped_ha=True, restore=token)
        self.assertEqual(ha_policy.current_grants(self.record()), [])

    def test_never_one_the_hub_did_not_turn_off(self):
        self.dropped(LEGACY)
        other = LEGACY.replace("light", "switch")
        AppInstall.objects.filter(app_id="hello").update(
            requested_permissions=["alerts", LEGACY, other])
        services.set_permissions("hello", ["alerts", LEGACY, other], keep_scoped_ha=True, restore=self.restore())
        self.assertEqual(ha_policy.current_grants(self.record()), [LEGACY])

    def test_manage_never_offers_a_restore_this_version_cant_take(self):
        # Review note: a version that asks for other unlimited access than was turned off.
        self.dropped(LEGACY)
        other = LEGACY.replace("light", "switch")
        AppInstall.objects.filter(app_id="hello").update(requested_permissions=["alerts", other])
        c = ha_access.card(self.record())
        self.assertFalse(c["dropped"]["restore"])
        name, text = self.card_text()
        self.assertIn(f"The hub turned off Home Assistant control for {name} after the app changed. "
                      "This version asks for different Home Assistant permissions, so the hub can't restore "
                      "the previous access. The app needs a version that limits what it can control.", text)
        self.assertNotIn("Control anything in Home Assistant", self.note_of(text))

    def test_a_version_asking_for_other_access_points_to_a_limiting_update_when_there_is_one(self):
        self.dropped(LEGACY)
        other = LEGACY.replace("light", "switch")
        AppInstall.objects.filter(app_id="hello").update(requested_permissions=["alerts", other])
        name, text = self.card_text(limiting_update="1.2.0")
        self.assertIn("This version asks for different Home Assistant permissions, so the hub can't restore "
                      f"the previous access. Use ‘Update to v1.2.0’ to get a version that limits what {name} "
                      "can control.", text)
        self.assertNotIn("The app needs a version", text)

    def test_save_on_the_card_brings_limited_access_back_and_clears_the_note(self):
        token = self.dropped(KITCHEN)
        services.save_ha_access("hello", permissions=[KITCHEN])
        record = self.record()
        self.assertEqual(ha_policy.current_grants(record), [KITCHEN])
        self.assertIsNone(record.ha_dropped)
        self.assertEqual(self.light(token).status_code, 200)

    # What Manage tells the admin to do (UX copy): one instruction per case.
    def card_text(self, **kw):
        import html as htmllib
        import re

        from django.template.loader import render_to_string

        c = ha_access.card(self.record(), **kw)
        page = render_to_string("hub_settings/_ha_card.html", {"ha_card": c, "app": {"id": "hello"}})
        return c["name"], " ".join(htmllib.unescape(re.sub(r"<[^>]+>", " ", page)).split())

    def note_of(self, text):
        """The card's text above Details for support (its style sheet, which names it too, dropped)."""
        return text.rsplit("Details for support", 1)[0].split("What it can control in Home Assistant", 1)[1]

    def support_of(self, text):
        return text.rsplit("Details for support", 1)[1]

    def test_manage_says_how_to_turn_unlimited_access_back_on(self):
        self.dropped(LEGACY)
        name, text = self.card_text()
        head = f"The hub turned off Home Assistant control for {name} after the app changed."
        self.assertIn(head + " In ‘Permissions’, tap ‘Change’, turn on ‘Control anything in Home Assistant’, "
                      "then tap ‘Save’ there.", text)
        # The switch it names is the one the Permissions form shows.
        from hub_settings import apps_views
        self.assertEqual(apps_views.describe(LEGACY)["title"], "Control anything in Home Assistant")
        self.assertNotIn("that permission is off", text)  # said once, by the note
        self.assertIn("A version that limits this isn't out yet.", text)  # the scope hint stays
        self.assertNotIn("v1.0.0", self.note_of(text))  # build details are for support
        self.assertIn("a build of v1.0.0 you hadn't approved", self.support_of(text))

    def test_manage_says_when_the_hub_no_longer_allows_unlimited_access(self):
        self.dropped(LEGACY)
        ha_policy.set_legacy_accept(False)
        name, text = self.card_text()
        self.assertIn("This hub doesn't allow unlimited Home Assistant control. To use this feature again, "
                      f"{name} needs a version that limits what it can control.", text)
        self.assertNotIn("Control anything in Home Assistant", self.note_of(text))
        self.assertNotIn("that permission is off", text)

    def test_manage_points_to_a_limiting_update_when_there_is_one(self):
        self.dropped(LEGACY)
        ha_policy._store_mode("enforce")
        name, text = self.card_text(limiting_update="1.2.0")
        self.assertIn(f"Use ‘Update to v1.2.0’ to get a version that limits what {name} can control.", text)
        self.assertNotIn("Permissions", self.note_of(text))

    def test_manage_says_to_turn_on_limited_access_then_save_on_the_card(self):
        self.dropped(KITCHEN)
        name, text = self.card_text()
        self.assertIn(f"The hub turned off Home Assistant control for {name} after the app changed. "
                      f"Turn on only what you want {name} to control below, then tap ‘Save’ in this card.", text)
