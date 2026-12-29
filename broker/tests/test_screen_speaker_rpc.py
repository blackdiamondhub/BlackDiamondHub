"""Wall screens through the broker (#597): which apps are offered them, and the allowlisted apps' alerts
staying silent so an announcement can't play twice on a screen. Callers are real installs with real tokens."""
import base64
from unittest import mock

from broker import grants as g
from hub import screen_speakers
from hub_settings.speakers import inventory
from wallscreens.tests.rig import Wall

from .test_rpc import RpcTestCase
from .base import make_install
from hub.tests import clocks

# Every test here runs at 23:30 and at 12:00, so one that leans on the time of day fails on every run.
load_tests = clocks.night_and_noon

SPEAKS = [g.ALERTS, g.SPEAKERS]
MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + (b"\xff\xf3\x84\xc0" + bytes(188)) * 50


class ScreenSpeakerRpcTests(RpcTestCase):
    def setUp(self):
        super().setUp()
        screen_speakers.reset()
        self.addCleanup(screen_speakers.reset)
        self.wall = Wall("Great room")
        screen_speakers.mark("chan.x", self.wall.id, "k")
        self.screen = "display:" + self.wall.id
        self.smarthq = make_install("smarthq", requested=SPEAKS, upstream="http://127.0.0.1:9211")
        self.announcements = make_install("announcements", requested=SPEAKS, upstream="http://127.0.0.1:9212")
        self.timers = make_install("timers", requested=SPEAKS, upstream="http://127.0.0.1:9213")
        self.radio = make_install("radio", requested=[g.SPEAKERS], upstream="http://127.0.0.1:9214")
        self.door_watch = make_install("door_watch", requested=SPEAKS, upstream="http://127.0.0.1:9215")
        for target, value in (("hub.screen_speakers.volume", 70),):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(inventory, "_safe_refresh")
        patcher.start()
        self.addCleanup(patcher.stop)

    def listed(self, install):
        return [i for i, _label in self.ok("speakers.list", {}, install=install)]

    def test_who_is_offered_screens(self):
        self.assertEqual(inventory.SCREEN_SPEAKER_APPS, frozenset({"smarthq", "announcements", "door_watch"}))
        for install, offered in ((self.smarthq, True), (self.announcements, True), (self.door_watch, True),
                                 (self.radio, True), (self.timers, False)):
            with self.subTest(install.app_id):
                self.assertEqual(self.screen in self.listed(install), offered)
                devices = [d["id"] for d in self.ok("speakers.devices", {}, install=install)]
                self.assertEqual(self.screen in devices, offered)
        # The caller is per request: a refused app's call doesn't leak into the next one.
        self.assertIn(self.screen, self.listed(self.smarthq))
        self.assertIsNone(inventory.caller.get())

    def test_screens_come_first_through_the_broker(self):
        # #601: every app gets the wall screens at the top, the other speakers in their usual order.
        from hub_settings.test_speaker_order import OTHERS, assert_screens_first, make_mixed

        make_mixed()
        attic = "display:" + Wall("Attic").id
        for install in (self.announcements, self.smarthq, self.radio):
            with self.subTest(install.app_id):
                assert_screens_first(self, self.listed(install), [attic, self.screen])
                assert_screens_first(self, [d["id"] for d in self.ok("speakers.devices", {}, install=install)],
                                         [attic, self.screen])
        # An app that isn't offered screens sees the same order without them.
        self.assertEqual(self.listed(self.timers), OTHERS)

    def test_an_app_that_speaks_through_alerts_cant_target_a_screen(self):
        start = mock.Mock(side_effect=AssertionError("sent to a screen"))
        # Noon: at night play() refuses before it looks at the speakers (next test).
        with clocks.frozen_at(12), mock.patch("hub.screen_speakers.start", start), \
                mock.patch("bdh_sdk.speakers.ha_tts_audio", return_value=(MP3, "audio/mpeg")):
            self.assertEqual(self.ok("speakers.announce", {"message": "Hi", "speakers": [self.screen],
                                                           "detail": True}, install=self.timers),
                             {self.screen: "unsupported"})
            self.refused("speakers.announce", {"message": "Hi", "speakers": [self.screen]}, install=self.timers,
                         code="announce_error", status=500)
            played = self.ok("speakers.play", {"audio": base64.b64encode(MP3).decode(), "speakers": [self.screen],
                                               "detail": True}, install=self.timers)
            self.assertEqual(played,
                             {self.screen: "unsupported"})
        start.assert_not_called()

    def test_a_screen_only_play_at_night_is_refused_like_any_speaker(self):
        # #602: screens follow the hub's night rule for play() like Sonos and Alexa; night=True plays anyway.
        start = mock.Mock(return_value=None)
        audio = base64.b64encode(MP3).decode()
        with clocks.frozen_at(23, 30), mock.patch("hub.screen_speakers.start", start):
            for install in (self.timers, self.announcements):
                with self.subTest(install.app_id):
                    self.refused("speakers.play", {"audio": audio, "speakers": [self.screen]}, install=install,
                                 code="announce_error", status=500)
        start.assert_not_called()

    def test_allowlisted_alerts_are_silenced(self):
        alert = {"key": "done", "title": "Washer", "message": "Done", "speak": "The washer is done",
                 "resound": True}
        installs = {"smarthq": self.smarthq, "announcements": self.announcements, "door_watch": self.door_watch}
        # Every app offered the screens, so one added to the list can't chime twice (#606: door_watch).
        self.assertEqual(set(installs), set(inventory.SCREEN_SPEAKER_APPS))
        for install in installs.values():
            with self.subTest(install.app_id):
                with mock.patch("bdh_sdk.alerts.push") as push:
                    self.ok("alerts.push", {**alert, "app": install.app_id, "sound": "/static/speech.mp3"},
                            install=install)
                sent = push.call_args.args[0]
                self.assertEqual((sent.speak, sent.resound, sent.sound), ("", False, None))
                with mock.patch("bdh_sdk.alerts.push") as push:
                    self.ok("alerts.push", {**alert, "app": install.app_id, "sound": "soft-bell"}, install=install)
                sent = push.call_args.args[0]
                self.assertEqual((sent.speak, sent.resound, sent.sound), ("", False, "soft-bell"))
        # Everyone else's alerts are untouched.
        with mock.patch("bdh_sdk.alerts.push") as push:
            self.ok("alerts.push", {**alert, "app": "timers", "sound": "/static/ring.mp3"}, install=self.timers)
        sent = push.call_args.args[0]
        self.assertEqual((sent.speak, sent.resound, sent.sound),
                         ("The washer is done", True, "/apps/timers/_raw/static/ring.mp3"))

    def test_allowlisted_app_announces_on_the_screen(self):
        start = mock.Mock(return_value=None)  # no web loop here: the screen reports offline
        with mock.patch("hub.screen_speakers.start", start), \
                mock.patch("bdh_sdk.speakers.ha_tts_audio", return_value=(MP3, "audio/mpeg")):
            result = self.ok("speakers.announce", {"message": "Hi", "speakers": [self.screen], "detail": True},
                             install=self.announcements)
        self.assertEqual(result, {self.screen: "offline"})
        self.assertEqual(start.call_args.args[0], self.wall.id)
