"""A purged uninstall ("Also delete its data and settings") leaves nothing of the app's own data on the hub.

Every hub table keyed by an app (an app-id field, or a link to its install) must be on one of three
lists here: PURGED (``services.PURGED_APP_DATA``: deleted by a purged uninstall, kept without purge for a
reinstall), DROPPED (deleted by every uninstall) or KEPT (audit, history, admin decisions, security
ledgers, cleared by their own mechanism). A new table keyed by app fails ``test_every_app_table_is_on_a_list``
until someone decides which.
"""
from pathlib import Path
from unittest.mock import patch

from django.apps import apps
from django.conf import settings
from django.db import models
from django.test import TestCase, override_settings
from django.utils import timezone

from broker import catalog, services
from broker.models import AppInstall

from .base import make_install, reset_broker, sequential_generations, skip_sleep
from .test_supervisor import SUPERVISOR, CatalogTestCase, SupervisorMixin, catalog_data

# Fields that name an app (or its install) in the hub's own tables.
APP_FIELDS = {"app_id", "owner_app_id", "source_app", "regroup_app", "owner", "provider", "consumer",
              "install", "install_id"}

DROPPED = {
    "broker.AppInstall": "the install row",
    "broker.AppLease": "released when the uninstall ends",
    "broker.AppSubscription": "events_bridge.forget on the install's delete",
    "broker.ShareBlob": "shares.forget on the install's delete",
    "broker.ShareRevision": "shares.forget on the install's delete",
    "broker.ShareGrant": "shares.forget on the install's delete (as provider and as consumer)",
    "broker.AdmittedBuild": "cascades with the install",
    "broker.HaTargetPick": "cascades with the install",
    "broker.HaPickState": "cascades with the install",
    "broker.HaSceneApproval": "cascades with the install",
    "broker.HaDeclinedGrant": "cascades with the install",
    "broker.WakeState": "cascades with the install",
    "appliances.ApplianceProposal": "connector_ops.forget_install",
}

KEPT = {
    "broker.AuditEntry": "audit",
    "hub_settings.AccountChallenge": "security: a consumed challenge stays so no redraw re-arms it; swept after a day",
    "broker.IssuedGeneration": "security: a token generation is never given to the app id again",
    "broker.PendingOp": "operation journal, settled by broker.oplog",
    "broker.TicketUse": "security: spent tickets, pruned once expired",
    "netroutes.RouteOp": "audit: the network-route change journal (who changed a route, and whether UniFi confirmed it)",
    "broker.HaTargetUse": "history (Last used)",
    "broker.HaShadowCount": "history (the Block gate's counts)",
    "broker.HaGateWaiver": "admin decision, bound to the app's revision",
    "appliances.Appliance": "the appliance itself: the uninstall's Keep/Remove choice decides",
    "appliances.Binding": "history (kept after the install row is gone)",
    "appliances.Command": "history",
    "appliances.PendingChange": "outbox; the flusher drops rows of gone installs",
    "appliances.ApplianceContract": "the schema kept appliances still use",
    "appliances.ContractApproval": "admin approval, never deleted (a rollback is admitted at once)",
    "appliances.IgnoredProposal": "admin decision, kept across a reinstall",
    "appliances.AttemptEvidence": "history (a command attempt's evidence)",
    "appliances.Confirmation": "a person's one-use confirmation, expires in minutes",
    "appliances.ConsumerReasons": "per token generation (never reused)",
    "appliances.SettleNote": "admin notice about a build (install ids are never reused)",
    "egress.GatewayGap": "connection report counts (egress.jobs purge)",
    "egress.EgressHost": "connection report (egress.jobs purge clears it)",
    "egress.EgressDomain": "connection report: the admin's reviews survive uninstall (egress.jobs)",
    "egress.EgressMismatchClear": "admin decision (Looks fine)",
    "egress.EgressNotice": "connection report (egress.jobs purge clears it)",
    "egress.EgressState": "the regroup cursor",
    "egress.EgressPurge": "the purge request itself",
    "egress.EgressAction": "admin undo log, kept a day",
}


def _label(model):
    return f"{model._meta.app_label}.{model.__name__}"


def app_tables():
    """Every concrete model of the hub's own code with a field that names an app."""
    base = Path(settings.BASE_DIR).resolve()
    out = set()
    for model in apps.get_models():
        if not Path(apps.get_app_config(model._meta.app_label).path).resolve().is_relative_to(base):
            continue  # Django, third-party and site-installed apps
        for field in model._meta.concrete_fields:
            if field.name in APP_FIELDS or (isinstance(field, models.ForeignKey)
                                            and field.related_model is AppInstall):
                out.add(_label(model))
    return out


