"""Wall screens as announcement speakers (#597): tickets, the speaker socket, delivery and its results."""
import asyncio
import importlib
import json
import shutil
import subprocess
import zoneinfo
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from asgiref.sync import async_to_sync
from channels.testing import WebsocketCommunicator
from django.conf import settings
from django.contrib.sessions.backends.db import SessionStore
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings

from broker.tests.base import open_to_guests
from hub import alerts, screen_speakers as ss, screens
from hub_settings.models import ScreenSpeakerSetting
from hub_settings.speakers import inventory
from wallscreens.tests.rig import Wall
from hub.tests import clocks

# Every test here runs at 23:30 and at 12:00, so one that leans on the time of day fails on every run.
load_tests = clocks.night_and_noon

HUB = "http://testserver:8000"
CLIP = "/speech/clip/" + "a" * 64 + ".mp3?exp=9999999999&sig=" + "b" * 64
PARTS = [{"clip": CLIP, "speech_from": 0.0}]


def headers(session_key=None, origin=HUB):
    out = [(b"origin", origin.encode()), (b"host", b"testserver:8000")]
    if session_key:
        out.append((b"cookie", f"{settings.SESSION_COOKIE_NAME}={session_key}".encode()))
    return out


class TicketTests(TestCase):
    def test_ticket_names_the_screen_for_its_own_session_only(self):
        t = ss.ticket("abc123", "sess-1")
        self.assertEqual(ss.ticket_device(t, "sess-1"), "abc123")
        self.assertIsNone(ss.ticket_device(t, "sess-2"))  # replayed on another session
        self.assertIsNone(ss.ticket_device(t[:-2] + "xx", "sess-1"))  # tampered
        self.assertIsNone(ss.ticket_device("x" * (ss.MAX_TICKET + 1), "sess-1"))
        self.assertIsNone(ss.ticket_device(None, "sess-1"))
        self.assertIsNone(ss.ticket_device(t, ""))
        self.assertEqual(ss.ticket("", "s"), "")
        self.assertEqual(ss.ticket("abc", None), "")

    def test_another_hubs_ticket_is_refused(self):
        with override_settings(SECRET_KEY="the-other-site-" + "k" * 40):
            other = ss.ticket("abc123", "sess-1")
        self.assertIsNone(ss.ticket_device(other, "sess-1"))

    def test_expired_ticket_is_refused(self):
        t = ss.ticket("abc123", "sess-1")
        self.assertIsNone(ss.ticket_device(t, "sess-1", max_age=-1))

    def test_check_in_returns_a_ticket_for_the_session_it_bound(self):
        wall = Wall()
        r = wall.check_in()
        self.assertEqual(r.status_code, 200)
        ticket = r.json()["speaker"]
        self.assertEqual(ss.ticket_device(ticket, wall.session_key), wall.id)
        self.assertTrue(ss.bound(wall.session_key, wall.id))
        self.assertFalse(ss.bound("someone-else", wall.id))
        # Nothing in the check-in log line or the screen's row holds the ticket.
        self.assertNotIn(ticket, json.dumps(list(wall.screen.__class__.objects.values()), default=str), "ticket stored")


class OfflineReasonTests(TestCase):
    def setUp(self):
        screens.reset()
        ss.reset()
        self.addCleanup(screens.reset)
        self.addCleanup(ss.reset)

    def test_reasons(self):
        wall = Wall()
        self.assertEqual(ss.offline_reason(wall.id, "1.18"), ss.OFFLINE)  # no page at all
        wall.check_in()
        wall.connect()
        self.assertEqual(ss.offline_reason(wall.id, "1.18"), ss.OLD_KIOSK)
        self.assertEqual(ss.offline_reason(wall.id, ""), ss.OLD_KIOSK_UNKNOWN)
        self.assertEqual(ss.offline_reason(wall.id, "garbage"), ss.OLD_KIOSK_UNKNOWN)
        self.assertEqual(ss.offline_reason(wall.id, "1.24"), ss.OFFLINE)
        self.assertEqual(ss.offline_reason(wall.id, "2.0"), ss.OFFLINE)

    def test_rows_and_labels(self):
        great = Wall("Great room")
        Wall("Wall screen")
        lobby = Wall("Lobby Screen")
        lobby.screen.__class__.objects.filter(pk=lobby.screen.pk).update(app_version="1.18")
        lobby.check_in()  # stores 1.18 again (the rig's version)
        lobby.connect()
        ss.mark("chan.great", great.id, "k")
        rows = {r.name: r for r in inventory.screen_rows()}
        self.assertEqual(inventory.name_label(rows["Great room"]), "Great room (Wall screen)")
        self.assertEqual(inventory.label(rows["Great room"]), "Great room (Wall screen)")
        self.assertEqual(inventory.name_label(rows["Wall screen"]), "Wall screen")
        self.assertEqual(inventory.name_label(rows["Lobby Screen"]), "Lobby Screen")
        self.assertEqual(inventory.label(rows["Wall screen"]), "Wall screen - offline")
        ss.unmark("chan.great")
        great_row = inventory.screen_rows([great.id])[0]
        self.assertEqual(inventory.label(great_row), "Great room (Wall screen) - offline")
        self.assertTrue(rows["Lobby Screen"].needs_update)
        self.assertEqual((rows["Lobby Screen"].reason, rows["Lobby Screen"].version), (ss.OLD_KIOSK, "1.18"))
        self.assertFalse(rows["Wall screen"].needs_update)
        self.assertEqual(rows["Great room"].native_id, "display:" + great.id)


