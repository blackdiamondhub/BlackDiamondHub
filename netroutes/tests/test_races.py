"""Serialisation under the one site lock (code-review checks 1 and 5), with real Postgres transactions
in threads. Who may act is tested in test_ops; here ``_authority`` is a no-op so the races are the
subject."""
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
        patcher = mock.patch.object(core, "_authority", lambda caller, perm: None)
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
