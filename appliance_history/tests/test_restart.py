"""What a restart costs appliance history (plan §21, Q5): with history healthy, a hub killed with readings
buffered loses at most the flush window (``store.FLUSH_WITHIN``); nothing written is reordered, a
reading sent again after the restart is stored once, and the rollups after the restart match the
stored points (the restarted process re-seeds what it must recompute).

The hub runs as a real separate process (``restart_hub``) against this test's databases, with the
real flusher thread, and kills itself with SIGKILL."""
import json
import os
import signal
import subprocess
import sys
import time

from django.conf import settings
from django.db import connections
from django.test import TransactionTestCase

from appliance_history import store
from appliance_history.models import Agg1m, Event, Obs, Series
from appliances.tests.base import appliance, approved_mapping, connector_install

STEP = 30
KILL_FROM, KILL_TO = 10, 14
REPLAY = [9, 14, 15, 16, 17, 18, 19]  # a duplicate, a reading the crash lost, then new ones
SLACK = 2.0  # the flusher's own work and the child's polling
RETRY_EVERY = 1.0  # the hub process's retry interval after a failed write (restart_hub's default)


class RestartTests(TransactionTestCase):
    databases = {"default", "history"}

    def setUp(self):
        self.install = connector_install()
        self.heater = appliance(self.install)
        approved_mapping(self.heater)
        self.base = int(time.time()) // 60 * 60 - 3600

    def run_hub(self, phase, **extra):
        plan = {"phase": phase, "key": "heater", "base": self.base, "step": STEP, "kill_from": KILL_FROM,
                "kill_to": KILL_TO, "replay": REPLAY, "retry_every": RETRY_EVERY, **extra}
        env = dict(os.environ, DB_NAME=connections["default"].settings_dict["NAME"],
                   HISTORY_DB_NAME=connections["history"].settings_dict["NAME"],
                   DJANGO_SETTINGS_MODULE="BlackDiamondHub.settings", PYTHONUNBUFFERED="1")
        for name in ("default", "history"):
            connections[name].close()  # the child gets the rows this test committed
        proc = subprocess.run([sys.executable, "-m", "appliance_history.tests.restart_hub", json.dumps(plan)],
                              cwd=str(settings.BASE_DIR), env=env, capture_output=True, text=True, timeout=180)
        steps = {}
        for line in proc.stdout.splitlines():
            if line.startswith("{"):
                got = json.loads(line)
                steps[got.pop("step")] = got
        return proc, steps

    def stored(self, sensor):
        series = Series.objects.get(appliance_key="heater", sensor=sensor)
        return list(Obs.objects.filter(series=series).order_by("pk").values_list("observed_at", "num"))

    def index(self, at):
        return round((at.timestamp() - self.base) / STEP)

    def test_a_kill_loses_at_most_the_flush_window_and_nothing_is_reordered_or_counted_twice(self):
        proc, a = self.run_hub("A")
        self.assertEqual(proc.returncode, -signal.SIGKILL, proc.stderr[-3000:])
        # Healthy: written within the window. One failed write: written on the retry, RETRY_EVERY later.
        for name, bound in (("healthy", store.FLUSH_WITHIN), ("retried", store.FLUSH_WITHIN + RETRY_EVERY)):
            self.assertTrue(a[name]["drained"], (name, a))
            self.assertLessEqual(a[name]["latency"], bound + SLACK, (name, a))
        self.assertTrue(a["retried"]["failed"], a)
        killed = a["killing"]
        self.assertEqual(killed["buffered"], 2 * (KILL_TO - KILL_FROM + 1), killed)  # a reading and an event each
        self.assertLess(killed["age"], store.FLUSH_WITHIN, killed)  # killed inside the window

        proc, b = self.run_hub("B")
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
        self.assertTrue(b["restarted"]["drained"], b)
        self.assertLessEqual(b["restarted"]["latency"], store.FLUSH_WITHIN + SLACK, b)

        # Readings: every stored value is the one sent at its time, one row per time, in time order.
        temps = self.stored("upper_tank_temp")
        got = [self.index(at) for at, _num in temps]
        for (at, num), i in zip(temps, got):
            self.assertEqual(num, 40.0 + i)
        self.assertEqual(len(got), len(set(got)), "a reading was stored twice")
        self.assertEqual(got, sorted(got), "rows were written out of order")
        sent = set(range(0, KILL_TO + 1)) | set(REPLAY)
        lost = sorted(sent - set(got))
        self.assertEqual(lost, list(range(KILL_FROM, KILL_TO)))  # 14 was sent again
        self.assertTrue(set(lost) <= set(killed["readings"]), "lost more than what was buffered at the kill")
        self.assertLessEqual(len(lost), killed["buffered"])

        # Events: the same.
        events = list(Event.objects.filter(appliance_key="heater", kind="alarm").order_by("pk")
                      .values_list("observed_at", "data"))
        idx = [self.index(at) for at, _data in events]
        self.assertEqual([d["n"] for _at, d in events], idx)
        self.assertEqual(len(idx), len(set(idx)), "an event was stored twice")
        self.assertEqual(idx, sorted(idx), "events were written out of order")
        self.assertEqual(sorted(sent - set(idx)), list(range(KILL_FROM, KILL_TO)))

        # Rollups after the restart match the stored points, for a series written only before the
        # crash too (the restarted process must seed it).
        now = b["rolled"]["now"]
        end = store._floor(now, 60)
        start = end - store.WATERMARK
        for sensor in ("upper_tank_temp", "hot_water_pct"):
            series = Series.objects.get(appliance_key="heater", sensor=sensor)
            points = [(at.timestamp(), num) for at, num in
                      Obs.objects.filter(series=series).order_by("observed_at").values_list("observed_at", "num")]
            want = [(store._dt(bk), mean, lo, hi, last, cov, gap)
                    for bk, mean, lo, hi, last, cov, gap in store._aggregates(points, start, end, 60)]
            have = list(Agg1m.objects.filter(series=series).order_by("bucket")
                        .values_list("bucket", "mean", "min", "max", "last", "coverage", "gap"))
            self.assertTrue(want, sensor)
            self.assertEqual(have, want, sensor)
