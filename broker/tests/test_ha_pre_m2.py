"""An upgrade from a hub before token provenance (broker 0009): no app loses the Home Assistant
access it holds. The provenance migration records a generation an older hub made with no build
(``IssuedGeneration.image`` "") when the install named none, or with the build the hub admitted,
which a supervisor's own same-version rebuild may have replaced since; the first time such a generation
must prove which build it was minted for (a swap's settle), it is adopted once, only when the
container itself presents its token and runs the catalog's build of the version it runs
(services._grandfather). Anything else stays fenced."""
import json
from unittest import mock

from django.conf import settings
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings

from broker import services, supervisor, tokens
from broker.models import AuditEntry, IssuedGeneration
from broker.tokens import token_for

from .test_ha_access import HALL, KITCHEN, LEGACY, AccessSetup, v
from .test_supervisor import SUPERVISOR, version

BEFORE = [("appliances", "0003_install_protect"), ("broker", "0009_settings_pending")]
GEN = 7


def _migrate(targets=None):
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate(targets or executor.loader.graph.leaf_nodes())
    executor.loader.build_graph()


@override_settings(**SUPERVISOR)
class PreM2Base(AccessSetup, TransactionTestCase):
    """A pre-M2 hub's snapshot, then the deploy (no tests)."""

    databases = {"default"}

    def setUp(self):
        super().setUp()
        _migrate(BEFORE)
        self.addCleanup(_migrate)

    def upgrade_from(self, *perms, manifest_image=""):
        """A pre-M2 hub's ``hello`` at 1.0.0 holding ``perms`` on token generation GEN, its container
        running 1.0.0's catalog build with that token; then the deploy's migrations."""
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        Old = executor.loader.project_state(BEFORE).apps.get_model("broker", "AppInstall")
        asked = ["alerts", *perms]
        Old.objects.create(app_id="hello", version="1.0.0", port=9100, upstream="http://10.213.0.2:8000",
                           runtime="container", network="none", manifest_image=manifest_image,
                           requested_permissions=asked, granted_permissions=asked, generation=GEN)
        self.sup.apps["hello"] = {"version": "1.0.0", "network": "none", "slot": 0,
                                  "token": tokens.app_token(settings.SECRET_KEY, "hello", GEN)}
        _migrate()
        return self.record()

    def issued(self):
        return IssuedGeneration.objects.get(app_id="hello", generation=GEN).image