class QuietTests(SimpleTestCase):
    """#602: a screen's quiet hours are the hub's shared ones (quiet_hours.Checker), in the hub's zone (both
    sites), and the page is told when they begin so no new speech starts past the boundary."""

    def checker(self, tz, window):
        from hub import quiet_hours

        return quiet_hours.Checker(window, tz)

    def at(self, tz, hh, mm, ss_=0):
        return datetime(2026, 12, 15, hh, mm, ss_, tzinfo=tz).astimezone(timezone.utc)

    def test_both_sites(self):
        night = (23 * 60, 6 * 60)
        for tz in (zoneinfo.ZoneInfo("America/Los_Angeles"), timezone(-timedelta(hours=7))):
            with self.subTest(tz=str(tz)):
                c = self.checker(tz, night)
                for when, quiet in (((23, 30), True), ((5, 59), True), ((6, 0), False), ((22, 59), False)):
                    with mock.patch("django.utils.timezone.now", return_value=self.at(tz, *when)):
                        self.assertEqual(c(), quiet, when)
                self.assertIsNone(c.starts_in(self.at(tz, 23, 30)))
                self.assertAlmostEqual(c.starts_in(self.at(tz, 22, 59, 30)), 30.0, places=3)
                self.assertAlmostEqual(c.starts_in(self.at(tz, 6, 0)), 17 * 3600, places=3)

    def test_the_shared_fallback_applies_to_screens_too(self):
        from hub import quiet_hours

        tz = zoneinfo.ZoneInfo("America/Los_Angeles")
        with mock.patch("display.schedule.window", return_value=None), \
                mock.patch("hub.quiet_hours.site_tz", return_value=tz), \
                mock.patch("django.utils.timezone.now", return_value=self.at(tz, 23, 30)):
            self.assertTrue(quiet_hours.checker()())  # 22:00-07:00 when Dark overnight is off

    def test_a_zero_length_window_never_starts(self):
        c = self.checker(timezone.utc, (60, 60))
        self.assertIsNone(c.starts_in(self.at(timezone.utc, 0, 30)))

    def test_state_reads_the_clock_once(self):
        from hub import quiet_hours

        start = self.at(timezone.utc, 22, 0)
        clock = mock.Mock(side_effect=[start - timedelta(milliseconds=50), start + timedelta(milliseconds=50)])
        c = quiet_hours.Checker((22 * 60, 7 * 60), timezone.utc, clock=clock)
        quiet, starts_in = c.state()
        self.assertEqual(clock.call_count, 1)
        self.assertFalse(quiet)
        self.assertAlmostEqual(starts_in, 0.05, places=3)
        self.assertEqual(c.state(), (True, None))  # the next sample is past the start

    def test_ack_wait(self):
        self.assertEqual(ss.ack_wait(0), ss.ACK_BASE)
        self.assertEqual(ss.ack_wait(1.5), ss.ACK_BASE + 1.5)

    def test_version(self):
        self.assertEqual(ss.parse_version("1.24"), (1, 24))
        self.assertEqual(ss.parse_version("1.9-debug"), (1, 9))
        self.assertIsNone(ss.parse_version(""))