def rows_of(label, app_id, install_pk):
    """How many rows of ``label`` belong to ``app_id`` (or its install, by pk: a row left behind by a
    gone install must still count)."""
    model = apps.get_model(label)
    names = {f.name for f in model._meta.concrete_fields}
    q = models.Q()
    for name in ("app_id", "owner_app_id", "source_app", "regroup_app", "owner", "provider", "consumer"):
        if name in names:
            q |= models.Q(**{name: app_id})
    if "install" in names and model._meta.get_field("install").is_relation:
        q |= models.Q(install_id=install_pk)
    elif "install_id" in names:
        q |= models.Q(install_id=install_pk)
    if not q:
        return 0  # keyed by app some other way (a cursor): no rows of the app's own
    return model.objects.filter(q).count()


def seed(app_id, install):
    """One row for ``app_id`` in every PURGED and DROPPED table; returns the labels seeded."""
    from appliances.models import ApplianceProposal
    from broker.models import (AdmittedBuild, AppSubscription, HaDeclinedGrant, HaPickState, HaSceneApproval,
                               HaTargetPick, ShareBlob, ShareGrant, ShareRevision, WakeState)
    from hub_settings.models import AppSecret, AppSetting, AppState

    now = timezone.now()
    AppSetting.objects.create(app_id=app_id, key="k", value=1)
    AppState.objects.create(app_id=app_id, key="k", value={"n": 1})
    AppSecret.objects.create(app_id=app_id, name="password", key_id="k1", nonce=b"n", ciphertext=b"c")
    AppSubscription.objects.create(app_id=app_id, kind=AppSubscription.EVENTS, payload=["x/#"])
    blob = ShareBlob.objects.create(sha256="0" * 64, mime="text/plain", size=1, data=b"x", owner=app_id)
    ShareRevision.objects.create(provider=app_id, name="s", revision=1, main_sha=blob)
    ShareGrant.objects.create(consumer=app_id, provider="third", name="s")
    ShareGrant.objects.create(consumer="third", provider=app_id, name="s")
    AdmittedBuild.objects.create(install=install, app_id=app_id, image="img")
    HaTargetPick.objects.create(install=install, instance="ha", cap="light.turn_on", target="light.a")
    HaPickState.objects.create(install=install, instance="ha", cap="light.turn_on")
    HaSceneApproval.objects.create(install=install, instance="ha", scene="scene.a", members_hash="h")
    HaDeclinedGrant.objects.create(install=install, permission="ha.call:light.turn_on")
    WakeState.objects.create(install=install)
    ApplianceProposal.objects.create(app_id=app_id, install_id=install.pk, local_id="l1", type="lights/1",
                                     contract="lights/1", name="Lamp", created=now, updated=now)
    return set(services.PURGED_APP_DATA) | (set(DROPPED) - {"broker.AppInstall", "broker.AppLease"})


class ClassificationTests(TestCase):
    def test_every_app_table_is_on_a_list(self):
        listed = set(services.PURGED_APP_DATA) | set(DROPPED) | set(KEPT)
        self.assertEqual(sorted(app_tables() - listed), [],
                         "a table keyed by app: add it to PURGED_APP_DATA (app data a purge deletes), "
                         "or to DROPPED/KEPT here with the reason")
        self.assertEqual(set(services.PURGED_APP_DATA) & (set(DROPPED) | set(KEPT)), set())
        self.assertEqual(set(DROPPED) & set(KEPT), set())

    def test_the_lists_name_real_tables(self):
        found = app_tables()
        for label in set(services.PURGED_APP_DATA) | set(DROPPED) | set(KEPT):
            with self.subTest(label):
                self.assertIn(label, found)