class PreM2UpgradeTests(PreM2Base):
    def test_an_app_holding_access_keeps_it_across_the_deploy_with_no_new_token(self):
        self.publish(v("1.0.0", LEGACY))
        record = self.upgrade_from(LEGACY)
        self.assertEqual((record.generation, self.issued()), (GEN, ""))  # the snapshot this is about
        token = token_for(record)
        with mock.patch.object(tokens, "next_generation", wraps=tokens.next_generation) as draw:
            self.assertEqual(self.light(token).status_code, 200)
            services.reconcile_all()            # every app_autoupdate pass
            services.settle_pending_access()
            self.assertEqual(self.light(token).status_code, 200)
        record = self.record()
        self.assertEqual((draw.call_count, record.generation, record.settings_pending), (0, GEN, False))

    def test_the_first_swap_a_pre_m2_token_settles_adopts_it_once(self):
        self.publish(v("1.0.0", KITCHEN))
        record = self.upgrade_from(KITCHEN)
        old = token_for(record)
        self.assertEqual(self.light(old).status_code, 200)
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        services.update_to("hello", approve=True, wait=False)
        # The update didn't take: the supervisor runs 1.0.0's catalog build on the pre-M2 token.
        self.sup.apps["hello"].update(version="1.0.0", token=old)
        services.settle_ha_access(self.record(), supervisor.get_app("hello"))
        record = self.record()
        self.assertIsNone(record.pending_access)
        self.assertEqual((record.generation, record.ha_generation), (GEN, GEN))
        self.assertEqual(self.issued(), version("1.0.0")["image"])
        self.assertEqual(self.light(old).status_code, 200)  # no re-pair: the token it always had
        row = AuditEntry.objects.get(app_id="hello", op="ha.generation_adopted")
        self.assertEqual(json.loads(row.detail)["generation"], GEN)
        # Once: the build is recorded now, a second settle has nothing to adopt.
        self.assertFalse(services._grandfather(record, GEN, supervisor.get_app("hello"),
                                               version("1.0.0")["image"]))

    def _swap_rolled_back(self, **running):
        self.publish(v("1.0.0", KITCHEN))
        old = token_for(self.upgrade_from(KITCHEN))
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        services.update_to("hello", approve=True, wait=False)
        self.sup.apps["hello"].update(version="1.0.0", token=old)
        for name, value in running.items():
            setattr(self.sup, name, value)
        services.settle_ha_access(self.record(), supervisor.get_app("hello"))

    def assert_fenced(self):
        self.assertIsNotNone(self.record().pending_access)
        self.assertEqual(self.issued(), "")
        self.assertFalse(AuditEntry.objects.filter(op="ha.generation_adopted").exists())

    def test_a_build_that_isnt_the_catalogs_digest_stays_fenced(self):
        other = "ghcr.io/blackdiamondhub/bdh-app-hello@sha256:" + "e" * 64
        self._swap_rolled_back(container_image_for=lambda app_id, ver: other)
        self.assert_fenced()

    def test_another_versions_catalog_build_stays_fenced(self):
        self._swap_rolled_back(container_image_for=lambda app_id, ver: version("2.0.0")["image"])
        self.assert_fenced()

    def test_a_container_presenting_another_token_stays_fenced(self):
        self._swap_rolled_back(container_token="not-the-pre-m2-token")
        self.assert_fenced()

    def test_a_stopped_container_stays_fenced(self):
        self._swap_rolled_back(running=False)
        self.assert_fenced()


    def test_each_condition_is_needed(self):
        self.publish(v("1.0.0", LEGACY))
        record = self.upgrade_from(LEGACY)
        good = supervisor.get_app("hello")
        image = version("1.0.0")["image"]
        self.assertEqual((good["running"], good["container_image"]), (True, image))
        for change in ({"running": False}, {"running": None},
                       {"container_token_id": tokens.token_id("hello", GEN + 1)}, {"container_token_id": None},
                       {"installed_version": "2.0.0"}, {"installed_version": ""}):
            with self.subTest(change=change):
                self.assertFalse(services._grandfather(record, GEN, {**good, **change}, image))
        other = "ghcr.io/blackdiamondhub/bdh-app-hello@sha256:" + "e" * 64
        self.assertFalse(services._grandfather(record, GEN, good, other))
        self.assertFalse(services._grandfather(record, GEN + 1, good, image))  # no such generation
        self.assertEqual(self.issued(), "")
        self.assertTrue(services._grandfather(record, GEN, good, image))
        self.assertEqual(self.issued(), image)


# A build of 1.0.0 the hub admitted before the supervisor rebuilt it on its own (#505): the catalog
# replaced it in place with version("1.0.0")["image"], so it no longer lists it.
STALE = "ghcr.io/blackdiamondhub/bdh-app-hello@sha256:" + "5" * 64


