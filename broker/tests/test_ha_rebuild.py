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


class CatalogUnavailableDefersTests(RebuildBase):
    """A build the hub holds no admission for, while it can't read a current
    catalog: it defers (keeps the grants and the binding, logs, looks again
    next sweep); it drops only once a current catalog says the build isn't
    the one to run."""

    def unknown_build_runs(self, perm):
        token = self.installed(perm)
        bound = self.record().ha_image
        self.running, self.catalog = build("applied-unseen"), build("catalog-head")
        supervisor.forget_views()
        return token, bound

    def assert_deferred(self, perm, bound):
        record = self.record()
        self.assertEqual(ha_policy.current_grants(record), [perm])
        self.assertEqual(record.ha_image, bound)
        self.assertIsNone(record.ha_dropped)
        self.assertFalse(AuditEntry.objects.filter(app_id="hello", op="ha.reconciled").exists())

    def catalog_down(self):
        self.served = httpx.ConnectError("no route to GitHub")
        aged = mock.patch("broker.catalog.confirmed_age", lambda: float("inf"))
        aged.start()
        self.addCleanup(aged.stop)
        return aged

    def sweep_defers(self, perm):
        token, bound = self.unknown_build_runs(perm)
        self.catalog_down()
        services._deferred_logged.clear()
        with self.assertLogs("broker.services", "WARNING") as logs:
            self.assertEqual(services.reconcile_all(), [])
        self.assertIn("can't be read now", "\n".join(logs.output))
        self.assert_deferred(perm, bound)
        self.light(token)  # an app's own call defers the same way
        self.assert_deferred(perm, bound)

    def test_the_sweep_defers_limited_access_while_the_catalog_cant_be_read(self):
        self.sweep_defers(KITCHEN)

    def test_the_sweep_defers_unlimited_access_while_the_catalog_cant_be_read(self):
        self.sweep_defers(LEGACY)

    def test_with_no_catalog_copy_at_all_it_defers(self):
        _, bound = self.unknown_build_runs(KITCHEN)
        catalog.reset()
        self.served = httpx.ConnectError("down")
        with mock.patch("broker.catalog.snapshot", lambda: None):
            services.reconcile_all()
        self.assert_deferred(KITCHEN, bound)

    def test_a_build_the_current_catalog_lists_but_the_hub_hasnt_admitted_defers(self):
        _, bound = self.unknown_build_runs(KITCHEN)
        listed = catalog_data(v("1.0.0", KITCHEN) | {"image": self.running})
        listed["apps"]["hello"]["repo"] = f"{MINE}/bdh-app-hello"
        self.served = listed
        catalog.refresh(force=True)
        services.reconcile_all()
        self.assert_deferred(KITCHEN, bound)

    def test_once_a_current_catalog_doesnt_list_it_the_writes_drop(self):
        token, _ = self.unknown_build_runs(KITCHEN)
        aged = self.catalog_down()
        services.reconcile_all()
        self.assertEqual(ha_policy.current_grants(self.record()), [KITCHEN])
        aged.stop()
        self.served = catalog_data(v("1.0.0", KITCHEN))
        catalog.refresh(force=True)
        services.reconcile_all()
        self.assert_dropped(token)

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

    def test_the_permissions_switch_turns_unlimited_access_back_on(self):
        token = self.dropped(LEGACY)
        services.set_permissions("hello", ["alerts", LEGACY], keep_scoped_ha=True)
        record = self.record()
        self.assertEqual(ha_policy.current_grants(record), [LEGACY])
        self.assertIsNone(record.ha_dropped)
        self.assertIsNone(ha_access.dropped_note(record))
        self.assertEqual(self.light(token).status_code, 200)

    def test_the_manage_form_turns_unlimited_access_back_on(self):
        token = self.dropped(LEGACY)
        admin = get_user_model().objects.create_superuser("stefan", "s@example.com", "pw")
        self.client.force_login(admin)
        resp = self.client.post(reverse("hub_settings_app_permissions", args=["hello"]),
                                {"perm": ["alerts", LEGACY]})
        self.assertIn(resp.status_code, (200, 302))
        self.assertEqual(ha_policy.current_grants(self.record()), [LEGACY])
        self.assertEqual(self.light(token).status_code, 200)

    def test_not_once_the_hub_stops_accepting_unlimited_access(self):
        self.dropped(LEGACY)
        ha_policy.set_legacy_accept(False)
        services.set_permissions("hello", ["alerts", LEGACY], keep_scoped_ha=True)
        self.assertEqual(ha_policy.current_grants(self.record()), [])
        self.assertTrue(self.record().ha_dropped)

    def test_not_while_the_hub_blocks(self):
        self.dropped(LEGACY)
        ha_policy._store_mode("enforce")
        services.set_permissions("hello", ["alerts", LEGACY], keep_scoped_ha=True)
        self.assertEqual(ha_policy.current_grants(self.record()), [])

    def test_one_the_admin_turns_off_afterwards_stays_off(self):
        self.dropped(LEGACY)
        services.set_permissions("hello", ["alerts", LEGACY], keep_scoped_ha=True)
        services.set_permissions("hello", ["alerts"], keep_scoped_ha=True)
        services.set_permissions("hello", ["alerts", LEGACY], keep_scoped_ha=True)
        self.assertEqual(ha_policy.current_grants(self.record()), [])

    def test_never_one_the_hub_did_not_turn_off(self):
        self.dropped(LEGACY)
        other = LEGACY.replace("light", "switch")
        AppInstall.objects.filter(app_id="hello").update(
            requested_permissions=["alerts", LEGACY, other])
        services.set_permissions("hello", ["alerts", LEGACY, other], keep_scoped_ha=True)
        self.assertEqual(ha_policy.current_grants(self.record()), [LEGACY])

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