@override_settings(**SUPERVISOR)
class PurgeTests(SupervisorMixin, CatalogTestCase, TestCase):
    maxDiff = None

    def setUp(self):
        super().setUp()
        reset_broker()
        self.addCleanup(reset_broker)
        sequential_generations(self)
        skip_sleep(self)
        patcher = patch("broker.remote.fetch_manifest", side_effect=lambda install, **kw: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.served = catalog_data()
        catalog.refresh(force=True)
        self.record = services.install("hello")
        self.seeded = seed("hello", self.record)
        self.other = make_install("other")
        seed("other", self.other)
        self.before_other = self.counts("other")

    def rows(self, label, app_id="hello"):
        return rows_of(label, app_id, (self.record if app_id == "hello" else self.other).pk)

    def counts(self, app_id):
        return {label: self.rows(label, app_id) for label in sorted(app_tables())}

    def test_a_purged_uninstall_leaves_no_app_data(self):
        for label in self.seeded:
            self.assertEqual(self.rows(label), 2 if label == "broker.ShareGrant" else 1, label)
        services.uninstall("hello", purge=True)
        for label in sorted(set(services.PURGED_APP_DATA) | set(DROPPED)):
            with self.subTest(label):
                self.assertEqual(self.rows(label), 0)
        self.assertEqual(self.counts("other"), self.before_other)

    def test_without_purge_settings_state_and_secrets_stay(self):
        services.uninstall("hello", purge=False)
        for label in services.PURGED_APP_DATA:
            with self.subTest(label):
                self.assertEqual(self.rows(label), 1)
        for label in sorted(DROPPED):
            with self.subTest(label):
                self.assertEqual(self.rows(label), 0)
        self.assertEqual(self.counts("other"), self.before_other)

    def test_the_purge_commits_with_the_rest_of_the_local_uninstall(self):
        # A failure inside the purge rolls back all of the hub's half: the install and its data stay.
        real = services._purge_app_data

        def half(app_id):
            real(app_id)
            raise RuntimeError("boom")

        with patch.object(services, "_purge_app_data", side_effect=half):
            with self.assertRaises(RuntimeError):
                services.finish_local_uninstall(AppInstall.objects.get(app_id="hello"), purge=True)
        self.assertTrue(AppInstall.objects.filter(app_id="hello").exists())
        for label in services.PURGED_APP_DATA:
            with self.subTest(label):
                self.assertEqual(self.rows(label), 1)


    # -- a write authenticated before a purged uninstall can't put the app's data back ---------------

    def write(self, op, payload, during=None):
        import json

        from broker import views
        from hub_settings import vault

        from .base import auth

        vault.set_provider(vault.StaticKeyProvider(("k1", b"\x07" * 32)))
        self.addCleanup(vault.set_provider, None)
        header = auth(self.record)
        with patch.object(views.lifecycle, "seen", side_effect=during):  # right after authentication
            return self.client.post(f"/_broker/rpc/{op}", json.dumps(payload), content_type="application/json",
                                    SERVER_PORT="8099", HTTP_AUTHORIZATION=header)

    def test_a_write_paused_after_authentication_is_refused_once_purged(self):
        from hub_settings.models import AppSecret, AppState

        def uninstall_now(install):
            services.uninstall("hello", purge=True)

        for op, payload, model in (("state.set", {"app": "hello", "key": "late", "value": 1}, AppState),
                                   ("secrets.set", {"name": "late", "value": "x"}, AppSecret)):
            with self.subTest(op):
                if not AppInstall.objects.filter(app_id="hello").exists():
                    self.record = services.install("hello")
                self.assertEqual(self.write(op, payload).status_code, 200)  # installed: written
                resp = self.write(op, payload, during=uninstall_now)
                self.assertEqual(resp.status_code, 404, resp.content)
                self.assertEqual(resp.json()["error"]["code"], "not_found")
                self.assertFalse(model.objects.filter(app_id="hello").exists())
                self.assertEqual(self.counts("other"), self.before_other)

class SettleExactRequestTests(TestCase):
    def test_a_newer_request_isnt_confirmed_by_the_check_of_an_older_one(self):
        from datetime import timedelta

        from egress import jobs
        from egress.models import EgressPurge

        older = timezone.now() - timedelta(minutes=5)
        newer = older + timedelta(minutes=1)
        jobs.mark_purge("gone-app", now=older)

        def checked_then_replaced(row):
            jobs.mark_purge("gone-app", now=newer)  # a new attempt's request while the old one was checked
            return jobs.GONE

        with patch.object(jobs, "_gone", side_effect=checked_then_replaced):
            self.assertEqual(jobs.settle_requests(), 0)
        row = EgressPurge.objects.get(app_id="gone-app")
        self.assertEqual((row.requested, row.purged_at), (newer, None))
        with patch.object(jobs, "_gone", return_value=jobs.GONE):
            self.assertEqual(jobs.settle_requests(), 1)  # checked as it is now: confirmed
        self.assertIsNotNone(EgressPurge.objects.get(app_id="gone-app").purged_at)
