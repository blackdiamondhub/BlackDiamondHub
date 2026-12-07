"""Who holds which Home Assistant access through install, update, rollback,
Save and the CLI (plan §6.1, §6.4): unlimited access is never granted
anew, scoped access moves only with the container that runs it, and a
rollback never brings unlimited access back silently."""
import io
import json
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from broker import catalog, ha_policy, services, supervisor, tokens
from broker.models import AppInstall, AuditEntry, HaPickState, HaTargetPick
from broker.ratelimit import limiter
from broker.tokens import previous_token, token_for

from .test_ha_scope import FakeHA
from .test_supervisor import SUPERVISOR, CatalogTestCase, SupervisorMixin, catalog_data, version

LEGACY = "ha.call:light.turn_on"
KITCHEN = "ha.call:light.turn_on@light.kitchen"
HALL = "ha.call:light.turn_on@light.hall"
PICK = "ha.call:light.turn_on@pick:light.*"


def v(ver, *perms):
    return version(ver, permissions=["alerts", *perms])


class AccessSetup(SupervisorMixin, CatalogTestCase):
    """A hub with a fake supervisor, catalog and Home Assistant (no tests; mixed with a test case)."""

    def setUp(self):
        super().setUp()
        # A supervisor that reports the running token (token_id) and the
        # catalog's image, as the scoped-grant supervisor does.
        self.sup.token_ids = True
        self.sup.image_for = lambda app_id, ver: version(ver)["image"]
        for target, fn in (("broker.services.sleep", lambda s: None),
                           ("broker.remote.fetch_manifest", lambda install, **kw: None),
                           ("hub_settings.ha.default_id", lambda: "ha"),
                           ("hub_settings.ha.exists", lambda i: i == "ha")):
            p = mock.patch(target, fn)
            p.start()
            self.addCleanup(p.stop)
        self.ha = FakeHA()
        for eid in ("light.kitchen", "light.hall"):
            self.ha.add(eid)
        for name in ("get_entity_state", "get_entity_states", "ws_commands", "post_service", "call_service"):
            p = mock.patch(f"bdh_sdk.ha.{name}", getattr(self.ha, name))
            p.start()
            self.addCleanup(p.stop)

    def publish(self, *versions):
        self.served = catalog_data(*versions)
        catalog.refresh(force=True)

    def record(self):
        return AppInstall.objects.get(app_id="hello")

    def access(self, generation=None):
        return ha_policy.grants_for_call(self.record(), generation)

    def light(self, token, entity="light.kitchen"):
        limiter.reset()
        return self.client.post("/_broker/rpc/ha.call_service",
                                json.dumps({"domain": "light", "service": "turn_on", "entity_id": entity}),
                                content_type="application/json", SERVER_PORT="8099",
                                HTTP_AUTHORIZATION=f"Bearer {token}")


@override_settings(**SUPERVISOR)
class AccessBase(AccessSetup, TestCase):
    """A hub with a fake supervisor, catalog and Home Assistant (no tests)."""


