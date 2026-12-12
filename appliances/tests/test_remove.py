from unittest import mock
import threading

from django.contrib.auth import get_user_model
from django.db import OperationalError
from django.db.models import ProtectedError
from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from appliance_history import store
from appliance_history.models import Obs, Series
from appliances import bindings, remove, worker
from appliances.models import Appliance, Mapping
from broker import services
from broker.models import AppInstall
from hub_settings import vault

from .base import appliance, approved_mapping, connector_install

T0 = 1_764_000_000
# The supervisor's explicit "I don't know this app" (hub M2): the only 404 that confirms it is gone.
GONE_BODY = {"error": "app_not_found", "app": "econet", "detail": "unknown app econet"}
# 404s that confirm nothing: a route an older supervisor doesn't have, another app, no body at all.
UNRELATED_404 = ({"detail": "Not Found"}, {"error": "app_not_found", "app": "other"}, None,
                 {"detail": "unknown app econet"})
# The supervisor has no record of the app but Docker still has a container of it (a lost or corrupt
# state file), or Docker can't be asked: not gone.
STATE_UNKNOWN = {"error": "app_state_unknown", "app": "econet",
                 "detail": "econet: it has no record here but Docker has a container of it"}


class RemoveTests(TestCase):
    """An appliance belongs to the hub: it goes only when an admin removes it, or picks Remove at uninstall."""
    databases = {"default", "history"}

    def setUp(self):
        vault.set_provider(vault.StaticKeyProvider(("k1", vault.new_key())))
        self.addCleanup(vault.set_provider, None)
        patcher = mock.patch("appliances.worker.nudge")
        patcher.start()
        self.addCleanup(patcher.stop)
        store.reset()
        store._state.started = True
        self.addCleanup(store.reset)
        self.install = connector_install()
        self.heater = appliance(self.install)
        self.secret = worker.secret_name("heater")
        vault.set_secret(worker.VAULT_OWNER, self.secret, "key")
        approved_mapping(self.heater, esphome_key_secret=self.secret)
        store.ingest("heater", {"temp": 50.0}, T0, "esphome")
        store.flush(force=True)

    def gone(self):
        self.assertFalse(Appliance.objects.exists())
        self.assertFalse(Mapping.objects.exists())
        self.assertFalse(Series.objects.exists())
        self.assertFalse(Obs.objects.exists())
        self.assertNotIn(self.secret, vault.names(worker.VAULT_OWNER))

    def kept(self):
        self.assertTrue(Appliance.objects.exists())
        self.assertTrue(Series.objects.exists())
        self.assertTrue(AppInstall.objects.exists())

    def test_deleting_an_install_row_never_takes_its_appliances(self):
        with self.assertRaises(ProtectedError):
            self.install.delete()
        self.kept()

    def test_uninstalling_the_connector_keeps_its_appliances_with_no_connector(self):
        result = services.uninstall(self.install.app_id)
        self.assertFalse(AppInstall.objects.exists())
        self.assertEqual(result["appliances"]["kept"], ["heater"])
        self.assertTrue(Appliance.objects.exists())
        self.assertTrue(Mapping.objects.exists())
        self.assertTrue(Series.objects.exists())
        self.assertIsNone(bindings.active(Appliance.objects.get()))

    def test_uninstall_with_remove_deletes_its_appliances_and_their_history(self):
        result = services.uninstall(self.install.app_id, appliances=services.REMOVE)
        self.assertFalse(AppInstall.objects.exists())
        self.assertEqual(result["appliances"]["removed"], ["heater"])
        self.gone()

    def test_uninstall_with_remove_is_refused_whole_when_history_doesnt_answer(self):
        with mock.patch.object(store, "ping", side_effect=OperationalError("down")):
            with self.assertRaises(services.HistoryDown):
                services.uninstall(self.install.app_id, appliances=services.REMOVE)
        self.kept()
        self.assertIsNotNone(bindings.active(self.heater))
        self.assertIsNone(Appliance.objects.get().remove_requested_at)

    def test_uninstall_with_remove_finishes_later_when_history_fails_partway(self):
        with mock.patch.object(store, "forget", side_effect=OperationalError("down")):
            result = services.uninstall(self.install.app_id, appliances=services.REMOVE)
        self.assertEqual(result["appliances"]["still_removing"], ["heater"])
        self.assertFalse(AppInstall.objects.exists())
        self.assertIsNotNone(Appliance.objects.get().remove_requested_at)
        self.assertTrue(Series.objects.exists())  # nothing irreversible happened yet
        remove.finish_pending(force=True)
        self.gone()

    def test_remove_on_the_connectors_page_deletes_history_too(self):
        staff = get_user_model().objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(staff)
        response = self.client.post(reverse("appliances_delete", args=["heater"]), {"pk": self.heater.pk})
        self.assertRedirects(response, reverse("appliances_connectors") + "?done=removed",
                             fetch_redirect_response=False)
        self.gone()
        # The banner names it.
        page = self.client.get(response.url)
        self.assertContains(page, f"{self.heater.name} removed.")
        self.assertNotContains(page, "> Removed.")
        # Shown once: the note came from the session, not the URL.
        self.assertNotContains(self.client.get(response.url), f"{self.heater.name} removed.")

    def test_remove_keeps_everything_when_history_cant_be_cleared(self):
        staff = get_user_model().objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(staff)
        with mock.patch.object(store, "ping", side_effect=OperationalError("down")):
            response = self.client.post(reverse("appliances_delete", args=["heater"]), {"pk": self.heater.pk})
        self.assertRedirects(response, reverse("appliances_connectors") + "?remove_failed=1",
                             fetch_redirect_response=False)
        self.kept()
        self.assertIsNone(Appliance.objects.get().remove_requested_at)
        self.assertIsNotNone(bindings.active(self.heater))
        self.assertIn(self.secret, vault.names(worker.VAULT_OWNER))

    def test_remove_that_fails_after_marking_shows_being_removed_and_finishes_later(self):
        staff = get_user_model().objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(staff)
        with mock.patch.object(store, "forget", side_effect=OperationalError("down")):
            response = self.client.post(reverse("appliances_delete", args=["heater"]), {"pk": self.heater.pk})
        self.assertRedirects(response, reverse("appliances_connectors"), fetch_redirect_response=False)
        self.assertIsNotNone(Appliance.objects.get().remove_requested_at)
        self.assertIsNone(bindings.active(self.heater))
        self.assertTrue(Series.objects.exists())
        self.assertContains(self.client.get(reverse("appliances_connectors")), "Still being removed")
        remove.finish_pending(force=True)
        self.gone()


