"""M5 H2 review r1-3: the dispatcher sends to different appliances at once, one at a time per appliance.

A connector may take up to its execute timeout (25 s) to answer. Before the fix ``pipeline._run`` sent every
waiting command in turn, so one slow connector held every other appliance's command (an in-hub Rheem write
included) past its 15 s send window. The real parked connector here is PetKit through the seam (its vendor
read held); the other appliances' sends are counted at ``pipeline.dispatch``.
"""
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from django.db import connection

from appliances.control import pipeline

from . import h2_seam
from .test_seam_e2e import SeamBase

SEND_WITHIN = 15  # seconds: the send window a command has (pipeline accept's send_by)


class Scheduler:
    """``_submit_ready`` with a real pool; ``dispatch`` is real for ``real`` pks, counted for the rest."""

    def __init__(self, test, pending, real=(), hold=()):
        self.pending = pending
        self.real = set(real)
        self.hold = {pk: threading.Event() for pk in hold}
        self.started = {}
        self.done = set()
        self.pool = ThreadPoolExecutor(pipeline.MAX_PARALLEL)
        test.addCleanup(self.close)
        test.enterContext(mock.patch.object(pipeline, "_pending", side_effect=lambda: [
            row for row in self.pending if row[0] not in self.done and row[0] not in self.started]))
        real_dispatch = pipeline.dispatch

        def dispatch(pk, transport=None):
            self.started[pk] = time.monotonic()
            try:
                if pk in self.real:
                    return real_dispatch(pk, transport)
                gate = self.hold.get(pk)
                if gate is not None:
                    gate.wait(30)
                return None
            finally:
                self.done.add(pk)
                if pk in self.real:
                    connection.close()

        test.enterContext(mock.patch.object(pipeline, "dispatch", side_effect=dispatch))
        pipeline._busy.clear()
        test.addCleanup(pipeline._busy.clear)

    def tick(self):
        return pipeline._submit_ready(self.pool.submit)

    def wait(self, pred, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pred():
                return True
            time.sleep(0.01)
        return False

    def close(self):
        for e in self.hold.values():
            e.set()
        self.pool.shutdown(wait=True)


class DispatchConcurrencyTests(SeamBase):
    def test_a_parked_connector_does_not_hold_other_appliances(self):
        """PetKit is parked in its vendor read (the real execute path). A command to another connector
        appliance and an in-hub Rheem command, both queued after it, are handed out at once."""
        feed = h2_seam.accept_feed(self.feeder, self.admin)
        other, rheem = uuid.uuid4(), uuid.uuid4()
        t0 = time.monotonic()
        self.vendor.park()
        s = Scheduler(self, [(feed.pk, self.feeder.pk), (other, 10_001), (rheem, 10_002)], real=[feed.pk])
        handed = s.tick()
        self.assertEqual(handed, [feed.pk, other, rheem])
        self.assertTrue(self.vendor.parked.wait(10), "PetKit never reached its vendor read")
        self.assertTrue(s.wait(lambda: {other, rheem} <= s.done), "the others waited for the parked connector")
        self.assertNotIn(feed.pk, s.done)  # still parked
        for pk in (other, rheem):
            self.assertLess(s.started[pk] - t0, SEND_WITHIN / 3)
        self.vendor.release()
        self.assertTrue(s.wait(lambda: feed.pk in s.done, timeout=30))
        self.assertEqual(self.vendor.writes, [1])  # the parked one still sent, once

    def test_one_appliance_is_sent_in_order_one_at_a_time(self):
        a1, a2, b1 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        s = Scheduler(self, [(a1, 1), (a2, 1), (b1, 2)], hold=[a1])
        self.assertEqual(s.tick(), [a1, b1])  # a2 waits behind a1
        self.assertTrue(s.wait(lambda: b1 in s.done))
        self.assertEqual(s.tick(), [])  # a1 still in flight: a2 not handed out
        self.assertNotIn(a2, s.started)
        s.hold[a1].set()
        self.assertTrue(s.wait(lambda: a1 in s.done and 1 not in pipeline._busy))
        self.assertEqual(s.tick(), [a2])
        self.assertTrue(s.wait(lambda: a2 in s.done))
        self.assertTrue(s.started[a1] < s.started[a2])

    def test_at_most_max_parallel_in_flight(self):
        rows = [(uuid.uuid4(), n) for n in range(pipeline.MAX_PARALLEL + 2)]
        s = Scheduler(self, rows, hold=[pk for pk, _ in rows])
        self.assertEqual(s.tick(), [pk for pk, _ in rows[:pipeline.MAX_PARALLEL]])
        self.assertEqual(len(pipeline._busy), pipeline.MAX_PARALLEL)
        s.hold[rows[0][0]].set()
        self.assertTrue(s.wait(lambda: rows[0][1] not in pipeline._busy))
        self.assertEqual(s.tick(), [rows[pipeline.MAX_PARALLEL][0]])

    def test_a_failed_dispatch_frees_its_appliance(self):
        a1, a2 = uuid.uuid4(), uuid.uuid4()
        s = Scheduler(self, [(a1, 7), (a2, 7)])
        with mock.patch.object(pipeline.log, "exception"):
            s.real = set()
            boom = mock.Mock(side_effect=RuntimeError("x"))
            with mock.patch.object(pipeline, "dispatch", boom):
                s.pending = [(a1, 7)]
                self.assertEqual(s.tick(), [a1])
                self.assertTrue(s.wait(lambda: 7 not in pipeline._busy))
        s.pending = [(a2, 7)]
        self.assertEqual(s.tick(), [a2])