class SpeakerSocketTests(TransactionTestCase):
    """The real consumer: who may become a screen's speaker, and what a speak becomes."""

    def setUp(self):
        import BlackDiamondHub.asgi as asgi

        open_to_guests(self)
        self.application = importlib.reload(asgi).application
        self.addCleanup(setattr, alerts, "_loop", None)
        screens.reset()
        ss.reset()
        self.addCleanup(screens.reset)
        self.addCleanup(ss.reset)
        self.wall = Wall("Great room")
        r = self.wall.check_in()
        self.ticket = r.json()["speaker"]
        for name, value in (("volume", mock.Mock(return_value=55)),):
            p = mock.patch.object(ss, name, value)
            p.start()
            self.addCleanup(p.stop)

    def socket(self, session_key=None, origin=HUB):
        return WebsocketCommunicator(self.application, "/ws/hub/alerts/", headers=headers(session_key, origin))

    async def claimed(self, comm, ticket=None, audio=1):
        self.assertTrue((await comm.connect())[0])
        await comm.send_json_to({"type": "hello", "screen": None, "kiosk": True, "w": 1920, "h": 1080})
        msg = {"type": "speaker", "ticket": ticket or self.ticket}
        if audio is not None:
            msg["audio"] = audio
        await comm.send_json_to(msg)
        for _ in range(5):
            got = await comm.receive_json_from(timeout=3)
            if got.get("type") == "speaker":
                return got["ok"]
        self.fail("no speaker reply")

    async def speak(self, wait=3.0, quiet=None, volume=None):
        fut = await asyncio.to_thread(ss.start, self.wall.id, PARTS, wait, quiet, volume)
        return asyncio.wrap_future(fut)

    async def next_of(self, comm, kind, timeout=3):
        for _ in range(10):
            got = await comm.receive_json_from(timeout=timeout)
            if got.get("type") == kind:
                return got
        self.fail(f"no {kind}")

    def test_enrolled_guest_kiosk_plays_and_acks(self):
        async def run():
            comm = self.socket(self.wall.session_key)
            self.assertTrue(await self.claimed(comm))
            self.assertTrue(ss.online(self.wall.id))
            result = await self.speak()
            speak = await self.next_of(comm, "speak")
            self.assertEqual((speak["volume"], speak["parts"]), (55, PARTS))
            self.assertNotIn("quiet_in_ms", speak)
            self.assertLessEqual(speak["start_within"], 2000)
            await comm.send_json_to({"type": "spoke", "id": speak["id"], "result": "started"})
            out = await result
            await comm.disconnect()
            return out

        self.assertEqual(async_to_sync(run)(), ("played", ""))
        self.assertFalse(ss.online(self.wall.id))

    def test_a_calls_volume_caps_the_screens_own(self):
        """#606 / #605 item 2: a screen plays at min(the call's volume, its Pop-up sound volume, 55 here); a
        call with no volume keeps the screen's."""

        async def run():
            comm = self.socket(self.wall.session_key)
            self.assertTrue(await self.claimed(comm))
            out = {}
            for given in (30, 90, None, 0):
                result = await self.speak(volume=given)
                if given == 0:
                    out[given] = await result
                    continue
                speak = await self.next_of(comm, "speak")
                out[given] = speak["volume"]
                await comm.send_json_to({"type": "spoke", "id": speak["id"], "result": "started"})
                await result
            await comm.disconnect()
            return out

        self.assertEqual(async_to_sync(run)(), {30: 30, 90: 55, None: 55, 0: ("unsupported", ss.VOLUME_0)})

    def test_who_may_not_claim(self):
        async def run():
            out = {}
            # An app port's origin (cookies aren't port-isolated).
            out["app origin"] = await self.claimed(self.socket(self.wall.session_key, "http://testserver:9101"))
            # A plain browser: no session bound to the screen, holding a copied ticket.
            out["other session"] = await self.claimed(self.socket(None))
            # A page that can't report its audio (no BDHDisplay.audioBusy).
            out["no audio"] = await self.claimed(self.socket(self.wall.session_key), audio=None)
            # A made-up ticket, or another screen's.
            out["forged"] = await self.claimed(self.socket(self.wall.session_key), ticket="x" * 40)
            other = await asyncio.to_thread(Wall, "Other")
            out["other screen"] = await self.claimed(self.socket(self.wall.session_key),
                                                     ticket=ss.ticket(other.id, self.wall.session_key))
            return out

        self.assertEqual(async_to_sync(run)(), dict.fromkeys(
            ("app origin", "other session", "no audio", "forged", "other screen"), False))
        self.assertFalse(ss.online(self.wall.id))

    def test_newest_socket_wins_and_a_stale_reply_is_ignored(self):
        async def run():
            old, new = self.socket(self.wall.session_key), self.socket(self.wall.session_key)
            self.assertTrue(await self.claimed(old))
            self.assertTrue(await self.claimed(new))
            result = await self.speak()
            speak = await self.next_of(new, "speak")
            self.assertTrue(await old.receive_nothing(timeout=0.2))
            # The old socket answering for the new one's request changes nothing.
            await old.send_json_to({"type": "spoke", "id": speak["id"], "result": "started"})
            await asyncio.sleep(0.2)
            self.assertFalse(result.done())
            await new.send_json_to({"type": "spoke", "id": speak["id"], "result": "busy"})
            out = await result
            # A late reply for a request nobody waits for is ignored.
            await new.send_json_to({"type": "spoke", "id": speak["id"], "result": "started"})
            for c in (old, new):
                await c.disconnect()
            return out

        self.assertEqual(async_to_sync(run)(), ("failed", ss.BUSY))

    def test_no_answer_is_a_timeout_and_the_page_is_told_to_drop_it(self):
        async def run():
            comm = self.socket(self.wall.session_key)
            self.assertTrue(await self.claimed(comm))
            result = await self.speak(wait=0.5)
            speak = await self.next_of(comm, "speak")
            out = await result
            cancel = await self.next_of(comm, "speak_cancel")
            await comm.disconnect()
            return out, cancel, speak["id"]

        out, cancel, rid = async_to_sync(run)()
        self.assertEqual(out, ("failed", ss.TIMEOUT))
        self.assertEqual(cancel, {"type": "speak_cancel", "id": rid})
        self.assertEqual(ss._pending, {})

    def test_disconnect_while_waiting_is_gone(self):
        async def run():
            comm = self.socket(self.wall.session_key)
            self.assertTrue(await self.claimed(comm))
            result = await self.speak()
            await self.next_of(comm, "speak")
            await comm.disconnect()
            return await result

        self.assertEqual(async_to_sync(run)(), ("failed", ss.GONE))

    def test_signed_out_between_send_and_ack_is_gone(self):
        async def run():
            comm = self.socket(self.wall.session_key)
            self.assertTrue(await self.claimed(comm))
            result = await self.speak()
            speak = await self.next_of(comm, "speak")
            await asyncio.to_thread(lambda: SessionStore(self.wall.session_key).delete())
            await comm.send_json_to({"type": "spoke", "id": speak["id"], "result": "started"})
            out = await result
            await comm.disconnect()
            return out

        self.assertEqual(async_to_sync(run)(), ("failed", ss.GONE))

    def test_state_is_read_at_the_send_point(self):
        """Volume 0, quiet hours (the caller's shared check) or the switch, changed after the job was planned:
        nothing is sent."""

        async def run():
            comm = self.socket(self.wall.session_key)
            self.assertTrue(await self.claimed(comm))
            out = {}
            ss.volume.return_value = 0
            out["volume"] = await (await self.speak())
            ss.volume.return_value = 55
            out["quiet"] = await (await self.speak(quiet=lambda: True))
            await asyncio.to_thread(ScreenSpeakerSetting.objects.create, public_id=self.wall.id, enabled=False)
            out["off"] = await (await self.speak())
            self.assertTrue(await comm.receive_nothing(timeout=0.2))
            await comm.disconnect()
            return out

        self.assertEqual(async_to_sync(run)(), {"volume": ("unsupported", ss.VOLUME_0),
                                                "quiet": ("quiet", ss.QUIET),
                                                "off": ("unsupported", ss.SWITCHED_OFF)})

    def test_quiet_window_starting_soon_is_sent_with_the_page_deadline(self):
        from hub import quiet_hours

        start = datetime(2026, 12, 15, 22, 0, tzinfo=timezone.utc)
        quiet = quiet_hours.Checker((22 * 60, 7 * 60), timezone.utc, clock=lambda: start - timedelta(seconds=2))

        async def run():
            comm = self.socket(self.wall.session_key)
            self.assertTrue(await self.claimed(comm))
            result = await self.speak(wait=3.0, quiet=quiet)
            speak = await self.next_of(comm, "speak")
            await comm.send_json_to({"type": "spoke", "id": speak["id"], "result": "quiet"})
            out = await result
            await comm.disconnect()
            return speak, out

        speak, out = async_to_sync(run)()
        self.assertEqual(speak["quiet_in_ms"], 2000)
        self.assertEqual(out, ("quiet", ss.QUIET))

    def test_the_boundary_crossed_during_the_send_check_still_carries_a_deadline(self):
        # The clock crosses 22:00 between reads. One sample per check: either quiet (nothing sent) or a speak
        # with the deadline; never "not quiet" from before 22:00 and "no start ahead" from after it.
        from hub import quiet_hours

        start = datetime(2026, 12, 15, 22, 0, tzinfo=timezone.utc)
        reads = iter([start - timedelta(milliseconds=50)])
        quiet = quiet_hours.Checker((22 * 60, 7 * 60), timezone.utc,
                                    clock=lambda: next(reads, start + timedelta(milliseconds=50)))

        async def run():
            comm = self.socket(self.wall.session_key)
            self.assertTrue(await self.claimed(comm))
            result = await self.speak(wait=3.0, quiet=quiet)
            speak = await self.next_of(comm, "speak")
            await comm.send_json_to({"type": "spoke", "id": speak["id"], "result": "quiet"})
            await result
            await comm.disconnect()
            return speak

        speak = async_to_sync(run)()
        self.assertEqual(speak.get("quiet_in_ms"), 50)
        # And once past it, nothing goes out at all.
        out = async_to_sync(self._speak_only)(quiet)
        self.assertEqual(out, ("quiet", ss.QUIET))

    async def _speak_only(self, quiet):
        comm = self.socket(self.wall.session_key)
        self.assertTrue(await self.claimed(comm))
        out = await (await self.speak(wait=3.0, quiet=quiet))
        self.assertTrue(await comm.receive_nothing(timeout=0.2))
        await comm.disconnect()
        return out

    def test_full_pending_table_is_busy_hub(self):
        async def run():
            comm = self.socket(self.wall.session_key)
            self.assertTrue(await self.claimed(comm))
            with mock.patch.object(ss, "MAX_PENDING", 0):
                out = await (await self.speak())
            await comm.disconnect()
            return out

        self.assertEqual(async_to_sync(run)(), ("failed", ss.BUSY_HUB))

    def test_unknown_page_result_is_error(self):
        async def run():
            comm = self.socket(self.wall.session_key)
            self.assertTrue(await self.claimed(comm))
            result = await self.speak()
            speak = await self.next_of(comm, "speak")
            await comm.send_json_to({"type": "spoke", "id": speak["id"], "result": "played-ish"})
            out = await result
            await comm.disconnect()
            return out

        self.assertEqual(async_to_sync(run)(), ("failed", ss.ERROR))

    def test_non_string_page_result_is_error_and_the_socket_lives_on(self):
        async def run():
            comm = self.socket(self.wall.session_key)
            self.assertTrue(await self.claimed(comm))
            out = []
            for bad in (["started"], {"started": 1}, 1, None, True):
                result = await self.speak()
                speak = await self.next_of(comm, "speak")
                await comm.send_json_to({"type": "spoke", "id": speak["id"], "result": bad})
                out.append(await result)
            # The same socket still claims, speaks and acks.
            self.assertTrue(ss.online(self.wall.id))
            result = await self.speak()
            speak = await self.next_of(comm, "speak")
            await comm.send_json_to({"type": "spoke", "id": speak["id"], "result": "started"})
            out.append(await result)
            await comm.disconnect()
            return out

        self.assertEqual(async_to_sync(run)(), [("failed", ss.ERROR)] * 5 + [("played", "")])

    def test_no_socket_or_no_loop_is_offline(self):
        self.assertIsNone(ss.start(self.wall.id, PARTS, 1.0))  # no page ever connected: no web loop
        self.assertEqual(async_to_sync(ss.screen_speak)(self.wall.id, PARTS, 1.0), ("offline", ss.OFFLINE))