class StaleRebuildTests(PreM2Base):
    """A pre-M2 token recorded for the build the hub admitted, which a supervisor's same-version rebuild
    has replaced since: adopted once for the catalog's current build of that version."""

    def swap_back(self, perms=(KITCHEN,), after_deploy=None):
        self.publish(v("1.0.0", *perms))
        record = self.upgrade_from(*perms, manifest_image=STALE)
        self.assertEqual((record.admitted_image, self.issued()), (STALE, STALE))  # the snapshot
        if after_deploy:
            after_deploy()
        old = token_for(record)
        self.assertEqual(self.light(old).status_code, 200)  # steady state checks no build
        self.publish(v("2.0.0", HALL), v("1.0.0", *perms))
        services.update_to("hello", approve=True, wait=False)
        self.sup.apps["hello"].update(version="1.0.0", token=old)
        services.settle_ha_access(self.record(), supervisor.get_app("hello"))
        return old

    def test_a_stale_same_version_build_is_adopted_once(self):
        old = self.swap_back()
        record = self.record()
        self.assertIsNone(record.pending_access)
        self.assertEqual((record.generation, record.ha_generation), (GEN, GEN))
        self.assertEqual(self.issued(), version("1.0.0")["image"])
        self.assertEqual(self.light(old).status_code, 200)
        detail = json.loads(AuditEntry.objects.get(app_id="hello", op="ha.generation_adopted").detail)
        self.assertEqual((detail["generation"], detail["from_image"]), (GEN, services._digest(STALE)))

    def test_a_recorded_digest_that_isnt_the_admitted_build_stays_fenced(self):
        other = "ghcr.io/blackdiamondhub/bdh-app-hello@sha256:" + "6" * 64
        self.swap_back(after_deploy=lambda: IssuedGeneration.objects.filter(
            app_id="hello", generation=GEN).update(image=other))
        self.assertIsNotNone(self.record().pending_access)
        self.assertEqual(self.issued(), other)
        self.assertFalse(AuditEntry.objects.filter(op="ha.generation_adopted").exists())

    def test_a_recorded_digest_of_another_version_stays_fenced(self):
        # The digest the token was recorded for is the catalog's build of another version.
        self.publish(v("1.0.0", KITCHEN))
        record = self.upgrade_from(KITCHEN, manifest_image=version("0.9.0")["image"])
        old = token_for(record)
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN), v("0.9.0", KITCHEN))
        services.update_to("hello", approve=True, wait=False)
        self.sup.apps["hello"].update(version="1.0.0", token=old)
        services.settle_ha_access(self.record(), supervisor.get_app("hello"))
        self.assertIsNotNone(self.record().pending_access)
        self.assertEqual(self.issued(), version("0.9.0")["image"])
        self.assertFalse(AuditEntry.objects.filter(op="ha.generation_adopted").exists())

    def test_each_condition_is_needed_for_a_stale_build(self):
        self.publish(v("1.0.0", LEGACY))
        record = self.upgrade_from(LEGACY, manifest_image=STALE)
        good = supervisor.get_app("hello")
        image = version("1.0.0")["image"]
        for change in ({"running": False}, {"container_token_id": tokens.token_id("hello", GEN + 1)},
                       {"installed_version": "2.0.0"}):
            with self.subTest(change=change):
                self.assertFalse(services._grandfather(record, GEN, {**good, **change}, image))
        other = "ghcr.io/blackdiamondhub/bdh-app-hello@sha256:" + "6" * 64
        with self.subTest("not the admitted build"):
            self.assertFalse(services._grandfather(record.__class__(**{
                **{f.attname: getattr(record, f.attname) for f in record._meta.concrete_fields},
                "admitted_image": other}), GEN, good, image))
        with self.subTest("the admitted build is another version's catalog build"):
            self.publish(v("1.0.0", LEGACY), v("0.9.0", LEGACY))
            gone = version("0.9.0")["image"]
            IssuedGeneration.objects.filter(app_id="hello", generation=GEN).update(image=gone)
            record.admitted_image = gone
            self.assertFalse(services._grandfather(record, GEN, good, image))
            IssuedGeneration.objects.filter(app_id="hello", generation=GEN).update(image=STALE)
            record.admitted_image = STALE
        with self.subTest("a swap's new version on the old token"):
            # The old token's build is the version the swap replaces; never the version it installs.
            self.publish(v("2.0.0", HALL), v("1.0.0", LEGACY))
            record.pending_access = {"generation": GEN + 1, "old_generation": GEN,
                                     "version": "2.0.0", "old_version": "1.0.0"}
            new = {**good, "installed_version": "2.0.0"}
            self.assertFalse(services._grandfather(record, GEN, new, version("2.0.0")["image"]))
            record.pending_access = None
        self.assertEqual(self.issued(), STALE)
        self.assertTrue(services._grandfather(record, GEN, good, image))
        self.assertEqual(self.issued(), image)
        self.assertFalse(services._grandfather(record, GEN, good, image))  # once

    def test_only_generations_an_older_image_made_are_legacy(self):
        self.publish(v("1.0.0", LEGACY))
        record = self.upgrade_from(LEGACY, manifest_image=STALE)
        self.assertTrue(IssuedGeneration.objects.get(app_id="hello", generation=GEN).legacy)  # migration 0018
        drawn = tokens.next_generation("hello", image=STALE)
        self.assertFalse(IssuedGeneration.objects.get(app_id="hello", generation=drawn).legacy)
        tokens.record("hello", GEN + 1)  # one an older image made, recorded late
        self.assertTrue(IssuedGeneration.objects.get(app_id="hello", generation=GEN + 1).legacy)
        self.assertEqual(record.generation, GEN)

    def test_a_post_m2_token_on_a_same_version_rebuild_stays_fenced(self):
        # A token this hub drew for the admitted build (a rotation): never adopted for another build of
        # that version, though everything else about it matches a pre-M2 one.
        self.publish(v("1.0.0", KITCHEN))
        record = self.upgrade_from(KITCHEN, manifest_image=STALE)
        _old, drawn = tokens.rotate(record)
        self.assertEqual(tokens.image_of("hello", drawn), STALE)
        type(record).objects.filter(pk=record.pk).update(generation=drawn)
        token = tokens.app_token(settings.SECRET_KEY, "hello", drawn)
        self.sup.apps["hello"]["token"] = token
        view = supervisor.get_app("hello")
        image = version("1.0.0")["image"]
        self.assertFalse(services._grandfather(self.record(), drawn, view, image))
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        services.update_to("hello", approve=True, wait=False)
        self.sup.apps["hello"].update(version="1.0.0", token=token)
        services.settle_ha_access(self.record(), supervisor.get_app("hello"))
        self.assertIsNotNone(self.record().pending_access)
        self.assertEqual(tokens.image_of("hello", drawn), STALE)
        self.assertFalse(AuditEntry.objects.filter(op="ha.generation_adopted").exists())

    def test_a_second_adoption_after_the_admitted_build_moves_on_is_refused(self):
        self.publish(v("1.0.0", LEGACY))
        record = self.upgrade_from(LEGACY, manifest_image=STALE)
        good = supervisor.get_app("hello")
        first = version("1.0.0")["image"]
        self.assertTrue(services._grandfather(record, GEN, good, first))
        self.assertFalse(IssuedGeneration.objects.get(app_id="hello", generation=GEN).legacy)
        # The hub admits that build; the supervisor rebuilds 1.0.0 again on its own.
        type(record).objects.filter(pk=record.pk).update(admitted_image=first)
        again = "ghcr.io/blackdiamondhub/bdh-app-hello@sha256:" + "7" * 64
        self.publish(version("1.0.0", permissions=["alerts", LEGACY], image=again))
        self.assertFalse(services._grandfather(self.record(), GEN, good, again))
        self.assertEqual(self.issued(), first)
        self.assertEqual(AuditEntry.objects.filter(op="ha.generation_adopted").count(), 1)

    def test_the_new_version_running_on_the_old_token_stays_fenced(self):
        # The update ran but on the old token: the old token's build is the old version's, never the new.
        self.publish(v("1.0.0", KITCHEN))
        old = token_for(self.upgrade_from(KITCHEN, manifest_image=STALE))
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        services.update_to("hello", approve=True, wait=False)
        self.sup.apps["hello"].update(version="2.0.0", token=old)
        services.settle_ha_access(self.record(), supervisor.get_app("hello"))
        self.assertEqual(self.issued(), STALE)
        self.assertFalse(AuditEntry.objects.filter(op="ha.generation_adopted").exists())
