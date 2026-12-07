import asyncio
import threading
import time
import types
from datetime import timedelta
from unittest import mock

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from bdh_sdk import appliances as ap
from appliances import rules, worker

from .base import appliance, approved_mapping, connector_install


class Info:
    __hash__ = None  # like aioesphomeapi's frozen dataclasses with list fields (ClimateInfo)

    def __init__(self, key, object_id, unit=""):
        self.key, self.object_id, self.name, self.unit_of_measurement = key, object_id, object_id, unit


class State:
    def __init__(self, key, state, missing=False):
        self.key, self.state, self.missing_state = key, state, missing


class FakeClient:
    """Stands in for aioesphomeapi.APIClient: no network."""

    def __init__(self, fail=False):
        self.fail = fail
        self.hang = False
        self.probes = 0
        self.on_state = None
        self.on_stop = None
        self.connected = asyncio.Event()

    async def connect(self, on_stop=None, login=False):
        if self.fail:
            raise ConnectionRefusedError("board down")
        self.on_stop = on_stop
        self.connected.set()

    async def list_entities_services(self):
        return [Info(1, "upper_tank_temperature", "°F"), Info(2, "alarm_1"), Info(3, "unmapped")], []

    def subscribe_states(self, on_state):
        self.on_state = on_state

    async def device_info(self):
        self.probes += 1
        if self.hang:  # a half-open link: the request goes nowhere
            await asyncio.Event().wait()
        return types.SimpleNamespace(
            name="econet-hpwh", model="esp32-s3-devkitc-1", project_name="esphome-econet.esphome-econet",
            project_version="v3.0.2", esphome_version="2025.7.4", friendly_name="Water Heater",
            manufacturer="Espressif", mac_address="AA:BB:CC:DD:EE:FF", has_deep_sleep=False)

    async def disconnect(self):
        pass


class SourceStateTests(SimpleTestCase):
    def test_esphome_first_then_ha_after_a_minute(self):
        s = worker.SourceState(1000.0)
        s.ha_ok = True
        self.assertIsNone(s.active(1059.0))
        self.assertEqual(s.active(1060.0), ap.HA)
        s.esphome_up()
        self.assertEqual(s.active(1061.0), ap.ESPHOME)
        s.esphome_down(1100.0)
        self.assertIsNone(s.active(1150.0))
        self.assertEqual(s.active(1160.0), ap.HA)
        self.assertFalse(s.offline(1160.0))
        s.ha_ok = False
        self.assertTrue(s.offline(1160.0))

    def test_without_a_board_ha_is_the_source(self):
        s = worker.SourceState(1000.0, has_esphome=False)
        s.ha_ok = True
        self.assertEqual(s.active(1000.0), ap.HA)

    def test_role_states(self):
        rs = worker.esphome_role_state(State(1, float("nan")), "°F", 5.0)
        self.assertIsNone(rs.state)
        self.assertEqual(rs.attributes, {"unit_of_measurement": "°F"})
        self.assertIsNone(worker.ha_role_state("unavailable", {"unit_of_measurement": "°C"}, 5.0).state)

    def test_binds_ids_with_an_ha_prefix_left_on(self):
        infos = [Info(1, "upper_tank_temperature"), Info(2, "tank_temperature"), Info(3, "alarm_1")]
        bound = worker.bind_entities(infos, {"econet_hpwh_upper_tank_temperature": "upper",
                                             "tank_temperature": "tank", "alarm_9": "alarm"})
        self.assertEqual({i.key: r for i, r in bound}, {1: "upper", 2: "tank"})

    def test_binds_real_esphome_infos(self):
        from aioesphomeapi import ClimateInfo, SensorInfo

        infos = [ClimateInfo(key=9, object_id="water_heater", supported_modes=[1, 2]),
                 SensorInfo(key=8, object_id="power")]
        bound = worker.bind_entities(infos, {"water_heater": "climate", "econet_hpwh_power": "power"})
        self.assertEqual({i.key: r for i, r in bound}, {9: "climate", 8: "power"})


class StartupTests(SimpleTestCase):
    def test_only_the_web_daphne_runs_the_worker(self):
        from django.apps import apps

        config = apps.get_app_config("appliances")
        for process, runs in (("web", True), ("", True), ("mcp", False)):
            with mock.patch("hub.events.is_server", return_value=True), \
                    mock.patch.dict("os.environ", {"BDH_PROCESS": process}), \
                    mock.patch.object(worker, "start") as start:
                config.ready()
            self.assertEqual(start.called, runs, process)


