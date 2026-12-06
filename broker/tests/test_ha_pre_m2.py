"""An upgrade from a hub before token provenance (broker 0009): no app loses the Home Assistant
access it holds. The provenance migration records a generation an older hub made with no build
(``IssuedGeneration.image`` "") when the install named none; the first time such a generation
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
class PreM2UpgradeTests(AccessSetup, TransactionTestCase):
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
