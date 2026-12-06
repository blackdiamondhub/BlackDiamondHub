"""A connector's answers are committed only if the container that gave them is the identity approved for
it (its admitted build and a token it may run), checked inside the transaction that writes them, under
the binding's row lock that every change of that identity takes first (review item 3).

Class tests: who answered is carried from the supervisor's dispatch reply to the commit, for the live
path (worker decode → apply) and backfill (direct history writes); a swap of build or token after the
last check and before the commit either waits for the commit or is seen by it; every writer of the
identity columns takes the lock (a recorder over every UPDATE of them); and a container connector with no
supervisor is held, never called directly."""
import json
import re
import threading
from unittest.mock import patch

import requests
from django.db import close_old_connections, connection, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from appliances import apply, backfill, bindings, connector
from appliances.models import CurrentValue
from broker import remote, services, tokens
from broker.models import AppInstall

from .base import make_install, manifest
from .test_paired_builds import PairedSupervisor
from .test_rebuilds import IMG_A, IMG_B, RebuildMixin, RebuildTestCase
from .test_supervisor import SUPERVISOR, CatalogTestCase

TYPE = "water_heater/1"
WAIT = 10
REAL_FETCH_MANIFEST = remote.fetch_manifest  # RebuildMixin patches it; the recorder test runs the real one