class SpeakerPageTests(SimpleTestCase):
    """hub/static/hub/speaker.js under a fake clock, fake audio and a fake kiosk bridge (speaker_harness.js)."""

    TICKET = "t" * 40
    CHIME = "/speech/clip/" + "c" * 64 + ".mp3?exp=9999999999&sig=" + "d" * 64

    def setUp(self):
        if not shutil.which("node"):
            self.skipTest("node is not installed")

    def run_page(self, steps, top=True, kiosk=True):
        here = Path(__file__).resolve()
        scenario = {"top": top, "kiosk": kiosk, "steps": steps}
        out = subprocess.run(["node", str(here.with_name("speaker_harness.js")),
                              str(here.parents[1] / "static" / "hub" / "speaker.js")],
                             input=json.dumps(scenario), capture_output=True, text=True, timeout=30, check=True)
        return json.loads(out.stdout)

    def speak(self, parts=None, rid="r" * 16, **kw):
        return {"msg": {"type": "speak", "id": rid, "volume": 70, "start_within": 8000,
                        "parts": parts or [{"clip": CLIP, "speech_from": 0.0}], **kw}}

    def results(self, got):
        return [m["result"] for _n, m in got["sent"] if m["type"] == "spoke"]

    def two_parts(self):
        return [{"clip": self.CHIME, "speech_from": None}, {"clip": CLIP, "speech_from": 0.0}]

    def test_claims_only_from_a_top_level_kiosk_page(self):
        claim = [[1, {"type": "speaker", "ticket": self.TICKET, "audio": 1}]]
        self.assertEqual(self.run_page([{"ticket": self.TICKET}, {"attach": 1}])["sent"], claim)
        self.assertEqual(self.run_page([{"attach": 1}, {"ticket": self.TICKET}])["sent"], claim)
        self.assertEqual(self.run_page([{"attach": 1}, {"ticket": self.TICKET}], kiosk=False)["sent"], [])
        self.assertFalse(self.run_page([{"attach": 1}], top=False)["defined"])  # an iframe: nothing at all
        self.assertEqual(self.run_page([{"attach": 1}, {"ticket": "short"}, {"ticket": "x y" * 10}])["sent"], [])
        # A reconnect claims again on the new socket.
        got = self.run_page([{"ticket": self.TICKET}, {"attach": 1}, {"attach": 0}, {"attach": 1}])
        self.assertEqual([n for n, _m in got["sent"]], [1, 2])

    def test_started_is_sent_once_the_speech_is_playing(self):
        got = self.run_page([{"attach": 1}, self.speak(), {"audio": 0, "ev": "playing", "time": 0.0},
                             {"audio": 0, "ev": "timeupdate", "time": 0.5}])
        self.assertEqual(self.results(got), ["started"])
        self.assertEqual(got["audio"][0]["volume"], 0.7)
        self.assertEqual(got["audio"][0]["played"], 1)

    def test_a_chime_playing_is_not_started(self):
        steps = [{"attach": 1}, self.speak(self.two_parts()), {"audio": 0, "ev": "loadedmetadata", "duration": 1.0},
                 {"audio": 0, "ev": "playing", "time": 0.2}, {"at": 900}]
        got = self.run_page(steps)
        self.assertEqual(self.results(got), [])
        self.assertEqual(got["audio"][1]["played"], 0)
        # The chime ends; after the gap the speech plays and starts.
        got = self.run_page(steps + [{"audio": 0, "ev": "ended"}, {"at": 1300},
                                     {"audio": 1, "ev": "playing", "time": 0.0}])
        self.assertEqual(self.results(got), ["started"])
        # Joined audio: the speech starts at speech_from inside the one clip.
        joined = [{"clip": CLIP, "speech_from": 1.5}]
        got = self.run_page([{"attach": 1}, self.speak(joined), {"audio": 0, "ev": "playing", "time": 0.0},
                             {"audio": 0, "ev": "timeupdate", "time": 1.0}])
        self.assertEqual(self.results(got), [])
        got = self.run_page([{"attach": 1}, self.speak(joined), {"audio": 0, "ev": "playing", "time": 0.0},
                             {"audio": 0, "ev": "timeupdate", "time": 1.6}])
        self.assertEqual(self.results(got), ["started"])

    def test_chime_ok_then_speech_fails(self):
        got = self.run_page([{"attach": 1}, self.speak(self.two_parts()),
                             {"audio": 0, "ev": "loadedmetadata", "duration": 1.0}, {"audio": 0, "ev": "ended"},
                             {"at": 1300}, {"audio": 1, "ev": "error"}])
        self.assertEqual(self.results(got), ["error"])
        got = self.run_page([{"attach": 1}, {"reject": 0}, self.speak()])
        self.assertEqual(self.results(got), ["error"])

    def test_busy(self):
        # At receipt.
        got = self.run_page([{"attach": 1}, {"busy": {"talk": True}}, self.speak()])
        self.assertEqual((self.results(got), got["audio"]), (["busy"], []))
        # During the chime, before the speech: the event stops it and nothing else plays.
        got = self.run_page([{"attach": 1}, self.speak(self.two_parts()),
                             {"audio": 0, "ev": "loadedmetadata", "duration": 1.0},
                             {"audio": 0, "ev": "playing", "time": 0.1}, {"busyEvent": {"conversation": True}},
                             {"at": 5000}, {"playing": 1}])
        self.assertEqual(self.results(got), ["busy"])
        self.assertEqual([a["paused"] for a in got["audio"]], [True, True])
        self.assertEqual(got["playing"], [False])
        # Busy by the time the next part would play (the event was missed): busy, not played.
        got = self.run_page([{"attach": 1}, self.speak(self.two_parts()),
                             {"audio": 0, "ev": "loadedmetadata", "duration": 1.0}, {"busy": {"talk": True}},
                             {"audio": 0, "ev": "ended"}, {"at": 1300}])
        self.assertEqual((self.results(got), got["audio"][1]["played"]), (["busy"], 0))
        # After the speech started: it stops, and nothing more is sent.
        got = self.run_page([{"attach": 1}, self.speak(), {"audio": 0, "ev": "playing", "time": 0.0},
                             {"busyEvent": {"talk": True}}])
        self.assertEqual(self.results(got), ["started"])
        self.assertTrue(got["audio"][0]["paused"])

    def test_no_late_start(self):
        got = self.run_page([{"attach": 1}, self.speak(start_within=3000), {"at": 3001},
                             {"audio": 0, "ev": "playing", "time": 0.0}])
        self.assertEqual(self.results(got), ["error"])
        self.assertTrue(got["audio"][0]["paused"])

    def test_quiet_window(self):
        # The window begins before the speech could start (a 1 s chime + gap, 1 s away): quiet, nothing plays.
        got = self.run_page([{"attach": 1}, self.speak(self.two_parts(), quiet_in_ms=1000),
                             {"audio": 0, "ev": "loadedmetadata", "duration": 1.0}])
        self.assertEqual((self.results(got), got["audio"][0]["played"]), (["quiet"], 0))
        # It begins during the chime: the chime stops and the speech never starts.
        got = self.run_page([{"attach": 1}, self.speak(self.two_parts(), quiet_in_ms=2000), {"at": 0},
                             {"audio": 0, "ev": "loadedmetadata", "duration": 0.5},
                             {"audio": 0, "ev": "playing", "time": 0.0}, {"at": 2000}])
        self.assertEqual(self.results(got), ["quiet"])
        # Speech that already started finishes.
        got = self.run_page([{"attach": 1}, self.speak(quiet_in_ms=500), {"audio": 0, "ev": "playing", "time": 0.0},
                             {"at": 600}])
        self.assertEqual(self.results(got), ["started"])
        self.assertFalse(got["audio"][0]["paused"])

    def test_deadlines_hold_when_media_events_beat_the_timers(self):
        """The overdue timers haven't run yet (a busy page) but the media events have: the clock decides."""
        # Quiet window passed, the speech is seen playing: quiet, stopped, never 'started'.
        got = self.run_page([{"attach": 1}, self.speak(quiet_in_ms=500), {"clock": 600},
                             {"audio": 0, "ev": "playing", "time": 0.0}])
        self.assertEqual(self.results(got), ["quiet"])
        self.assertTrue(got["audio"][0]["paused"])
        # start_within passed: error, never a late 'started'.
        got = self.run_page([{"attach": 1}, self.speak(start_within=3000), {"clock": 3001},
                             {"audio": 0, "ev": "timeupdate", "time": 0.2}])
        self.assertEqual(self.results(got), ["error"])
        self.assertTrue(got["audio"][0]["paused"])
        # A stalled chime ends after the window began: the speech part never plays.
        got = self.run_page([{"attach": 1}, self.speak(self.two_parts(), quiet_in_ms=3000),
                             {"audio": 0, "ev": "loadedmetadata", "duration": 1.0},
                             {"audio": 0, "ev": "playing", "time": 0.0}, {"clock": 2800},
                             {"audio": 0, "ev": "ended"}, {"clock": 3200}, {"at": 3200}])
        self.assertEqual((self.results(got), got["audio"][1]["played"]), (["quiet"], 0))
        # The gap timer plays the speech in time, then its 'playing' arrives after the window began.
        got = self.run_page([{"attach": 1}, self.speak(self.two_parts(), quiet_in_ms=5000),
                             {"audio": 0, "ev": "loadedmetadata", "duration": 1.0},
                             {"audio": 0, "ev": "playing", "time": 0.0}, {"clock": 4500},
                             {"audio": 0, "ev": "ended"}, {"at": 4800}, {"clock": 5100},
                             {"audio": 1, "ev": "playing", "time": 0.0}])
        self.assertEqual((self.results(got), got["audio"][1]["played"]), (["quiet"], 1))
        self.assertTrue(got["audio"][1]["paused"])

    def test_joined_clip_needs_a_margin_before_a_deadline(self):
        joined = [{"clip": CLIP, "speech_from": 1.5}]
        # Speech due at 1.5 s, window at 2 s: within the 1 s margin, so nothing plays.
        got = self.run_page([{"attach": 1}, self.speak(joined, quiet_in_ms=2000)])
        self.assertEqual((self.results(got), got["audio"][0]["played"]), (["quiet"], 0))
        got = self.run_page([{"attach": 1}, self.speak(joined, start_within=2000)])
        self.assertEqual((self.results(got), got["audio"][0]["played"]), (["error"], 0))
        # With room to spare it plays and starts.
        got = self.run_page([{"attach": 1}, self.speak(joined, quiet_in_ms=3000),
                             {"audio": 0, "ev": "playing", "time": 0.0}, {"clock": 1600},
                             {"audio": 0, "ev": "timeupdate", "time": 1.6}])
        self.assertEqual(self.results(got), ["started"])
        # The clip stalled and its speech is reached after the window began: stopped, quiet.
        got = self.run_page([{"attach": 1}, self.speak(joined, quiet_in_ms=3000),
                             {"audio": 0, "ev": "playing", "time": 0.0}, {"clock": 3100},
                             {"audio": 0, "ev": "timeupdate", "time": 1.6}])
        self.assertEqual(self.results(got), ["quiet"])
        self.assertTrue(got["audio"][0]["paused"])

    def test_cancel_and_socket_loss_drop_it_silently(self):
        got = self.run_page([{"attach": 1}, self.speak(), {"msg": {"type": "speak_cancel", "id": "r" * 16}},
                             {"audio": 0, "ev": "playing", "time": 0.0}, {"at": 9000}])
        self.assertEqual(self.results(got), [])
        got = self.run_page([{"attach": 1}, self.speak(), {"attach": 0}, {"attach": 1},
                             {"audio": 0, "ev": "playing", "time": 0.0}, {"at": 9000}])
        self.assertEqual(got["sent"], [])

    def test_a_newer_request_replaces_one_waiting(self):
        got = self.run_page([{"attach": 1}, self.speak(rid="a" * 16), self.speak(rid="b" * 16),
                             {"audio": 1, "ev": "playing", "time": 0.0}])
        self.assertEqual([(m["id"], m["result"]) for _n, m in got["sent"]],
                         [("a" * 16, "error"), ("b" * 16, "started")])

    def test_only_signed_clip_paths_play(self):
        bad = ["http://evil/speech/clip/" + "a" * 64 + ".mp3?exp=1&sig=" + "b" * 64,
               "/speech/clip/" + "a" * 64 + ".mp3",
               "/apps/x/_raw/a.mp3",
               CLIP + "&x=1"]
        for clip in bad:
            with self.subTest(clip):
                got = self.run_page([{"attach": 1}, self.speak([{"clip": clip, "speech_from": 0.0}])])
                self.assertEqual((self.results(got), got["audio"]), (["error"], []))
        got = self.run_page([{"attach": 1}, self.speak([{"clip": CLIP, "speech_from": None}])])  # no speech part
        self.assertEqual((self.results(got), got["audio"]), (["error"], []))
        got = self.run_page([{"attach": 1}, {"msg": {"type": "speak", "id": "<x>", "parts": []}}])
        self.assertEqual(got["sent"], [])