@mock.patch.multiple(worker, DEBOUNCE=0.02, HEARTBEAT=0.05, BACKOFF=(0.05,), FALLBACK_AFTER=60, SETTLE=0.2,
                     PROBE_EVERY=0.02, PROBE_TIMEOUT=0.05)
class RunnerTests(TestCase):
    def setUp(self):
        heater = appliance(connector_install())
        self.mapping = approved_mapping(heater)
        self.now = [1000.0]
        self.decoded = []
        self.statuses = []
        self.clients = []
        self.ha = {"sensor.econet_hpwh_upper_tank_temperature": {
            "entity_id": "sensor.econet_hpwh_upper_tank_temperature", "state": "49.5",
            "attributes": {"unit_of_measurement": "°C"}, "last_updated": "2026-01-01T00:00:00+00:00"}}

    def runner(self, fail, write_status=None):
        def factory(host, port, key):
            client = FakeClient(fail=fail[0] if isinstance(fail, list) else fail)
            self.clients.append(client)
            return client

        return worker.Runner(
            self.mapping, client_factory=factory, clock=lambda: self.now[0],
            decode_apply=lambda snap, source: self.decoded.append((source, snap)),
            ha_states=lambda: self.ha, ha_status=lambda: "connected",
            write_status=write_status or (lambda status, evaluate: self.statuses.append(status)))

    async def until(self, check, timeout=3.0):
        for _ in range(int(timeout / 0.01)):
            if check():
                return
            await asyncio.sleep(0.01)
        self.fail("timed out")

    def test_reads_esphome_and_debounces(self):
        runner = self.runner(False)

        async def go():
            task = asyncio.ensure_future(runner.main())
            await self.until(lambda: self.clients and self.clients[0].on_state)
            client = self.clients[0]
            client.on_state(State(1, 120.0))
            client.on_state(State(1, 121.0))
            client.on_state(State(2, "T132"))
            client.on_state(State(3, 7.0))
            await self.until(lambda: self.decoded)
            runner.stop()
            await asyncio.wait_for(task, 2)

        asyncio.run(go())
        source, snap = self.decoded[-1]
        self.assertEqual(source, ap.ESPHOME)
        self.assertEqual(snap.states["upper_temp"].state, 121.0)
        self.assertEqual(snap.states["upper_temp"].attributes["unit_of_measurement"], "°F")
        self.assertEqual(snap.states["alarm"].state, "T132")
        self.assertEqual(set(snap.changed), {"upper_temp", "alarm"})
        self.assertTrue(all(s.source == ap.ESPHOME for _src, s in self.decoded))
        self.assertIn(ap.ESPHOME, {s["source"] for s in self.statuses})
        info = next(s["device_info"] for s in self.statuses if s["device_info"])
        self.assertEqual((info["model"], info["project_version"]), ("esp32-s3-devkitc-1", "v3.0.2"))

    def test_falls_back_to_ha_and_back_to_esphome(self):
        fail = [True]
        runner = self.runner(fail)

        async def go():
            task = asyncio.ensure_future(runner.main())
            await self.until(lambda: len(self.clients) >= 2)
            self.assertFalse(self.decoded)  # under a minute down: nothing yet, and never HA early
            self.now[0] += 61
            await self.until(lambda: any(src == ap.HA for src, _s in self.decoded))
            self.assertIn(ap.HA, {s["source"] for s in self.statuses})
            fail[0] = False
            await self.until(lambda: self.clients[-1].on_state)
            await self.until(lambda: runner.sources.active(self.now[0]) == ap.ESPHOME)
            count = len(self.decoded)
            # HA keeps reporting, but ESPHome is back: only ESPHome readings go to the connector.
            runner._on_ha_state("sensor.econet_hpwh_upper_tank_temperature", "60", {}, self.now[0])
            self.clients[-1].on_state(State(1, 130.0))
            await self.until(lambda: len(self.decoded) > count and self.decoded[-1][1].states.get("upper_temp")
                             and self.decoded[-1][1].states["upper_temp"].state == 130.0)
            runner.stop()
            await asyncio.wait_for(task, 2)

        asyncio.run(go())
        ha = [s for src, s in self.decoded if src == ap.HA]
        self.assertEqual(ha[0].states["upper_temp"].state, "49.5")
        self.assertEqual(ha[0].states["upper_temp"].attributes["unit_of_measurement"], "°C")
        self.assertEqual(self.decoded[-1][0], ap.ESPHOME)
        self.assertFalse(any(src == ap.HA and s.states["upper_temp"].state == "60" for src, s in self.decoded))

    def test_offline_when_neither_answers(self):
        self.ha = {}
        runner = self.runner(True)

        async def go():
            task = asyncio.ensure_future(runner.main())
            await self.until(lambda: len(self.clients) >= 1)
            self.now[0] += 61
            await self.until(lambda: any(s["source_down_since"] for s in self.statuses))
            runner.stop()
            await asyncio.wait_for(task, 2)

        asyncio.run(go())
        self.assertFalse(self.decoded)
        self.assertEqual(self.statuses[-1]["source"], "")

    def test_a_restart_never_looks_stale_to_the_rules(self):
        # A hub restart: the last runner saved its status 40 s ago; the board's values haven't changed in days.
        start = time.time()
        self.now[0] = start
        days_ago = start - 3 * 86400
        m = self.mapping
        m.approved_at = timezone.now() - timedelta(days=5)
        m.alive_at = start - 40
        m.role_seen = {"upper_temp": {"at": days_ago, "ok": True}, "alarm": {"at": days_ago, "ok": True}}
        m.save()
        stale_at_apply = []

        def write(status, evaluate):
            self.statuses.append(status)
            for k, v in status.items():
                if v is not None or k == "source_down_since":
                    setattr(m, k, v)

        def decode_apply(snap, source):  # the rules run here, on what was saved
            self.decoded.append((source, snap))
            stale_at_apply.append(rules.stale_roles(m, self.now[0]))

        runner = self.runner(False, write_status=write)
        runner._decode_apply = decode_apply

        async def go():
            task = asyncio.ensure_future(runner.main())
            await self.until(lambda: self.clients and self.clients[0].on_state)
            await asyncio.sleep(0.1)  # the board's first states are still on the way
            self.clients[0].on_state(State(1, 120.0))
            self.clients[0].on_state(State(2, "OK"))
            await self.until(lambda: self.decoded)
            runner.stop()
            await asyncio.wait_for(task, 2)

        with mock.patch.object(worker, "HEARTBEAT", 5):  # as in production: readings apply before the next beat
            asyncio.run(go())
        self.assertEqual(stale_at_apply[0], [])
        for status in self.statuses:
            if status["role_seen"] is not None:
                self.assertEqual(set(status["role_seen"]), {"upper_temp", "alarm"})
        first = next(s for s in self.statuses if s["role_seen"] is not None)
        self.assertEqual(first["source"], ap.ESPHOME)
        self.assertTrue(first["role_seen"]["upper_temp"]["ok"])

    def test_a_restart_with_stored_readings_stays_judged_and_sends_nothing(self):
        # The #463 trap, for "No readings yet": a restart's first status save comes before the board's first
        # states, and the rules run on every save. The stored readings still count, so the verdict never
        # drops to unknown and nothing is pushed.
        from appliances import apply
        from appliances.models import Delivery, Incident

        from .base import GOOD_VALUES

        heater = self.mapping.appliance
        start = time.time()
        self.now[0] = start
        m = self.mapping
        m.approved_at = timezone.now() - timedelta(days=5)
        m.alive_at = start - 40
        m.role_seen = {"upper_temp": {"at": start - 60, "ok": True}, "alarm": {"at": start - 60, "ok": True}}
        m.save()
        apply.apply(heater, ap.Decoded(values=GOOD_VALUES), "esphome", evaluate=False)
        self.assertEqual(rules.evaluate(heater), ap.GOOD)
        events = []  # the worker calls these from threads; the rules run here, in order, on the main thread

        def write(status, evaluate):
            self.statuses.append(status)
            events.append(("status", status))

        def decode_apply(snap, source):
            self.decoded.append((source, snap))
            events.append(("decode", snap))

        runner = self.runner(False, write_status=write)
        runner._decode_apply = decode_apply

        async def go():
            task = asyncio.ensure_future(runner.main())
            await self.until(lambda: self.clients and self.clients[0].on_state)
            await asyncio.sleep(0.1)
            self.clients[0].on_state(State(1, 120.0))
            self.clients[0].on_state(State(2, "OK"))
            await self.until(lambda: self.decoded)
            runner.stop()
            await asyncio.wait_for(task, 2)

        with mock.patch.object(worker, "HEARTBEAT", 5):
            asyncio.run(go())
        self.assertEqual(events[0][0], "status")  # the restart's first save comes before any new reading
        seen = []
        for kind, status in events:
            if kind == "status":
                for k, v in status.items():
                    if v is not None or k == "source_down_since":
                        setattr(m, k, v)
                m.save()
            seen.append((rules.evaluate(heater), type(heater).objects.get(pk=heater.pk).headline))
        self.assertEqual({v for v, _h in seen}, {ap.GOOD}, seen)
        self.assertNotIn(rules.NO_READINGS, {h for _v, h in seen})
        self.assertFalse(Incident.objects.exists())
        self.assertFalse(Delivery.objects.exists())

    def test_a_stalled_stream_is_dropped_and_counts_as_down_since_its_last_message(self):
        fail = [False]
        runner = self.runner(fail)

        async def go():
            task = asyncio.ensure_future(runner.main())
            await self.until(lambda: self.clients and self.clients[0].on_state)
            client = self.clients[0]
            client.on_state(State(1, 120.0))
            client.on_state(State(2, "OK"))
            await self.until(lambda: runner.sources.esphome_connected)
            # Quiet but alive (constant values): the probe is answered and the session stays.
            self.now[0] += 50
            await self.until(lambda: client.probes >= 2)
            await self.until(lambda: runner.esphome_rx == self.now[0])
            self.assertTrue(runner.sources.esphome_connected)
            self.assertEqual(len(self.clients), 1)
            last_rx = self.now[0]
            # Half-open: nothing arrives and the probe goes unanswered.
            client.hang = True
            fail[0] = True
            self.now[0] += 50
            with self.assertLogs(worker.log, "WARNING") as logs:
                await self.until(lambda: len(self.clients) >= 2)
            self.assertIn("stalled", logs.output[0])
            self.assertFalse(runner.sources.esphome_connected)
            self.assertEqual(runner.sources.esphome_down_since, last_rx)
            # Backdated: HA takes over a minute after the last message, not a minute after noticing.
            self.now[0] = last_rx + 61
            await self.until(lambda: runner.sources.active(self.now[0]) == ap.HA
                             and any(s["source"] == ap.HA for s in self.statuses))
            runner.stop()
            await asyncio.wait_for(task, 2)

        asyncio.run(go())

    def test_a_hung_status_save_doesnt_stop_the_heartbeat(self):
        release = threading.Event()
        calls = []

        def write(status, evaluate):
            calls.append(status)
            if len(calls) == 1:
                release.wait(5)

        runner = self.runner(True, write_status=write)

        async def go():
            task = asyncio.ensure_future(runner.main())
            with self.assertLogs(worker.log, "WARNING"):
                await self.until(lambda: len(calls) >= 3)
            self.assertLess(time.monotonic() - runner.beat_at, 1)
            release.set()
            runner.stop()
            await asyncio.wait_for(task, 2)

        try:
            with mock.patch.object(worker, "STATUS_TIMEOUT", 0.05):
                asyncio.run(go())
        finally:
            release.set()