class _Connector:
    # A supervisor that pairs a connector's build with its token: the hub sends a connector nothing
    # (a rotation included) without that (broker.supervisor.require_pairing).
    supervisor_class = PairedSupervisor

    def make_connector(self):
        m = manifest(id="hello", version="1.0.0", kind="connector", appliance_types=[TYPE], tiles=[], hooks=[],
                     settings=[], settings_pages=[], permissions=["appliances.report"])
        self.record = make_install("hello", runtime=AppInstall.CONTAINER, version="1.0.0", approved_network="none",
                                   manifest=m, requested=["appliances.report"], grants=["appliances.report"],
                                   publisher="x", admitted_image=IMG_A, manifest_image=IMG_A)  # its token: IMG_A's
        self.sup.seed("hello", version="1.0.0", slot=self.record.slot, image=IMG_A)
        self.sup.apps["hello"]["token"] = tokens.token_for(self.record)  # what its container runs
        self.heater = bindings.create_appliance("heater", self.record, TYPE, "Water heater")
        for name, value in (("_upstream", "http://app"), ("_ready", None)):
            patcher = patch.object(remote, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(requests, "request", side_effect=AssertionError("called the app directly"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sup.app = lambda app_id, body: (200, {"values": {"hot_water_pct": 70}})

    def decode(self):
        """A decode through the supervisor, as the worker makes it: the reading and who answered."""
        held = bindings.ticket(self.heater)
        with connector.answered_by() as served:
            body = connector._call(self.record, "POST", connector.DECODE_PATH, {"x": 1}, image=held.image)
        return held, connector.ap.Decoded.from_dict(body, type_id=TYPE), list(served)

    def admit_b(self):
        """The supervisor runs IMG_B and the hub verified and admitted it (same publisher)."""
        self.sup.state["hello"]["image"] = IMG_B
        AppInstall.objects.filter(pk=self.record.pk).update(manifest_image=IMG_B, pending_image=IMG_B,
                                                            pending_publisher="x")
        self.assertEqual(bindings.admit_running(AppInstall.objects.get(pk=self.record.pk)), "admitted")

    def stored(self):
        return CurrentValue.objects.filter(appliance=self.heater, sensor="hot_water_pct").exists()


@override_settings(**SUPERVISOR)
class ServedIdentityTests(_Connector, RebuildTestCase):
    def setUp(self):
        super().setUp()
        self.make_connector()

    def test_the_answer_carries_the_build_and_token_that_gave_it(self):
        _held, _decoded, served = self.decode()
        self.assertEqual(served, [(IMG_A, tokens.fingerprint(tokens.token_for(self.record)))])
        self.assertNotIn(tokens.token_for(self.record), repr(served), "a fingerprint, never the token")

    def test_an_answer_from_the_approved_identity_is_committed(self):
        held, decoded, served = self.decode()
        apply.apply(self.heater, decoded, "esphome", ticket=held, served=served, evaluate=False)
        self.assertTrue(self.stored())

    def test_an_answer_from_a_container_running_another_token_is_refused(self):
        self.sup.answer_token = "a-token-the-hub-never-gave"
        held, decoded, served = self.decode()
        with self.assertRaises(apply.Stale):
            apply.apply(self.heater, decoded, "esphome", ticket=held, served=served, evaluate=False)
        self.assertFalse(self.stored())

    def test_an_answer_from_a_supervisor_that_names_no_token_is_refused(self):
        """An older supervisor sends no ``token_fp``: nothing it relays is committed (deploy it first)."""
        self.sup.answer_token = ""
        held, decoded, served = self.decode()
        self.assertEqual(served, [(IMG_A, "")])
        with self.assertRaises(apply.Stale):
            apply.apply(self.heater, decoded, "esphome", ticket=held, served=served, evaluate=False)
        self.assertFalse(self.stored())

    def test_a_container_answer_with_no_record_of_who_gave_it_is_refused(self):
        held, decoded, _served = self.decode()
        with self.assertRaises(apply.Stale):
            apply.apply(self.heater, decoded, "esphome", ticket=held, served=[], evaluate=False)
        self.assertFalse(self.stored())

    def test_an_answer_given_before_an_admission_of_another_build_is_refused_after_it(self):
        """The swap committed first: the commit sees it (the ticket image and the identity both moved)."""
        held, decoded, served = self.decode()
        self.admit_b()
        with self.assertRaises(apply.Stale):
            apply.apply(self.heater, decoded, "esphome", ticket=held, served=served, evaluate=False)
        with self.assertRaises(apply.Stale):  # nor under the new ticket: IMG_A answered it
            apply.apply(self.heater, decoded, "esphome", ticket=bindings.ticket(self.heater), served=served,
                        evaluate=False)
        self.assertFalse(self.stored())

    def test_an_answer_with_the_token_a_confirmed_rotation_retired_is_refused(self):
        held, decoded, served = self.decode()
        services.rotate_token("hello")  # pending: the previous token is still accepted
        apply.apply(self.heater, decoded, "esphome", ticket=held, served=served, evaluate=False)
        self.assertTrue(self.stored())
        CurrentValue.objects.all().delete()
        row = AppInstall.objects.get(pk=self.record.pk)
        tokens.confirm_token(row, row.generation)  # now only the new one
        with self.assertRaises(apply.Stale):
            apply.apply(self.heater, decoded, "esphome", ticket=held, served=served, evaluate=False)
        self.assertFalse(self.stored())


@override_settings(**SUPERVISOR)
class NoSupervisorTests(_Connector, RebuildTestCase):
    """A container connector with no supervisor configured is held: nothing is sent to it (the hub can't
    pin the call to its admitted build), nothing from it is accepted, and its address is never called."""

    def setUp(self):
        super().setUp()
        self.make_connector()

    def test_nothing_is_sent_and_nothing_is_admitted(self):
        from broker import supervisor

        with self.settings(BDH_SUPERVISOR_TOKEN=""):
            supervisor.forget_capabilities()
            self.assertFalse(supervisor.enabled())
            self.assertIsNone(bindings.admitted_now(self.record))
            self.assertIsNone(bindings.capture(self.record, "heater"))
            with self.assertRaises(connector.ConnectorError):
                connector.mapping(self.record, image=IMG_A)
            with self.assertRaises(connector.ConnectorError):
                connector._call(self.record, "POST", connector.DECODE_PATH, {"x": 1}, image=IMG_A)
            with self.assertRaises(connector.ConnectorError):
                connector._call(self.record, "POST", connector.DECODE_PATH, {"x": 1})  # unpinned too
        self.assertEqual(self.sup.dispatched, [])

# -- every writer of the identity takes the lock ----------------------------------------------------------

IDENTITY = ("admitted_image", "manifest_image", "generation", "previous_generation")
_UPDATE = re.compile(r'^\s*UPDATE "broker_appinstall" SET (.*?) WHERE ', re.S)


class IdentityWriteRecorder:
    """Every UPDATE of the install row that widens its approved identity (a new build, a token generation;
    setting ``previous_generation`` to NULL only narrows it) must come after a ``FOR UPDATE`` of
    the app's bindings in the same transaction (``bindings.lock_identity``)."""

    def __init__(self):
        self.locked = set()
        self.violations = []
        self.writes = []

    def _txid(self, context):
        with context["connection"].connection.cursor() as raw:
            raw.execute("SELECT txid_current()")
            return raw.fetchone()[0]

    def __call__(self, execute, sql, params, many, context):
        if "FOR UPDATE" in sql and 'FROM "appliances_binding"' in sql:
            out = execute(sql, params, many, context)
            self.locked.add(self._txid(context))
            return out
        m = _UPDATE.match(sql)
        if m:
            set_clause, params_ = m.group(1), list(params or [])
            widened = []
            for col in IDENTITY:
                hit = re.search(rf'"{col}" = %s', set_clause)
                if hit is None:
                    continue
                value = params_[set_clause[:hit.start()].count("%s")]
                if col == "previous_generation" and value is None:
                    continue
                widened.append(col)
            if widened:
                self.writes.append(widened)
                if not connection.in_atomic_block or self._txid(context) not in self.locked:
                    self.violations.append(widened)
        return execute(sql, params, many, context)


@override_settings(**SUPERVISOR)
class IdentityWritersTests(_Connector, RebuildTestCase):
    def setUp(self):
        super().setUp()
        self.make_connector()

    def test_every_identity_change_locks_the_bindings_first(self):
        rec = IdentityWriteRecorder()
        with connection.execute_wrapper(rec):
            services.rotate_token("hello")                                      # a token drawn
            row = AppInstall.objects.get(pk=self.record.pk)
            tokens.confirm_token(row, row.generation)                           # narrows only
            services._put_back_generation(AppInstall.objects.get(pk=self.record.pk), row.previous_generation
                                          or self.record.generation)            # a token put back
            # A manifest verified for another build (the real fetch, the app's answer faked).
            self.sup.state["hello"]["image"] = IMG_B
            answer = requests.Response()
            answer.status_code, answer._content = 200, json.dumps(self.record.manifest).encode()
            with patch.object(remote, "signed_request", return_value=answer), \
                    patch.object(remote, "running_image", return_value=IMG_B):
                REAL_FETCH_MANIFEST(AppInstall.objects.get(pk=self.record.pk), wake=False)
            AppInstall.objects.filter(pk=self.record.pk).update(pending_image=IMG_B, pending_publisher="x")
            bindings.admit_running(AppInstall.objects.get(pk=self.record.pk))   # a build admitted
        flat = {c for w in rec.writes for c in w}
        self.assertTrue({"admitted_image", "manifest_image", "generation"} <= flat, rec.writes)
        self.assertEqual(rec.violations, [])

    def test_the_recorder_catches_a_writer_that_skips_the_lock(self):
        """Negative control: the same change without ``lock_identity`` is reported."""
        rec = IdentityWriteRecorder()
        with connection.execute_wrapper(rec), transaction.atomic():
            row = AppInstall.objects.select_for_update().get(pk=self.record.pk)
            row.admitted_image = IMG_B
            row.save(update_fields=["admitted_image"])
        self.assertEqual(rec.violations, [["admitted_image"]])


# -- a swap between the last check and the commit -------------------------------------------------------


@override_settings(**SUPERVISOR)
class SwapAtCommitTests(_Connector, RebuildMixin, CatalogTestCase, TransactionTestCase):
    """Two connections: the commit paused right after its final identity check, then an admission of
    another build. The admission waits for the commit (it needs the binding row the check holds), so what
    was checked is what was approved when it committed."""

    databases = {"default", "history"}

    def setUp(self):
        super().setUp()
        from appliance_history import store

        store.reset()
        store._state.started = True
        self.addCleanup(store.reset)
        self.make_connector()
        patcher = patch("appliances.worker.nudge")
        patcher.start()
        self.addCleanup(patcher.stop)

    def thread(self, fn, out):
        def run():
            try:
                with connection.cursor() as c:
                    c.execute("SET lock_timeout = '8s'")
                out.append(fn())
            except Exception as exc:  # noqa: BLE001
                out.append(exc)
            finally:
                close_old_connections()
        t = threading.Thread(target=run)
        t.start()
        return t

    def pause_after_check(self):
        paused, go = threading.Event(), threading.Event()
        real = bindings.served_ok

        def checked_then_wait(*a, **k):
            ok = real(*a, **k)
            if threading.current_thread() is not threading.main_thread():
                paused.set()
                go.wait(WAIT)
            return ok

        patcher = patch.object(bindings, "served_ok", side_effect=checked_then_wait)
        patcher.start()
        self.addCleanup(patcher.stop)
        return paused, go

    def admitting(self):
        def admit():
            # The manifest verified for the new build is stored as remote.fetch_manifest stores it: under
            # lock_identity (install, then bindings), then admitted.
            with transaction.atomic():
                bindings.lock_identity(self.record.pk)
                AppInstall.objects.filter(pk=self.record.pk).update(manifest_image=IMG_B, pending_image=IMG_B,
                                                                    pending_publisher="x")
            return bindings.admit_running(AppInstall.objects.get(pk=self.record.pk))
        return admit

    def swap_waits_for(self, committing, written):
        paused, go = self.pause_after_check()
        first, second = [], []
        a = self.thread(committing, first)
        self.assertTrue(paused.wait(WAIT), first)
        self.sup.state["hello"]["image"] = IMG_B  # the supervisor swapped it
        b = self.thread(self.admitting(), second)
        b.join(0.7)
        self.assertTrue(b.is_alive(), "the admission waits for the commit that checked the old identity")
        go.set()
        a.join(WAIT)
        b.join(WAIT)
        self.assertFalse(a.is_alive() or b.is_alive())
        self.assertEqual(second, ["admitted"])
        self.assertTrue(written(), first)
        self.assertEqual(AppInstall.objects.get(pk=self.record.pk).admitted_image, IMG_B)

    def test_live_a_swap_after_the_final_check_waits_for_the_commit(self):
        held, decoded, served = self.decode()
        self.swap_waits_for(lambda: apply.apply(self.heater, decoded, "esphome", ticket=held, served=served,
                                                evaluate=False), self.stored)

    def backfill_write(self, served):
        from appliance_history.models import Event

        heater = self.heater
        heater._backfill_ticket = bindings.ticket(heater)
        heater._backfill_served = set(served)

        def write():
            Event.objects.using("history").create(appliance_key="heater", kind="backfilled", data={},
                                                  observed_at=timezone.now(), source="esphome")

        return lambda: backfill._fenced(heater, write)

    def backfilled(self):
        from appliance_history.models import Event

        return Event.objects.using("history").filter(appliance_key="heater", kind="backfilled").exists()

    def test_backfill_a_swap_after_the_final_check_waits_for_the_commit(self):
        _held, _decoded, served = self.decode()
        self.swap_waits_for(self.backfill_write(served), self.backfilled)

    def test_backfill_after_a_swap_writes_nothing(self):
        _held, _decoded, served = self.decode()
        write = self.backfill_write(served)
        self.admit_b()
        with self.assertRaises(backfill.BackfillError):
            write()
        self.assertFalse(self.backfilled())

    def test_backfill_with_answers_from_another_token_writes_nothing(self):
        self.sup.answer_token = "a-token-the-hub-never-gave"
        _held, _decoded, served = self.decode()
        with self.assertRaises(backfill.BackfillError):
            self.backfill_write(served)()
        self.assertFalse(self.backfilled())

    def test_the_worker_commits_through_the_same_check(self):
        from appliances import worker
        from appliances.models import Mapping

        from appliances.tests.base import approved_mapping

        approved_mapping(self.heater)
        runner = worker.Runner(worker.Manager().wanted()[Mapping.objects.get(appliance=self.heater).pk])
        snapshot = connector.ap.Snapshot(connector.ap.HA, {"upper_temp": connector.ap.RoleState("51", {}, 1.0)},
                                         ("upper_temp",))
        self.sup.answer_token = "a-token-the-hub-never-gave"
        with self.assertLogs("appliances.worker", "INFO") as logs:
            runner._default_decode_apply(snapshot, "esphome")
        self.assertFalse(self.stored())
        # Dropped as a reading the hub can't vouch for, not lost to an error.
        self.assertTrue(any("reading dropped" in line for line in logs.output), logs.output)
        self.assertFalse(any("failed" in line for line in logs.output), logs.output)
        self.sup.answer_token = None
        runner._default_decode_apply(snapshot, "esphome")
        self.assertTrue(self.stored())