class ConcurrentRemoveTests(TransactionTestCase):
    """Removal across processes: identified by the appliance's pk, the key reserved until its row is
    gone, finishers racing remove it once."""

    databases = {"default", "history"}

    def setUp(self):
        vault.set_provider(vault.StaticKeyProvider(("k1", vault.new_key())))
        self.addCleanup(vault.set_provider, None)
        patcher = mock.patch("appliances.worker.nudge")
        patcher.start()
        self.addCleanup(patcher.stop)
        store.reset()
        store._state.started = True
        self.addCleanup(store.reset)
        self.install = connector_install()
        self.heater = appliance(self.install)
        approved_mapping(self.heater)
        store.ingest("heater", {"temp": 50.0}, T0, "esphome", appliance_pk=self.heater.pk)
        store.flush(force=True)

    def test_concurrent_finishers_remove_it_once(self):
        remove.mark(self.heater)
        start, results, errors = threading.Barrier(3), [], []

        def finisher():
            try:
                start.wait(10)
                results.append(remove.finish(self.heater.pk, "heater"))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                close_old_connections()

        threads = [threading.Thread(target=finisher) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), [False, False, True])
        self.assertFalse(Appliance.objects.exists())
        self.assertFalse(Series.objects.exists())

    def test_the_key_stays_taken_until_the_row_is_gone(self):
        remove.mark(self.heater)
        with self.assertRaises(bindings.KeyTaken):
            bindings.check_key("heater")
        with self.assertRaises(bindings.KeyTaken):
            bindings.create_appliance("heater", self.install, "water_heater/1", "Another")

    def test_a_key_reused_at_once_keeps_the_new_appliances_history_only(self):
        remove.remove(self.heater)
        new = appliance(self.install)
        store.ingest("heater", {"temp": 40.0}, T0 + 60, "esphome", appliance_pk=new.pk)
        # A finisher in another process still holds the old pk: it removes nothing of the new one.
        self.assertFalse(remove.finish(self.heater.pk, "heater"))
        self.assertEqual(remove.finish_pending(force=True), ([], []))
        store.flush(force=True)
        self.assertEqual(list(Obs.objects.values_list("num", flat=True)), [40.0])
        self.assertTrue(Appliance.objects.filter(pk=new.pk).exists())

    def test_a_retry_from_an_old_page_does_not_touch_a_new_appliance_with_the_key(self):
        remove.remove(self.heater)
        appliance(self.install)
        staff = get_user_model().objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(staff)
        response = self.client.post(reverse("appliances_delete_retry", args=["heater"]), {"pk": self.heater.pk})
        self.assertEqual(response.status_code, 302)
        self.assertIsNone(Appliance.objects.get().remove_requested_at)

    # -- the forms name the appliance they were rendered for, not a reusable key ----------------------

    def staff(self):
        user = get_user_model().objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(user)

    def test_a_stale_remove_page_never_deletes_a_replacement_with_the_key(self):
        remove.remove(self.heater)
        new = appliance(self.install)
        store.ingest("heater", {"temp": 40.0}, T0 + 60, "esphome", appliance_pk=new.pk)
        store.flush(force=True)
        self.staff()
        response = self.client.post(reverse("appliances_delete", args=["heater"]), {"pk": self.heater.pk})
        self.assertRedirects(response, reverse("appliances_connectors"), fetch_redirect_response=False)
        new.refresh_from_db()
        self.assertIsNone(new.remove_requested_at)
        self.assertIsNotNone(bindings.active(new))
        self.assertEqual(list(Obs.objects.values_list("num", flat=True)), [40.0])

    def test_a_remove_without_the_appliance_identity_does_nothing(self):
        self.staff()
        for data in ({}, {"pk": ""}, {"pk": "x"}, {"pk": self.heater.pk + 1000}):
            self.client.post(reverse("appliances_delete", args=["heater"]), data)
        self.heater.refresh_from_db()
        self.assertIsNone(self.heater.remove_requested_at)
        self.assertTrue(Series.objects.exists())

    def test_a_stale_retry_never_finishes_a_replacement_that_is_itself_being_removed(self):
        remove.remove(self.heater)
        new = appliance(self.install)
        store.ingest("heater", {"temp": 40.0}, T0 + 60, "esphome", appliance_pk=new.pk)
        store.flush(force=True)
        with mock.patch.object(store, "forget", side_effect=OperationalError("down")):
            with self.assertRaises(remove.NotRemoved):
                remove.remove(new)
        self.staff()
        self.client.post(reverse("appliances_delete_retry", args=["heater"]), {"pk": self.heater.pk})
        self.client.post(reverse("appliances_delete", args=["heater"]), {"pk": self.heater.pk})
        self.assertTrue(Appliance.objects.filter(pk=new.pk).exists(), "the old page acted on the new one")
        self.assertTrue(Obs.objects.exists())
        # Its own page (its pk) finishes it.
        self.client.post(reverse("appliances_delete_retry", args=["heater"]), {"pk": new.pk})
        self.assertFalse(Appliance.objects.exists())
        self.assertFalse(Obs.objects.exists())

    def test_the_partial_note_names_only_the_appliance_it_was_for(self):
        remove.remove(self.heater)
        new = appliance(self.install)
        remove.mark(new)
        self.staff()
        page = self.client.get(reverse("appliances_connectors") + f"?partial=1&key=heater&id={self.heater.pk}")
        self.assertNotContains(page, "history is deleted")
        page = self.client.get(reverse("appliances_connectors") + f"?partial=1&key=heater&id={new.pk}")
        self.assertContains(page, "history is deleted")

    def test_a_history_writer_waits_for_the_removal_then_writes_nothing(self):
        """The exclusive fence: a flush in another process that starts while history is being deleted
        writes nothing for the removed appliance."""
        from django.db import connections

        remove.mark(self.heater)
        in_forget, release, wrote = threading.Event(), threading.Event(), []
        real_fence = store._fence

        def slow_fence(keys, shared=True):
            real_fence(keys, shared)
            if not shared:
                in_forget.set()
                release.wait(10)

        def remover():
            try:
                with mock.patch.object(store, "_fence", slow_fence):
                    remove.finish(self.heater.pk, "heater")
            finally:
                connections.close_all()

        def flusher():
            # Another process's writer: its own connection, no shared in-memory state, only the fence.
            try:
                in_forget.wait(10)
                still = lambda: store.owners(["heater"]).get("heater") == self.heater.pk  # noqa: E731
                wrote.append(store.fenced("heater", still, lambda: store.ingest_event(
                    "heater", "late", T0, {}, "esphome", appliance_pk=self.heater.pk)))
            finally:
                connections.close_all()

        threads = [threading.Thread(target=remover), threading.Thread(target=flusher)]
        for t in threads:
            t.start()
        self.assertTrue(in_forget.wait(10))
        threads[1].join(1)
        self.assertTrue(threads[1].is_alive(), "the flush waits for the removal's fence")
        release.set()
        for t in threads:
            t.join(20)
        self.assertEqual(wrote, [False], "after the removal the writer sees it and writes nothing")
        self.assertFalse(Series.objects.exists())
        self.assertFalse(Obs.objects.exists())

    # -- one lock order with the flusher; the key reserved until the purge committed ----------------

    def test_a_flush_and_a_remove_in_one_process_take_the_locks_in_one_order(self):
        """The flusher holds the process's flush lock, then the key's fence; a Remove in another thread
        of the same process takes them in that order too, so neither waits for the other forever."""
        store.ingest("heater", {"temp": 51.0}, T0 + 60, "esphome", appliance_pk=self.heater.pk)
        in_flush, release, done, errors = threading.Event(), threading.Event(), [], []
        real_fence = store._fence

        def slow_fence(keys, shared=True):
            real_fence(keys, shared)
            if shared and not in_flush.is_set():
                in_flush.set()
                release.wait(10)

        def flusher():
            try:
                done.append(("flush", store.flush(force=True)))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                close_old_connections()

        def remover():
            try:
                in_flush.wait(10)
                remove.remove(self.heater)
                done.append(("remove", True))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                close_old_connections()

        with mock.patch.object(store, "_fence", slow_fence):
            threads = [threading.Thread(target=flusher), threading.Thread(target=remover)]
            for t in threads:
                t.start()
            self.assertTrue(in_flush.wait(10))
            threads[1].join(1)  # the Remove waits for the flush (flush lock first), not the other way round
            release.set()
            for t in threads:
                t.join(20)
        self.assertFalse(any(t.is_alive() for t in threads), "deadlock: flush lock vs fence")
        self.assertEqual(errors, [])
        self.assertEqual([d[0] for d in done], ["flush", "remove"])
        self.assertFalse(Appliance.objects.exists())
        self.assertFalse(Series.objects.exists())
        self.assertFalse(Obs.objects.exists(), "the flushed row went with the rest of its history")

    def _late_finisher(self, in_fence_check=True):
        """Finisher 2 read the key and paused before the purge; meanwhile finisher 1 removed the
        appliance and a replacement took the key and wrote history (one row flushed, one buffered).
        Then finisher 2 goes on. Returns (finisher 2's result, the replacement)."""
        remove.mark(self.heater)
        real_forget = store.forget
        state = {}

        def paused(key, still=None, appliance_pk=None):
            if not state:
                state["paused"] = True
                self.assertTrue(remove.finish(self.heater.pk, "heater"))  # finisher 1
                new = appliance(self.install)
                store.ingest("heater", {"temp": 40.0}, T0 + 60, "esphome", appliance_pk=new.pk)
                store.flush(force=True)
                store.ingest("heater", {"temp": 41.0}, T0 + 120, "esphome", appliance_pk=new.pk)
                state["new"] = new
            if not in_fence_check:  # the negative control: the purge as it was, by key alone
                return real_forget(key)
            return real_forget(key, still=still, appliance_pk=appliance_pk)

        with mock.patch.object(store, "forget", paused):
            result = remove.finish(self.heater.pk, "heater")  # finisher 2
        store.flush(force=True)
        return result, state["new"]

    def test_a_late_finisher_never_purges_a_replacements_history(self):
        result, new = self._late_finisher()
        self.assertFalse(result)
        self.assertTrue(Appliance.objects.filter(pk=new.pk, remove_requested_at__isnull=True).exists())
        self.assertEqual(sorted(Obs.objects.values_list("num", flat=True)), [40.0, 41.0],
                         "the replacement's flushed and buffered history both survive")

    def test_negative_control_without_the_in_fence_check_the_replacement_loses_history(self):
        """What the check prevents: the same interleaving, purging by key alone, deletes the
        replacement's history. If this ever passes without the bug, the test above proves nothing."""
        _result, new = self._late_finisher(in_fence_check=False)
        self.assertTrue(Appliance.objects.filter(pk=new.pk).exists())
        self.assertEqual(list(Obs.objects.values_list("num", flat=True)), [],
                         "purging by key alone took the replacement's history")

    def test_the_purge_skips_a_removal_whose_generation_changed(self):
        """The check names the removal (pk and confirmation time), not just the row: the same row
        confirmed again is another generation, and an old finisher's purge is skipped."""
        from django.utils import timezone

        remove.mark(self.heater)
        a = Appliance.objects.get(pk=self.heater.pk)
        real_forget = store.forget

        def regenerated(key, still=None, appliance_pk=None):
            Appliance.objects.filter(pk=a.pk).update(remove_confirmed_at=timezone.now())
            return real_forget(key, still=still, appliance_pk=appliance_pk)

        with mock.patch.object(store, "forget", regenerated):
            self.assertFalse(remove.finish(self.heater.pk, "heater"))
        self.assertTrue(Obs.objects.exists())
        self.assertTrue(remove.finish(self.heater.pk, "heater"))  # its own finisher, current generation
        self.assertFalse(Obs.objects.exists())

    def test_forget_refuses_to_run_inside_another_history_transaction(self):
        from django.db import transaction

        with transaction.atomic(using="history"):
            with self.assertRaises(RuntimeError):
                store.forget("heater")
        self.assertTrue(Series.objects.exists())

    def test_a_purge_that_fails_to_commit_keeps_the_key_reserved_and_a_retry_finishes(self):
        from django.db import connections

        remove.mark(self.heater)
        real_commit = connections["history"].commit
        failed = []

        def failing_commit(*a, **kw):
            if not failed:
                failed.append(True)
                raise OperationalError("could not commit")
            return real_commit(*a, **kw)

        with mock.patch.object(connections["history"], "commit", side_effect=failing_commit):
            with self.assertRaises(remove.NotRemoved) as caught:
                remove.finish(self.heater.pk, "heater")
        self.assertEqual(caught.exception.step, remove.HISTORY_FAILED)
        self.assertTrue(failed, "the history commit was attempted")
        self.assertTrue(Appliance.objects.filter(pk=self.heater.pk).exists())
        self.assertTrue(Series.objects.exists(), "nothing was purged: the transaction rolled back")
        with self.assertRaises(bindings.KeyTaken):
            bindings.check_key("heater")
        with self.assertRaises(bindings.KeyTaken):
            bindings.create_appliance("heater", self.install, "water_heater/1", "Another")
        self.assertTrue(remove.finish(self.heater.pk, "heater"))
        self.assertFalse(Appliance.objects.exists())
        self.assertFalse(Series.objects.exists())
        bindings.check_key("heater")  # free now