class AccessTests(AccessBase):
    # --- fresh installs ---------------------------------------------------------

    def test_a_fresh_legacy_install_is_shadowed_while_the_hub_accepts_it(self):
        self.publish(v("1.0.0", LEGACY))
        services.install("hello")
        self.assertEqual(self.access(), [LEGACY])

    def test_a_fresh_legacy_install_is_refused_once_the_hub_stops_accepting_it(self):
        ha_policy.set_legacy_accept(False)
        self.publish(v("1.0.0", LEGACY))
        with self.assertRaisesMessage(services.UnlimitedRefused,
                                      "can control anything in Home Assistant, which this hub no longer "
                                      "allows, so it can't be installed"):
            services.install("hello")
        self.assertFalse(AppInstall.objects.exists())
        self.assertFalse(any(r.method == "PUT" for r in self.sup.requests))

    def test_a_fresh_legacy_install_is_refused_once_this_hub_blocks(self):
        ha_policy._store_mode("enforce")
        self.publish(v("1.0.0", LEGACY))
        with self.assertRaisesMessage(services.UnlimitedRefused, "so it can't be installed"):
            services.install("hello")
        self.assertFalse(AppInstall.objects.exists())
        ha_policy._store_mode("log")
        services.install("hello")
        self.assertEqual(self.access(), [LEGACY])

    def test_a_scoped_install_gets_exactly_its_grant(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        self.assertEqual(self.access(), [KITCHEN])

    # --- legacy -> scoped -------------------------------------------------------

    def test_an_update_to_scoped_keeps_the_old_access_until_save(self):
        self.publish(v("1.0.0", LEGACY))
        services.install("hello")
        self.publish(v("2.0.0", KITCHEN), v("1.0.0", LEGACY))
        services.update_to("hello")  # no reapproval: it asks for less
        record = self.record()
        self.assertEqual((record.version, record.ha_held), ("2.0.0", [LEGACY]))
        self.assertNotIn(KITCHEN, record.granted_permissions)  # waits for the admin's check
        self.assertEqual(self.access(), [LEGACY])
        self.assertEqual(services.widened(record, v("2.0.0", KITCHEN)), {})

        services.save_ha_access("hello", by="stefan")
        record = self.record()
        self.assertEqual((record.ha_held, self.access()), ([], [KITCHEN]))
        self.assertIn(KITCHEN, record.granted_permissions)
        row = AuditEntry.objects.filter(op="ha.access_saved").latest("pk")
        self.assertEqual(json.loads(row.detail), {"granted": [KITCHEN], "dropped": [LEGACY], "by": "stefan"})

    def test_a_rollback_after_save_has_no_home_assistant_writes(self):
        self.publish(v("1.0.0", LEGACY))
        services.install("hello")
        self.publish(v("2.0.0", KITCHEN), v("1.0.0", LEGACY))
        services.update_to("hello")
        services.save_ha_access("hello")
        services.update_to("hello", "1.0.0")  # never needs approval, never brings it back
        record = self.record()
        self.assertEqual((record.version, record.ha_held), ("1.0.0", []))
        self.assertNotIn(LEGACY, record.granted_permissions)
        # 1.0.0's container presents its new token: that promotes, to nothing.
        self.assertEqual(self.light(token_for(record)).status_code, 403)
        self.assertIsNone(self.record().pending_access)
        self.assertEqual(self.access(), [])
        # rolling forward again: the scoped string is back but waits for Save
        services.update_to("hello", "2.0.0", approve=True)
        self.assertEqual(self.light(token_for(self.record())).status_code, 200)
        self.assertEqual(self.access(), [KITCHEN])

    def test_a_rollback_before_save_keeps_the_held_access(self):
        self.publish(v("1.0.0", LEGACY))
        services.install("hello")
        self.publish(v("2.0.0", KITCHEN), v("1.0.0", LEGACY))
        services.update_to("hello")
        services.update_to("hello", "1.0.0")
        self.assertEqual(self.access(), [LEGACY])

    def test_permissions_narrowed_on_manage_never_add_unlimited(self):
        self.publish(v("1.0.0", KITCHEN, LEGACY.replace("light", "switch")))
        services.install("hello")
        services.set_permissions("hello", ["alerts", KITCHEN, "ha.call:switch.turn_on"])
        self.assertIn("ha.call:switch.turn_on", self.access())  # held from the install (log mode)
        services.set_permissions("hello", ["alerts", KITCHEN])
        services.set_permissions("hello", ["alerts", KITCHEN, "ha.call:switch.turn_on"])
        self.assertNotIn("ha.call:switch.turn_on", self.access())  # dropped once, never re-granted

    # --- the swap fence ---------------------------------------------------------

    def test_access_moves_with_the_container_that_runs_it(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        old_token = token_for(self.record())
        self.assertEqual(self.light(old_token).status_code, 200)
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        record = services.update_to("hello", approve=True, wait=False)
        new_token = token_for(self.record())
        self.assertNotEqual(old_token, new_token)
        self.assertEqual(previous_token(self.record()), old_token)

        # mid-swap: the old container keeps the old access, the new has none yet
        self.assertEqual(self.light(old_token).status_code, 200)
        self.assertEqual(self.light(old_token, "light.hall").status_code, 403)
        resp = self.light(new_token, "light.hall")
        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertEqual(resp.json()["error"]["reason"], "not_ready")

        services.settle_ha_access(self.record(), supervisor.get_app("hello"))
        record = self.record()
        self.assertIsNone(record.pending_access)
        self.assertEqual(self.light(new_token, "light.hall").status_code, 200)
        self.assertEqual(self.light(new_token).status_code, 403)
        self.assertNotEqual(self.light(old_token).status_code, 200)  # retired

    def test_a_failed_update_puts_the_old_access_back(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        before = self.record().generation
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        self.sup.status = "failed"
        with self.assertRaises(services.InstallFailed):
            services.update_to("hello", approve=True)
        record = self.record()
        self.assertEqual((record.version, record.pending_access, record.generation), ("1.0.0", None, before))
        self.assertEqual(self.access(before), [KITCHEN])

    def test_a_pending_swap_the_supervisor_rolled_back_is_discarded(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        old = token_for(self.record())
        old_gen = self.record().generation
        services.update_to("hello", approve=True, wait=False)
        self.sup.apps["hello"]["version"] = "1.0.0"  # it came back up on the old version, old token
        self.sup.apps["hello"]["token"] = old
        services.settle_ha_access(self.record(), supervisor.get_app("hello"))
        record = self.record()
        self.assertIsNone(record.pending_access)
        self.assertNotIn(HALL, self.access())
        # The old access is bound to the token the old build runs (minted for it).
        self.assertEqual(record.ha_generation, old_gen)
        self.assertEqual(self.access(old_gen), [KITCHEN])

    def test_a_rollback_on_the_new_builds_token_stays_fenced(self):
        # A token identifies one build: the supervisor runs 1.0.0 with the token minted for 2.0.0's
        # build. Neither side's access is adopted for it (fail closed) until a token minted for the
        # build that runs is in use.
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        services.update_to("hello", approve=True, wait=False)
        new = token_for(self.record())
        self.sup.apps["hello"]["version"] = "1.0.0"  # it came back up on the old version, new token
        services.settle_ha_access(self.record(), supervisor.get_app("hello"))
        self.assertIsNotNone(self.record().pending_access)
        self.assertEqual(self.light(new).status_code, 403)
        self.assertEqual(self.light(new, "light.hall").status_code, 403)

    def test_a_fenced_app_stays_fenced_through_a_restart_and_recovers_on_its_next_update(self):
        # A restart (Settings -> Apps -> Restart, the supervisor's own restart, an on-demand start) runs
        # the same container token and mints nothing, so the fence stands; the hub's next update of the
        # app mints a generation for the build it runs (M2's _mint_for_build) and that one promotes.
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        self.publish(v("2.0.0", HALL), v("1.0.0", KITCHEN))
        record = services.update_to("hello", approve=True, wait=False)
        new = token_for(self.record())
        self.sup.apps["hello"]["version"] = "1.0.0"  # the supervisor's rollback, on the new token
        services.finish("hello", record.install_attempt, timeout=1, lease_token=record.lease_token)
        services.settle_ha_access(self.record(), supervisor.get_app("hello"))
        fenced = self.record()
        self.assertIsNotNone(fenced.pending_access)

        supervisor.restart("hello")
        services.settle_ha_access(self.record(), supervisor.get_app("hello"))
        services.settle_pending_access()
        after = self.record()
        self.assertEqual((after.generation, after.pending_access), (fenced.generation, fenced.pending_access))
        self.assertEqual(self.light(new).status_code, 403)
        # A token change can't start while one is pending (rotate refuses): the update is the way back.
        with self.assertRaises(services.TokenChangePending):
            services.rotate_token("hello")

        services.update_to("hello", "1.0.0", approve=True)  # the version that runs
        record = self.record()
        self.assertNotEqual(record.generation, fenced.generation)
        self.assertTrue(tokens.minted_for(record, record.generation, version("1.0.0")["image"]))
        self.assertEqual(self.light(token_for(record)).status_code, 200)
        record = self.record()
        self.assertIsNone(record.pending_access)
        self.assertEqual(record.ha_generation, record.generation)

    def test_an_unrelated_update_needs_no_fence(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        gen = self.record().generation
        self.publish(v("1.1.0", KITCHEN), v("1.0.0", KITCHEN))
        with mock.patch.object(tokens, "next_generation", wraps=tokens.next_generation) as draw:
            services.update_to("hello")
        record = self.record()
        # The new build's one mint (M2), and no HA fence: its own first call confirms the token, and
        # the access follows it in the same write.
        self.assertEqual((draw.call_count, record.pending_access), (1, None))
        self.assertNotEqual(record.generation, gen)
        self.assertEqual(self.light(token_for(record)).status_code, 200)
        self.assertEqual(self.record().ha_generation in (None, record.generation), True)

    # --- once the hub stops accepting unlimited versions -----------------------

    def test_legacy_versions_are_neither_offered_nor_installed(self):
        self.publish(v("1.0.0", KITCHEN))
        services.install("hello")
        ha_policy.set_legacy_accept(False)
        self.publish(v("2.0.0", LEGACY), v("1.0.0", KITCHEN))
        self.assertIsNone(services.update_available(self.record()))
        with self.assertRaisesMessage(services.UnlimitedRefused, "Hello stays on v1.0.0"):
            services.update_to("hello", "2.0.0", approve=True)
        self.assertEqual(self.record().version, "1.0.0")

    # --- seeds ------------------------------------------------------------------

    def test_seeds_pick_only_what_exists_and_wait_for_save(self):
        with mock.patch.dict(ha_policy.SEEDS_BY_SITE, {ha_policy.site(): {"hello": {"pick:light.*": ("light.kitchen", "light.gone")}}}):
            self.publish(v("1.0.0", PICK))
            services.install("hello")
        record = self.record()
        # Proposed, not picked: nothing is authorized until Save.
        self.assertFalse(HaTargetPick.objects.filter(install=record).exists())
        st = HaPickState.objects.get(install=record)
        self.assertEqual((st.proposed, st.missing, st.confirmed_at), (["light.kitchen"], ["light.gone"], None))
        self.assertEqual(self.light(token_for(record)).status_code, 403)
        services.save_ha_access("hello", by="stefan")
        self.assertEqual(list(HaTargetPick.objects.filter(install=record).values_list("target", flat=True)),
                         ["light.kitchen"])
        self.assertEqual(self.light(token_for(record)).status_code, 200)

    def test_no_seeds_while_home_assistant_cant_be_read(self):
        self.ha.states.clear()
        with mock.patch.dict(ha_policy.SEEDS_BY_SITE, {ha_policy.site(): {"hello": {"pick:light.*": ("light.kitchen",)}}}):
            self.publish(v("1.0.0", PICK))
            services.install("hello")
            self.assertFalse(HaPickState.objects.exists())
            self.ha.add("light.kitchen")
            self.publish(v("1.0.1", PICK), v("1.0.0", PICK))
            services.update_to("hello")
        self.assertEqual(HaPickState.objects.get().proposed, ["light.kitchen"])
        self.assertFalse(HaTargetPick.objects.exists())


class CliTests(TestCase):
    def test_bad_grants_are_refused(self):
        for bad in ("ha.call:light.turn_on@*", "ha.call:light.turn_on@pick:scene.*", "ha.call:shell.run@none"):
            with self.subTest(bad), self.assertRaises(CommandError):
                call_command("broker_app", "hello", "--grant", bad, stdout=io.StringIO())
        self.assertFalse(AppInstall.objects.exists())

    def test_the_cli_never_grants_unlimited_access_anew(self):
        call_command("broker_app", "hello", "--request", KITCHEN, "--grant-requested", stdout=io.StringIO())
        call_command("broker_app", "hello", "--request", LEGACY, "--grant", LEGACY, stdout=io.StringIO())
        self.assertEqual(ha_policy.current_grants(AppInstall.objects.get()), [])