class ManagerTests(TestCase):
    def test_inert_without_mappings(self):
        started = []
        manager = worker.Manager(runner=lambda m: started.append(m))
        manager.sync()
        self.assertEqual(manager.runners, {})

    def test_tick_does_nothing_without_appliances(self):
        with mock.patch("appliances.rules.tick") as rules_tick, mock.patch("appliances.outbox.tick") as outbox_tick, \
                mock.patch("django.db.close_old_connections"):
            worker.Manager(runner=mock.Mock()).once()
            rules_tick.assert_not_called()
            outbox_tick.assert_not_called()
            appliance(connector_install())
            worker.Manager(runner=mock.Mock()).once()
            rules_tick.assert_called_once()
            outbox_tick.assert_called_once()

    def test_runs_one_runner_per_approved_mapping_version(self):
        heater = appliance(connector_install())
        mapping = approved_mapping(heater)
        made = []

        class Fake:
            def __init__(self, m):
                self.version, self.stopped = m.version, False
                self.binding_id = m.binding_id
                made.append(self)

            def start(self):
                pass

            def stop(self):
                self.stopped = True

            def stuck(self):
                return False

        manager = worker.Manager(runner=Fake)
        manager.sync()
        manager.sync()
        self.assertEqual(len(made), 1)
        mapping.version = 2
        mapping.save()
        manager.sync()
        self.assertTrue(made[0].stopped)
        self.assertEqual(len(made), 2)
        # None once it has no connector.
        from appliances import bindings
        bindings.end(heater, bindings.Binding.UNINSTALL)
        manager.sync()
        self.assertTrue(made[1].stopped)
        self.assertEqual(len(made), 2)

    def test_restarts_a_stuck_runner(self):
        heater = appliance(connector_install())
        approved_mapping(heater)
        with mock.patch.object(worker.Runner, "start"):
            manager = worker.Manager()
            manager.sync()
            first = next(iter(manager.runners.values()))
            manager.sync()
            self.assertIs(next(iter(manager.runners.values())), first)
            first.beat_at -= worker.STUCK_AFTER + 1
            with self.assertLogs(worker.log, "WARNING") as logs:
                manager.sync()
        self.assertIn("stuck", logs.output[0])
        self.assertTrue(first._stop.is_set())
        self.assertIsNot(next(iter(manager.runners.values())), first)