class UninstallOutcomeTests(TransactionTestCase):
    """An uninstall's "Remove them and their history": the targets are prepared (fenced, silent) first,
    but history is deleted only once the supervisor confirmed the app is gone. A refusal keeps them
    (with no connector); an unknown outcome leaves them prepared for the worker to decide."""

    databases = {"default", "history"}

    def setUp(self):
        from broker import supervisor

        vault.set_provider(vault.StaticKeyProvider(("k1", vault.new_key())))
        self.addCleanup(vault.set_provider, None)
        patcher = mock.patch("appliances.worker.nudge")
        patcher.start()
        self.addCleanup(patcher.stop)
        store.reset()
        store._state.started = True
        self.addCleanup(store.reset)
        self.install = connector_install()
        self.heater = appliance(self.install)
        approved_mapping(self.heater)
        store.ingest("heater", {"temp": 50.0}, T0, "esphome", appliance_pk=self.heater.pk)
        store.flush(force=True)
        AppInstall.objects.filter(pk=self.install.pk).update(runtime=AppInstall.CONTAINER)
        self.sup = supervisor
        self.deletes, self.gets = [], []
        self.delete_effects, self.get_effects = [], []
        for name, fn in (("delete_app", self._delete), ("get_app", self._get), ("enabled", lambda: True)):
            patcher = mock.patch.object(supervisor, name, side_effect=fn)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _delete(self, app_id, purge_data=False):
        self.deletes.append(app_id)
        effect = self.delete_effects.pop(0) if self.delete_effects else None
        if callable(effect):
            effect = effect()
        if isinstance(effect, Exception):
            raise effect
        return {"deleted": True, "purged_data": purge_data}

    def _get(self, app_id):
        self.gets.append(app_id)
        effect = self.get_effects.pop(0) if self.get_effects else {"id": app_id, "status": "running"}
        if isinstance(effect, Exception):
            raise effect
        return effect

    def reconnect(self):
        from django.utils import timezone

        bindings._new_binding(Appliance.objects.get(pk=self.heater.pk), AppInstall.objects.get(),
                              bindings.Binding.ADMIN, None, timezone.now())
    def kept_with_no_connector(self):
        a = Appliance.objects.get(pk=self.heater.pk)
        self.assertIsNone(a.remove_requested_at)
        self.assertIsNone(a.remove_confirmed_at)
        self.assertIsNone(bindings.active(a))
        self.assertTrue(Series.objects.exists())
        self.assertTrue(Obs.objects.exists())

    def gone(self):
        self.assertFalse(Appliance.objects.exists())
        self.assertFalse(Series.objects.exists())
        self.assertFalse(AppInstall.objects.exists())

    def uninstall(self):
        return services.uninstall("econet", appliances=services.REMOVE)

    def housekeeping(self):
        with mock.patch("django.db.close_old_connections"):
            remove.resolve_prepared()
            remove.finish_pending(force=True)

    def test_the_supervisor_deleting_it_removes_them(self):
        result = self.uninstall()
        self.assertEqual(result["appliances"]["removed"], ["heater"])
        self.gone()

    def test_a_definite_refusal_keeps_them_and_their_history(self):
        self.delete_effects = [self.sup.Conflict("busy", status=409, body={"kind": "installing"})]
        with self.assertRaises(services.UninstallFailed) as caught:
            self.uninstall()
        self.assertEqual((caught.exception.appliances, caught.exception.waiting), (["heater"], False))
        self.kept_with_no_connector()
        self.assertTrue(AppInstall.objects.exists())
        self.housekeeping()
        self.kept_with_no_connector()

    def test_not_sent_keeps_them(self):
        self.delete_effects = [self.sup.NotSent("refused")]
        with self.assertRaises(services.UninstallFailed):
            self.uninstall()
        self.kept_with_no_connector()

    def test_a_lost_answer_with_the_app_gone_finishes_the_uninstall(self):
        self.delete_effects = [self.sup.SupervisorNoReply("timeout"), self.sup.NotFound("gone", 404, GONE_BODY)]
        self.get_effects = [self.sup.NotFound("gone", 404, GONE_BODY)]
        result = self.uninstall()
        self.assertEqual(result["appliances"]["removed"], ["heater"])
        self.gone()

    def test_a_lost_answer_with_the_app_still_there_keeps_them(self):
        self.delete_effects = [self.sup.SupervisorNoReply("timeout")]
        with self.assertRaises(services.UninstallFailed) as caught:
            self.uninstall()
        self.assertFalse(caught.exception.waiting)
        self.kept_with_no_connector()

    def test_no_answer_at_all_leaves_them_prepared_until_the_supervisor_says(self):
        self.delete_effects = [self.sup.SupervisorNoReply("timeout")]
        # Asked once to settle it, once more when the lease is left (busy: it stays held to go stale).
        self.get_effects = [self.sup.SupervisorNoReply("still no answer"), self.sup.SupervisorNoReply("no")]
        with self.assertRaises(services.UninstallFailed) as caught:
            self.uninstall()
        self.assertTrue(caught.exception.waiting)
        a = Appliance.objects.get(pk=self.heater.pk)
        self.assertIsNotNone(a.remove_requested_at)
        self.assertIsNone(a.remove_confirmed_at)
        self.housekeeping()  # the uninstall's lease is still held: skipped
        self.assertTrue(Obs.objects.exists())
        from broker.models import AppLease

        AppLease.objects.all().delete()  # the lease went stale and the supervisor is idle: taken over
        self.get_effects = [self.sup.SupervisorNoReply("no")]
        self.housekeeping()  # the supervisor still doesn't answer: nothing is decided, nothing deleted
        self.assertTrue(Obs.objects.exists())
        self.assertIsNone(Appliance.objects.get(pk=self.heater.pk).remove_confirmed_at)
        self.get_effects = [self.sup.NotFound("gone", 404, GONE_BODY)]
        self.housekeeping()  # now it says the app is gone
        self.assertFalse(Appliance.objects.exists())
        self.assertFalse(Series.objects.exists())

    def test_housekeeping_during_the_request_deletes_nothing(self):
        from django.db import connections

        seen, errors = [], []

        def during():
            def other_process():
                try:
                    remove.resolve_prepared()
                    remove.finish_pending(force=True)
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)
                finally:
                    connections.close_all()

            t = threading.Thread(target=other_process)
            t.start()
            t.join(3)  # it may wait for the uninstall's locks: it must not delete anything meanwhile
            seen.append((Series.objects.exists(), Appliance.objects.filter(pk=self.heater.pk).exists()))
            self.addCleanup(t.join, 20)
            return None

        self.delete_effects = [during]
        self.uninstall()
        self.assertEqual(seen, [(True, True)])
        self.assertEqual(errors, [])
        self.gone()

    # -- only the app manager saying the app is gone lets history go ---------------------------------

    def prepared_and_left(self, purge=False):
        """An uninstall whose outcome nobody learned: the removal prepared, the install row still there,
        its lease gone stale."""
        from broker.models import AppLease

        self.delete_effects = [self.sup.SupervisorNoReply("timeout")]
        self.get_effects = [self.sup.SupervisorNoReply("no"), self.sup.SupervisorNoReply("no")]
        with self.assertRaises(services.UninstallFailed):
            services.uninstall("econet", purge=purge, appliances=services.REMOVE)
        AppLease.objects.all().delete()
        a = Appliance.objects.get(pk=self.heater.pk)
        self.assertIsNotNone(a.remove_requested_at)
        self.assertIsNone(a.remove_confirmed_at)

    def test_no_app_manager_on_delete_is_not_a_confirmation(self):
        self.delete_effects = [self.sup.SupervisorDisabled("not configured")]
        with self.assertRaises(services.UninstallFailed) as caught:
            self.uninstall()
        self.assertFalse(caught.exception.waiting)
        self.kept_with_no_connector()
        self.assertTrue(AppInstall.objects.exists(), "the container may still run: its record stays")
        self.housekeeping()
        self.kept_with_no_connector()

    def test_no_app_manager_in_housekeeping_is_not_a_confirmation(self):
        self.prepared_and_left()
        self.get_effects = [self.sup.SupervisorDisabled("not configured")]
        self.housekeeping()
        self.kept_with_no_connector()

    # -- a waiting uninstall finished by housekeeping keeps the admin's purge choice -----------------

    def hub_data(self):
        from hub_settings.models import AppSecret, AppSetting, AppState

        return [m.objects.filter(app_id="econet").count() for m in (AppSetting, AppState, AppSecret)]

    def seed_hub_data(self):
        from hub_settings.models import AppSecret, AppSetting, AppState

        AppSetting.objects.create(app_id="econet", key="k", value=1)
        AppState.objects.create(app_id="econet", key="k", value={"n": 1})
        AppSecret.objects.create(app_id="econet", name="password", key_id="k1", nonce=b"n", ciphertext=b"c")

    def purged_then_resolved(self, report_first):
        from egress import jobs as egress_jobs

        self.seed_hub_data()
        self.prepared_and_left(purge=True)
        self.assertEqual(self.hub_data(), [1, 1, 1], "nothing is purged while the outcome is unknown")
        self.get_effects = [self.sup.NotFound("gone", 404, GONE_BODY)] * 3
        if report_first:  # the connection report's waker confirms the purge before housekeeping runs
            self.assertEqual(egress_jobs.settle_requests(), 1)
        self.housekeeping()
        self.gone()
        self.assertEqual(self.hub_data(), [0, 0, 0])

    def test_a_purged_uninstall_finished_later_still_purges(self):
        self.purged_then_resolved(report_first=False)

    def test_a_purged_uninstall_finished_later_still_purges_after_the_report_settles(self):
        self.purged_then_resolved(report_first=True)

    def test_an_unpurged_uninstall_finished_later_keeps_hub_data(self):
        self.seed_hub_data()
        self.prepared_and_left(purge=False)
        self.get_effects = [self.sup.NotFound("gone", 404, GONE_BODY)]
        self.housekeeping()
        self.gone()
        self.assertEqual(self.hub_data(), [1, 1, 1])

    def test_a_withdrawn_purge_isnt_applied_to_a_later_unpurged_uninstall(self):
        from egress import jobs as egress_jobs

        self.seed_hub_data()
        # A confirmed purge from before (its cutoff stays), then a purged attempt refused: withdrawn.
        egress_jobs.purge_app("econet")
        self.delete_effects = [self.sup.Conflict("busy", status=409, body={"kind": "installing"})]
        with self.assertRaises(services.UninstallFailed):
            services.uninstall("econet", purge=True, appliances=services.REMOVE)
        self.reconnect()
        self.prepared_and_left(purge=False)
        self.get_effects = [self.sup.NotFound("gone", 404, GONE_BODY)]
        self.housekeeping()
        self.gone()
        self.assertEqual(self.hub_data(), [1, 1, 1])

    def test_a_purge_attempt_that_left_the_app_doesnt_carry_over_to_a_later_unpurged_one(self):
        from broker.models import AppLease

        self.seed_hub_data()
        # Purged: no answer, then the app manager says it still has the app (kept, not waiting).
        self.delete_effects = [self.sup.SupervisorNoReply("timeout")]
        self.get_effects = [{"id": "econet", "status": "running"}]
        with self.assertRaises(services.UninstallFailed) as caught:
            services.uninstall("econet", purge=True, appliances=services.REMOVE)
        self.assertFalse(caught.exception.waiting)
        AppLease.objects.all().delete()
        self.reconnect()
        self.prepared_and_left(purge=False)  # not purged this time: no answer, waiting
        self.get_effects = [self.sup.NotFound("gone", 404, GONE_BODY)] * 3
        self.report_tick()
        self.housekeeping()
        self.gone()
        self.assertEqual(self.hub_data(), [1, 1, 1])

    def report_tick(self):
        from egress import jobs as egress_jobs

        egress_jobs.settle_requests()

    def deferred_purge(self, appliances):
        """A purged uninstall with no answer and nothing prepared to wait on: the connection report's
        waker finishes it once the app manager says the app is gone."""
        from broker.models import AppLease
        from egress.models import EgressPurge

        self.seed_hub_data()
        self.delete_effects = [self.sup.SupervisorNoReply("timeout")]
        with self.assertRaises((services.UninstallFailed, self.sup.SupervisorError)):
            services.uninstall("econet", purge=True, appliances=appliances)
        AppLease.objects.all().delete()
        self.assertTrue(AppInstall.objects.exists())
        self.assertEqual(self.hub_data(), [1, 1, 1])
        self.get_effects = [{"id": "econet", "status": "running"}]
        self.report_tick()  # it still has the app: nothing happens
        self.assertTrue(AppInstall.objects.exists())
        self.assertEqual(self.hub_data(), [1, 1, 1])
        self.get_effects = [self.sup.NotFound("gone", 404, GONE_BODY)] * 2
        self.report_tick()
        self.assertFalse(AppInstall.objects.exists())
        self.assertEqual(self.hub_data(), [0, 0, 0])
        self.assertIsNotNone(EgressPurge.objects.get(app_id="econet").purged_at)

    def test_a_refused_attempt_leaves_an_earlier_purge_owed(self):
        from broker.models import AppLease

        self.seed_hub_data()
        self.delete_effects = [self.sup.SupervisorNoReply("timeout")]
        with self.assertRaises((services.UninstallFailed, self.sup.SupervisorError)):
            services.uninstall("econet", purge=True, appliances=services.KEEP)
        AppLease.objects.all().delete()

        def refuse(record):
            raise services.ServiceError("not now")

        for why in ({"expect": "stale"}, {"eligible": refuse}):
            for purge in (False, True):
                with self.subTest(why=sorted(why), purge=purge):
                    with self.assertRaises(services.ServiceError):
                        services.uninstall("econet", purge=purge, appliances=services.KEEP, **why)
        self.get_effects = [self.sup.NotFound("gone", 404, GONE_BODY)] * 2
        self.report_tick()  # the first attempt's purge, still owed, completes
        self.assertFalse(AppInstall.objects.exists())
        self.assertEqual(self.hub_data(), [0, 0, 0])

    def test_an_attempt_failing_in_preparation_leaves_an_earlier_purge_owed(self):
        from broker.models import AppLease

        self.seed_hub_data()
        self.delete_effects = [self.sup.SupervisorNoReply("timeout")]
        with self.assertRaises((services.UninstallFailed, self.sup.SupervisorError)):
            services.uninstall("econet", purge=True, appliances=services.KEEP)
        AppLease.objects.all().delete()
        for purge in (True, False):
            with self.subTest(purge=purge):
                with mock.patch.object(services, "_prepare_uninstall", side_effect=RuntimeError("boom")):
                    with self.assertRaises(RuntimeError):
                        services.uninstall("econet", purge=purge, appliances=services.KEEP)
        self.get_effects = [self.sup.NotFound("gone", 404, GONE_BODY)] * 2
        self.report_tick()  # the first attempt's purge, still owed, completes
        self.assertFalse(AppInstall.objects.exists())
        self.assertEqual(self.hub_data(), [0, 0, 0])

    def test_a_deferred_purge_with_keep_finishes_when_the_app_is_gone(self):
        self.deferred_purge(services.KEEP)
        self.assertTrue(Appliance.objects.filter(pk=self.heater.pk).exists())
        self.assertTrue(Series.objects.exists())

    def test_a_deferred_purge_with_no_bound_appliances_finishes_when_the_app_is_gone(self):
        from django.db import transaction

        with transaction.atomic():
            bindings.unbind_all(AppInstall.objects.get(), bindings.Binding.UNINSTALL)
        self.deferred_purge(services.REMOVE)
        self.assertTrue(Appliance.objects.filter(pk=self.heater.pk).exists(), "it wasn't bound: not removed")

    def test_a_missing_install_row_alone_is_not_a_confirmation(self):
        self.prepared_and_left()
        row = AppInstall.objects.get()
        services.finish_local_uninstall(row)  # the hub's row is gone ...
        self.assertFalse(AppInstall.objects.exists())
        self.get_effects = [{"id": "econet", "status": "running"}]  # ... but the app manager still runs it
        self.housekeeping()
        self.kept_with_no_connector()
        self.assertEqual(self.gets[-1], "econet", "the app manager was asked")

    def test_a_missing_install_row_with_the_app_gone_finishes_the_removal(self):
        self.prepared_and_left()
        services.finish_local_uninstall(AppInstall.objects.get())
        self.get_effects = [self.sup.NotFound("gone", 404, GONE_BODY)]
        self.housekeeping()
        self.gone()

    # -- a 404 that doesn't name the app confirms nothing ---------------------------------------------

    def test_an_unrelated_404_on_delete_keeps_them(self):
        for body in UNRELATED_404:
            with self.subTest(body=body):
                self.delete_effects = [self.sup.NotFound("Not Found", 404, body)]
                with self.assertRaises(services.UninstallFailed) as caught:
                    self.uninstall()
                self.assertFalse(caught.exception.waiting)
                self.kept_with_no_connector()
                self.assertTrue(AppInstall.objects.exists(), "nothing local was deleted")
                self.housekeeping()
                self.kept_with_no_connector()
                self.reconnect()  # connected again for the next case

    def test_an_unrelated_404_on_the_recovery_get_keeps_them(self):
        for body in UNRELATED_404:
            with self.subTest(body=body):
                self.delete_effects = [self.sup.SupervisorNoReply("timeout")]
                self.get_effects = [self.sup.NotFound("Not Found", 404, body)]
                with self.assertRaises(services.UninstallFailed) as caught:
                    self.uninstall()
                self.assertFalse(caught.exception.waiting)
                self.kept_with_no_connector()
                self.assertTrue(AppInstall.objects.exists())
                self.reconnect()

    def test_a_container_with_no_record_is_not_gone_on_delete_get_or_housekeeping(self):
        """The supervisor lost its record but a container is still there: it answers app_state_unknown
        (503) to DELETE and GET alike. Unconfirmed, never absence: the removal stays prepared and nothing
        local or historical is deleted, whoever asks."""
        from broker.models import AppLease

        unknown = self.sup.SupervisorError(STATE_UNKNOWN["detail"], 503, STATE_UNKNOWN)

        def untouched():
            a = Appliance.objects.get(pk=self.heater.pk)
            self.assertIsNone(a.remove_confirmed_at)
            self.assertIsNone(bindings.active(a))
            self.assertTrue(Series.objects.exists())
            self.assertTrue(Obs.objects.exists())
            self.assertTrue(AppInstall.objects.exists(), "nothing local was deleted")

        self.delete_effects = [unknown]
        self.get_effects = [unknown, unknown, unknown]
        with self.assertRaises(services.UninstallFailed) as caught:
            self.uninstall()
        self.assertTrue(caught.exception.waiting)  # "Couldn't confirm that ... was uninstalled"
        untouched()
        AppLease.objects.all().delete()  # housekeeping may take it over now
        self.get_effects = [unknown]
        self.housekeeping()
        untouched()
        self.get_effects = [self.sup.SupervisorNoReply("no")]
        self.housekeeping()
        untouched()
        self.assertGreaterEqual(len(self.gets), 3)

    def test_an_unrelated_404_in_housekeeping_keeps_them(self):
        for body in UNRELATED_404:
            with self.subTest(body=body):
                self.prepared_and_left()
                self.get_effects = [self.sup.NotFound("Not Found", 404, body)]
                self.housekeeping()
                self.kept_with_no_connector()
                self.reconnect()

    def test_confirmed_absence_finishes_the_local_uninstall_before_history_may_go(self):
        self.prepared_and_left()
        self.get_effects = [self.sup.NotFound("gone", 404, GONE_BODY)]
        seen = []
        real_confirm = remove.confirm

        def confirm(pks, now=None):
            seen.append(AppInstall.objects.exists())
            return real_confirm(pks, now)

        with mock.patch.object(remove, "confirm", side_effect=confirm):
            self.housekeeping()
        self.assertEqual(seen, [False], "the install row was deleted before the purge was allowed")
        self.gone()

    def test_the_manage_page_says_plainly_what_a_refusal_left(self):
        from django.contrib.auth import get_user_model

        self.delete_effects = [self.sup.Conflict("busy: secret-detail", status=409, body={"kind": "installing"})]
        user = get_user_model().objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(user)
        token = bindings.uninstall_token(AppInstall.objects.get())
        url = reverse("hub_settings_app_uninstall", args=["econet"])
        reply = self.client.post(url, {"appliances": "remove", "appliances_token": token},
                                 HTTP_ACCEPT="application/json")
        self.assertEqual(reply.status_code, 502)
        d = reply.json()
        self.assertFalse(d["ok"])
        self.assertIn("Couldn\u2019t uninstall", d["error"])
        self.assertEqual(d["error"], "Couldn\u2019t uninstall EcoNet. Water heater was kept but has no "
                                     "connector now.")
        self.assertEqual(d["tone"], "warn")
        self.assertNotIn("secret-detail", d["error"])
        self.assertEqual(d["link"], reverse("appliances_connectors") + "#no-connector")
        self.assertEqual(d["link_text"], "Connect it \u203a")
        self.kept_with_no_connector()

    def test_without_javascript_a_refused_keep_says_the_same_with_a_link(self):
        from django.contrib.auth import get_user_model

        self.delete_effects = [self.sup.Conflict("busy", status=409, body={"kind": "installing"})]
        user = get_user_model().objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(user)
        token = bindings.uninstall_token(AppInstall.objects.get())
        url = reverse("hub_settings_app_uninstall", args=["econet"])
        page = self.client.post(url, {"appliances": "keep", "appliances_token": token}, follow=True)
        self.kept_with_no_connector()
        self.assertContains(page, "Water heater was kept but has no connector now.")
        self.assertContains(page, 'class="ap-msg-link"')
        self.assertContains(page, "Connect it \u203a")
        warn = [m for m in page.context["messages"]]
        self.assertEqual([m.level_tag for m in warn], ["warning"])
