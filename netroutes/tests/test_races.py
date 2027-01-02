"""Serialisation under the one site lock (code-review checks 1 and 5), with real Postgres transactions
in threads. Who may act is tested in test_ops; here ``_authority`` is a no-op so the races are the
subject."""
import json
import threading
import time
from unittest import mock

from django.db import connection
from django.test import TransactionTestCase

from netroutes import core
from netroutes.models import RouteConfig, RouteOp

from . import fixtures as fx
from .base import Setup

WAIT = 10


def run(fn, out, key):
    try:
        out[key] = fn()
    except Exception as exc:  # noqa: BLE001 - the test looks at it
        out[key] = exc
    finally:
        connection.close()


class RaceTests(Setup, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.set_up_route()
        patcher = mock.patch.object(core, "_authority", lambda caller, perm, conf: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def start(self, tv, on):
        op = RouteOp.objects.create(route=fx.ROUTE, kind="set", tv=tv, on=on, state="spent")
        args = {"route": fx.ROUTE, "tv": tv, "on": on, "cfg": self.cfg_version()}
        caller = core.Caller(install=None, generation=1, sk="x", uid=1)
        return lambda: core.execute(op.pk, caller, args)

    def test_two_tvs_at_once_both_end_up_on(self):
        # Without the lock both would read the placeholder route and the second write would drop the first TV.
        self.fake.on_get = lambda: time.sleep(0.2)
        out = {}
        threads = [threading.Thread(target=run, args=(self.start(tv, True), out, tv))
                   for tv in ("office", "master_bedroom")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(WAIT)
        self.assertEqual({k: v["result"] for k, v in out.items()}, {"office": "confirmed",
                                                                    "master_bedroom": "confirmed"}, out)
        self.assertEqual(self.fake.macs(), sorted([fx.OFFICE, fx.MASTER]))
        self.assertTrue(self.fake.route()["enabled"])

    def test_a_held_lock_is_busy_not_a_hang(self):
        held, release = threading.Event(), threading.Event()

        def holder():
            from django.db import transaction

            with transaction.atomic(), core.site_lock():
                held.set()
                release.wait(WAIT)
        out = {}
        t = threading.Thread(target=run, args=(holder, out, "holder"))
        t.start()
        held.wait(WAIT)
        try:
            with mock.patch.object(core, "LOCK_TIMEOUT", "300ms"):
                began = time.monotonic()
                with self.assertRaises(core.Refusal) as got:
                    self.start("office", True)()
                self.assertLess(time.monotonic() - began, 3)
        finally:
            release.set()
            t.join(WAIT)
        self.assertEqual(got.exception.code, "busy")
        self.assertEqual(self.fake.opened, 0)
        self.assertEqual(RouteOp.objects.get(tv="office").outcome, "busy")

    def test_stop_with_a_toggle_in_flight_and_a_spent_ticket_queued(self):
        in_put, go_on = threading.Event(), threading.Event()
        first = {"done": False}

        def block(body):
            if not first["done"]:
                first["done"] = True
                in_put.set()
                go_on.wait(WAIT)
        self.fake.on_put = block
        queued = self.start("master_bedroom", True)  # spent before the stop, runs after it
        out = {}
        toggle = threading.Thread(target=run, args=(self.start("office", True), out, "toggle"))
        toggle.start()
        self.assertTrue(in_put.wait(WAIT))
        stop = threading.Thread(target=run, args=(lambda: core.stop(fx.ROUTE, None), out, "stop"))
        stop.start()
        # The fence commits before the stop waits for the lock the toggle holds.
        deadline = time.monotonic() + WAIT
        while RouteConfig.objects.get(name=fx.ROUTE).writes_enabled and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(RouteConfig.objects.get(name=fx.ROUTE).writes_enabled)
        self.assertEqual(RouteConfig.objects.get(name=fx.ROUTE).stop_state, "stopping")
        go_on.set()
        toggle.join(WAIT)
        stop.join(WAIT)
        self.assertEqual(out["toggle"]["result"], "confirmed")
        self.assertEqual(out["stop"], "disabled")
        self.assertFalse(self.fake.route()["enabled"])
        puts = len(self.fake.puts)
        with self.assertRaises(core.Refusal) as got:
            queued()
        self.assertEqual(got.exception.code, "stopped")
        self.assertEqual(len(self.fake.puts), puts)
        self.assertEqual([p["enabled"] for p in self.fake.puts], [True, False])
        self.assertEqual({p["_id"] for p in self.fake.puts}, {fx.TV_ID})


    # --- Settings saves in both lock orders (code-review check 3) ---------------------------------------
    def test_a_remap_waiting_behind_a_toggle_sees_the_tv_on(self):
        in_put, go_on = threading.Event(), threading.Event()
        self.fake.on_put = lambda body: (in_put.set(), go_on.wait(WAIT))
        out = {}
        toggle = threading.Thread(target=run, args=(self.start("office", True), out, "toggle"))
        toggle.start()
        self.assertTrue(in_put.wait(WAIT))
        from netroutes.models import RouteTv

        RouteTv.objects.filter(key="basement_master").delete()
        remap = threading.Thread(target=run, args=(lambda: core.map_tv(fx.ROUTE, "office", [fx.BASEMENT], None),
                                                   out, "remap"))
        with mock.patch.object(core, "LOCK_TIMEOUT", "10s"):
            remap.start()
            time.sleep(0.3)
            self.fake.on_put = None
            go_on.set()
            toggle.join(WAIT)
            remap.join(WAIT)
        self.assertEqual(out["toggle"]["result"], "confirmed")
        self.assertIsInstance(out["remap"], core.Refusal)
        self.assertEqual(out["remap"].code, "tv_is_on")
        self.assertEqual(RouteTv.objects.get(key="office").macs, [fx.OFFICE])

    def test_a_toggle_waiting_behind_a_remap_is_refused_with_no_write(self):
        in_clients, go_on = threading.Event(), threading.Event()
        real = self.fake.clients

        def slow_clients():
            in_clients.set()
            go_on.wait(WAIT)
            return real()
        self.fake.clients = slow_clients
        from netroutes.models import RouteTv

        RouteTv.objects.filter(key="basement_master").delete()
        queued = self.start("office", True)  # its ticket was for the config before the remap
        out = {}
        remap = threading.Thread(target=run, args=(lambda: core.map_tv(fx.ROUTE, "office", [fx.BASEMENT], None),
                                                   out, "remap"))
        remap.start()
        self.assertTrue(in_clients.wait(WAIT))
        toggle = threading.Thread(target=run, args=(queued, out, "toggle"))
        with mock.patch.object(core, "LOCK_TIMEOUT", "10s"):
            toggle.start()
            time.sleep(0.3)
            go_on.set()
            remap.join(WAIT)
            toggle.join(WAIT)
        self.assertIsNone(out["remap"])
        self.assertIsInstance(out["toggle"], core.Refusal)
        self.assertEqual(out["toggle"].code, "config_changed")
        self.assertEqual(self.fake.writes(), [])

    # --- the key under the lock (code-review check 4) ----------------------------------------------------
    def test_a_key_change_while_the_lock_is_held_is_busy_and_changes_nothing(self):
        from hub_settings import vault

        held, release = threading.Event(), threading.Event()

        def holder():
            from django.db import transaction

            with transaction.atomic(), core.site_lock():
                held.set()
                release.wait(WAIT)
        out = {}
        t = threading.Thread(target=run, args=(holder, out, "holder"))
        t.start()
        held.wait(WAIT)
        before = self.cfg_version()
        try:
            with mock.patch.object(core, "LOCK_TIMEOUT", "300ms"):
                for change in (lambda: core.set_key("uk-NEW-key", None), lambda: core.clear_key(None)):
                    with self.subTest(), self.assertRaises(core.Refusal) as got:
                        change()
                    self.assertEqual(got.exception.code, "busy")
        finally:
            release.set()
            t.join(WAIT)
        self.assertEqual(vault.get_secret(core.VAULT_OWNER, core.KEY_NAME), fx.KEY)
        self.assertEqual(self.cfg_version(), before)


class ReplayTests(Setup, TransactionTestCase):
    """The spend is a real committed row, seen by other connections, and two replays at once end as one
    change and one clean ``bad_ticket`` (never a 500)."""

    def setUp(self):
        super().setUp()
        self.set_up_route()

    def test_two_copies_of_one_ticket_at_once(self):
        from django.test import Client

        from broker.models import TicketUse
        from netroutes import ops

        from .base import auth

        payload = self.mint("office", True)
        both_checked = threading.Barrier(2, timeout=WAIT)
        real_create = TicketUse.objects.create

        def create_after_both_checked(**kw):
            both_checked.wait()  # both have passed the exists() check; now both insert
            return real_create(**kw)
        self.app.refresh_from_db()
        header = auth(self.app)

        def post():
            resp = Client().post(f"/_broker/rpc/{ops.OP_SET}", json.dumps(payload), content_type="application/json",
                                 SERVER_PORT="8099", HTTP_AUTHORIZATION=header)
            body = resp.json()
            return ("ok", body["result"]["result"]) if resp.status_code == 200 else ("err", body["error"]["code"])
        out = {}
        with mock.patch.object(TicketUse.objects, "create", create_after_both_checked):
            threads = [threading.Thread(target=run, args=(post, out, n)) for n in ("a", "b")]
            for t in threads:
                t.start()
            for t in threads:
                t.join(WAIT)
        self.assertEqual(sorted(out.values()), [("err", "bad_ticket"), ("ok", "confirmed")], out)
        self.assertEqual(len(self.fake.writes()), 1)
        self.assertEqual(TicketUse.objects.filter(kind="action").count(), 1)

    def test_the_spend_and_journal_are_visible_to_another_connection_before_unifi(self):
        from broker.models import TicketUse

        seen = {}

        def look():
            def other():
                seen["ops"] = list(RouteOp.objects.values_list("state", flat=True))
                seen["uses"] = TicketUse.objects.filter(kind="action").count()
            out = {}
            t = threading.Thread(target=run, args=(other, out, "x"))
            t.start()
            t.join(WAIT)
        with mock.patch.object(core, "pause_point", look):
            self.assertEqual(self.toggle("office", True)["result"], "confirmed")
        self.assertEqual(seen, {"ops": ["spent"], "uses": 1})