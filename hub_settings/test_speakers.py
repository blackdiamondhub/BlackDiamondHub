import asyncio
import hashlib
import json
import struct
import threading
import time
from datetime import timedelta
from importlib import resources
from unittest import mock

from bdh_sdk import ha
from bdh_sdk import speakers as sdk
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from . import speakers as hub
from .models import AppSetting, Speaker, SpeechClip
from .speakers import audio, clips, inventory, loop, sonos
from hub.tests import clocks

# Every test here runs at 23:30 and at 12:00, so one that leans on the time of day fails on every run.
load_tests = clocks.night_and_noon

# One MPEG-2 layer III frame, 24 kHz mono 64 kbps: 192 bytes, 576 samples (24 ms).
FRAME_24K = b"\xff\xf3\x84\xc0" + bytes(188)
# One MPEG-1 layer III frame, 44.1 kHz stereo 128 kbps: 417 bytes.
FRAME_44K = b"\xff\xfb\x90\x00" + bytes(413)
UID = "RINCON_000E58A0000001400"


def speech(frames=50):
    return b"ID3\x04\x00\x00\x00\x00\x00\x00" + FRAME_24K * frames


def wav(seconds, byte_rate=100):
    data = bytes(int(seconds * byte_rate))
    fmt = struct.pack("<HHIIHH", 1, 1, byte_rate, byte_rate, 1, 8)
    return (b"RIFF" + struct.pack("<I", 4 + 8 + len(fmt) + 8 + len(data)) + b"WAVE"
            + b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(data)) + data)


class AudioTests(SimpleTestCase):
    def test_duration_strips_tags_and_info_frame(self):
        info = b"\xff\xf3\x84\xc0" + bytes(9) + b"Info" + bytes(175)
        mp3 = audio.parse_mp3(speech(0) + info + FRAME_24K * 50 + b"TAG" + bytes(125))
        self.assertEqual((mp3.rate, mp3.channels), (24000, 1))
        self.assertAlmostEqual(mp3.duration, 1.2)
        self.assertEqual(mp3.frames, FRAME_24K * 50)

    def test_join_and_mismatch(self):
        joined = audio.join(speech(25), speech(50))
        self.assertAlmostEqual(joined.duration, 1.8)
        self.assertEqual(joined.frames, FRAME_24K * 75)
        self.assertIsNone(audio.join(speech(10), FRAME_44K * 10))

    def test_chimes_join_speech(self):
        for chime in ("ding-dong", "westminster", "single-ding"):
            mp3 = audio.parse_mp3(hub.chime_bytes(chime))
            self.assertEqual((mp3.rate, mp3.channels), (24000, 1), chime)
            self.assertTrue(0.3 < mp3.duration < 6, chime)
            self.assertIsNotNone(audio.join(mp3, speech()), chime)

    def test_chimes_are_leveled_below_the_speech(self):
        # Sonos ducks music by the clip's loudness: a chime louder than the
        # speech cuts the music out. levels.json is tools/level_chimes.py's
        # ffmpeg measurement of each file, pinned by sha256.
        chimes = resources.files("hub_settings.speakers").joinpath("chimes")
        levels = json.loads(chimes.joinpath("levels.json").read_text())
        speech_, target = levels["speech"], levels["target"]
        self.assertLessEqual(target["lufs"], speech_["lufs"] - 3)
        self.assertLessEqual(target["max_true_peak"], speech_["true_peak"] - 3)
        names = sorted(p.name[:-4] for p in chimes.iterdir() if p.name.endswith(".mp3"))
        self.assertEqual(names, sorted(levels["chimes"]))
        for name in names:
            data, level = hub.chime_bytes(name), levels["chimes"][name]
            self.assertEqual(hashlib.sha256(data).hexdigest(), level["sha256"],
                             f"{name}.mp3 changed: re-run tools/level_chimes.py")
            self.assertFalse(data.startswith(b"ID3") or data[-128:-125] == b"TAG", name)
            mp3 = audio.parse_mp3(data)
            self.assertEqual((mp3.version, mp3.rate, mp3.channels), (audio.parse_mp3(FRAME_24K).version, 24000, 1))
            self.assertLessEqual(level["lufs"], target["lufs"] + 0.5, name)
            self.assertLessEqual(level["true_peak"], target["max_true_peak"], name)
            self.assertLessEqual(level["tail_silence"] + speech_["lead_silence"], target["max_pause"], name)

    def test_sniff_and_wav(self):
        self.assertEqual(audio.sniff(speech()), audio.MP3)
        self.assertEqual(audio.sniff(FRAME_44K), audio.MP3)
        self.assertEqual(audio.sniff(wav(1)), audio.WAV)
        self.assertIsNone(audio.sniff(b"OggS" + bytes(20)))
        self.assertAlmostEqual(audio.duration(wav(2.5)), 2.5)
        with self.assertRaises(audio.AudioError):
            audio.parse_mp3(b"ID3\x03" + bytes(6) + b"junk")


class ClipTests(TestCase):
    def setUp(self):
        from . import speech as hub_speech

        hub_speech.clear_memory()
        self.addCleanup(hub_speech.clear_memory)
        self.key = "a" * 64
        hub._store(self.key, SpeechClip.ANNOUNCE, b"0123456789", "mp3", "hi")

    def test_signatures(self):
        now = 1_000_000
        url = clips.path(self.key, "mp3", ttl=60, now=now)
        exp, sig = url.split("exp=")[1].split("&sig=")
        self.assertTrue(clips.check(self.key, "mp3", exp, sig, now=now))
        self.assertFalse(clips.check(self.key, "mp3", exp, sig, now=now + 61))  # expired
        self.assertFalse(clips.check("b" * 64, "mp3", exp, sig, now=now))  # other clip
        self.assertFalse(clips.check(self.key, "wav", exp, sig, now=now))
        self.assertFalse(clips.check(self.key, "mp3", int(exp) + 1, sig, now=now))  # later expiry
        self.assertFalse(clips.check(self.key, "mp3", exp, sig[:-1] + "0", now=now))
        with override_settings(SECRET_KEY="another-hub"):
            self.assertFalse(clips.check(self.key, "mp3", exp, sig, now=now))

    @override_settings(ALLOWED_HOSTS=["hub.example"])
    def test_served_to_any_host_without_a_session(self):
        url = clips.path(self.key, "mp3")
        resp = self.client.get(url, HTTP_HOST="192.168.1.58:8000")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b"0123456789")
        self.assertEqual((resp["Content-Type"], resp["X-Content-Type-Options"]), ("audio/mpeg", "nosniff"))
        self.assertEqual(resp["Content-Length"], "10")
        self.assertFalse(resp.cookies)
        self.assertEqual(self.client.get(url.replace("sig=", "sig=0"), HTTP_HOST="x").status_code, 403)
        self.assertEqual(self.client.get(clips.path("c" * 64, "mp3"), HTTP_HOST="x").status_code, 404)
        self.assertEqual(self.client.get(clips.PREFIX + "x.mp3", HTTP_HOST="x").status_code, 404)
        self.assertEqual(self.client.post(url, HTTP_HOST="x").status_code, 405)
        # Other paths still get the host check.
        self.assertEqual(self.client.get("/", HTTP_HOST="192.168.1.58:8000").status_code, 400)

    def test_ranges_and_head(self):
        url = clips.path(self.key, "mp3")
        resp = self.client.get(url, HTTP_RANGE="bytes=2-5")
        self.assertEqual((resp.status_code, resp.content, resp["Content-Range"]), (206, b"2345", "bytes 2-5/10"))
        resp = self.client.get(url, HTTP_RANGE="bytes=-3")
        self.assertEqual((resp.status_code, resp.content), (206, b"789"))
        resp = self.client.get(url, HTTP_RANGE="bytes=8-")
        self.assertEqual(resp.content, b"89")
        resp = self.client.get(url, HTTP_RANGE="bytes=10-")
        self.assertEqual((resp.status_code, resp["Content-Range"]), (416, "bytes */10"))
        resp = self.client.head(url)
        self.assertEqual((resp.status_code, resp.content, resp["Content-Length"]), (200, b"", "10"))


class InventoryCase(TestCase):
    def setUp(self):
        inventory.reset()
        self.addCleanup(inventory.reset)
        self.rooms = [{"uid": UID, "name": "Kitchen", "address": "10.0.0.58"}]
        self.entries = [
            {"entity_id": "media_player.kitchen", "platform": "sonos", "unique_id": UID},
            {"entity_id": "media_player.echo", "platform": "alexa_media", "unique_id": "e"},
            {"entity_id": "media_player.tv", "platform": "cast", "unique_id": "t"},
            {"entity_id": "media_player.radio", "platform": "dlna", "unique_id": "r"},
        ]
        self.states = [
            {"entity_id": "media_player.kitchen", "state": "idle", "attributes": {"friendly_name": "Kitchen"}},
            {"entity_id": "media_player.echo", "state": "idle", "attributes": {"friendly_name": "Echo"}},
            {"entity_id": "media_player.tv", "state": "off",
             "attributes": {"friendly_name": "TV", "supported_features": 512 | 1048576}},
            {"entity_id": "media_player.radio", "state": "off",
             "attributes": {"friendly_name": "Radio", "supported_features": 512}},
        ]
        self.ha_up = True
        self.instances = [{"id": 1, "name": "HA", "site": "", "default": True}]
        self.ha_calls = []
        self.topology = mock.patch.object(sonos, "topology", side_effect=lambda seeds, local_uids=(): self.rooms)
        self.topology_mock = self.topology.start()
        self.addCleanup(self.topology.stop)
        for target, fn in (("capabilities", mock.AsyncMock(return_value={UID: ["PLAYBACK", "AUDIO_CLIP"]})),
                           ("lan_address", mock.Mock(return_value="10.0.0.2"))):
            patcher = mock.patch.object(sonos, target, fn)
            patcher.start()
            self.addCleanup(patcher.stop)
        patchers = [
            mock.patch("hub_settings.ha.instances", side_effect=lambda: self.instances),
            mock.patch("bdh_sdk.ha.ws_commands", side_effect=self._ws),
            mock.patch("bdh_sdk.ha.get_all_states", side_effect=self._states),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)

    def _ws(self, *messages, instance=None):
        self.ha_calls.append(instance)
        if not self.ha_up:
            raise ha.HAError("down")
        return [self.entries]

    def _states(self, instance=None):
        if not self.ha_up:
            raise ha.HAError("down")
        return self.states


class InventoryTests(InventoryCase):
    def test_refresh_merges_sonos_and_ha(self):
        inventory.refresh(force=True)
        rows = {r.native_id: r for r in Speaker.objects.all()}
        self.assertEqual(set(rows), {f"sonos:{UID}", "alexa:1:media_player.echo", "ha:1:media_player.tv"})
        kitchen = rows[f"sonos:{UID}"]
        self.assertEqual((kitchen.legacy_id, kitchen.address, kitchen.ha_entity),
                         ("media_player.kitchen", "10.0.0.58", "media_player.kitchen"))
        self.assertTrue(kitchen.caps["audio_clip"])
        # list_speakers and devices() give native ids; the HA entity stays the legacy id.
        self.assertIn((f"sonos:{UID}", "Kitchen (Sonos)"), inventory.pairs())
        devices = {d["id"]: d for d in inventory.devices()}
        self.assertEqual(devices[f"sonos:{UID}"]["legacy_id"], "media_player.kitchen")
        self.assertEqual(devices[f"sonos:{UID}"]["caps"], {"audio": True, "duck": True, "text": False, "volume": True})
        self.assertEqual(devices["alexa:1:media_player.echo"]["caps"]["text"], True)

    def test_ids_resolve_both_ways_and_survive_ha_and_lan_going_away(self):
        inventory.refresh(force=True)
        self.ha_up, self.rooms = False, None
        inventory.refresh(force=True)
        got = inventory.resolve(["media_player.kitchen", f"sonos:{UID}", "alexa:1:media_player.echo", "nope"])
        self.assertEqual(got["media_player.kitchen"].native_id, f"sonos:{UID}")
        self.assertEqual(got[f"sonos:{UID}"].legacy_id, "media_player.kitchen")
        self.assertEqual(got["alexa:1:media_player.echo"].legacy_id, "media_player.echo")
        self.assertIsNone(got["nope"])
        self.assertTrue(Speaker.objects.get(native_id=f"sonos:{UID}").online)

    def test_disabled_speakers_are_hidden_and_stay_disabled(self):
        inventory.refresh(force=True)
        Speaker.objects.filter(native_id__in=[f"sonos:{UID}", "alexa:1:media_player.echo"]).update(enabled=False)
        inventory.refresh(force=True)
        self.assertEqual(set(Speaker.objects.filter(enabled=False).values_list("native_id", flat=True)),
                         {f"sonos:{UID}", "alexa:1:media_player.echo"})
        self.assertEqual([p[0] for p in inventory.pairs()], ["ha:1:media_player.tv"])
        self.assertEqual([d["id"] for d in inventory.devices()], ["ha:1:media_player.tv"])
        # Pruned and found again: a new speaker, offered again.
        Speaker.objects.filter(native_id="alexa:1:media_player.echo").delete()
        inventory.refresh(force=True)
        self.assertTrue(Speaker.objects.get(native_id="alexa:1:media_player.echo").enabled)

    def test_room_gone_from_the_lan_goes_offline(self):
        inventory.refresh(force=True)
        self.rooms = [{"uid": "RINCON_OTHER", "name": "Deck", "address": "10.0.0.87"}]
        self.entries = self.entries[1:]
        inventory.refresh(force=True)
        self.assertFalse(Speaker.objects.get(native_id=f"sonos:{UID}").online)

    def test_ha_never_adds_a_sonos_and_its_stale_entities_dont_pick_the_household(self):
        # SP's own HA still has MI's Deck, unavailable; a row for it was saved from HA before.
        Speaker.objects.create(native_id="sonos:RINCON_MI_DECK", kind=Speaker.SONOS, driver="sonos", name="Deck",
                               legacy_id="media_player.deck", ha_instance="1", ha_entity="media_player.deck",
                               last_seen=timezone.now())
        self.entries = self.entries + [{"entity_id": "media_player.deck", "platform": "sonos",
                                        "unique_id": "RINCON_MI_DECK"}]
        self.states = self.states + [{"entity_id": "media_player.deck", "state": "unavailable", "attributes": {}}]
        inventory.refresh(force=True)
        self.assertEqual(self.topology_mock.call_args.kwargs["local_uids"], {UID})
        self.assertFalse(Speaker.objects.filter(native_id="sonos:RINCON_MI_DECK").exists())
        self.assertNotIn("sonos:RINCON_MI_DECK", [p[0] for p in inventory.pairs()])
        self.assertIsNone(inventory.resolve(["media_player.deck"], wait=0)["media_player.deck"])

    def test_a_room_missing_from_the_topology_is_offline_for_a_week_then_pruned(self):
        inventory.refresh(force=True)
        self.rooms = [{"uid": "RINCON_OTHER", "name": "Deck", "address": "10.0.0.87"}]
        Speaker.objects.filter(native_id=f"sonos:{UID}").update(last_seen=timezone.now() - timedelta(days=6))
        inventory.refresh(force=True)
        self.assertFalse(Speaker.objects.get(native_id=f"sonos:{UID}").online)
        Speaker.objects.filter(native_id=f"sonos:{UID}").update(last_seen=timezone.now() - timedelta(days=8))
        inventory.refresh(force=True)
        self.assertFalse(Speaker.objects.filter(native_id=f"sonos:{UID}").exists())
        self.assertTrue(Speaker.objects.filter(native_id="sonos:RINCON_OTHER").exists())

    def test_slow_refresh_leaves_announcements_the_saved_rows(self):
        inventory.refresh(force=True)
        inventory._refreshed["at"] = time.monotonic() - inventory.TTL - 1
        release, started = threading.Event(), mock.Mock()

        def slow(**kwargs):
            started()
            release.wait(5)

        with mock.patch.object(inventory, "refresh", side_effect=slow):
            start = time.monotonic()
            got = inventory.resolve(["media_player.kitchen"], wait=0.2)
            # Already running: joined (bounded), not started again, even for an unknown id.
            again = inventory.resolve(["media_player.kitchen", "nope"], wait=0.2)
            elapsed = time.monotonic() - start
            release.set()
            inventory._bg["thread"].join(5)
        self.assertLess(elapsed, 2)
        started.assert_called_once()
        self.assertEqual(got["media_player.kitchen"].native_id, f"sonos:{UID}")
        self.assertEqual((again["media_player.kitchen"].native_id, again["nope"]), (f"sonos:{UID}", None))


    def test_only_the_local_home_assistant_and_household(self):
        # Left by the hub before it kept to its own site: MI's speakers via HA "ha_mi".
        for native, kind, extra in (
                ("alexa:ha_mi:media_player.mi_echo", Speaker.ALEXA, {}),
                ("ha:ha_mi:media_player.voice", Speaker.HA, {}),
                ("sonos:RINCON_MI_LIVING", Speaker.SONOS, {}),
                ("sonos:RINCON_MI_OLD", Speaker.SONOS, {"household": "Sonos_MI", "address": "192.168.1.94"})):
            Speaker.objects.create(native_id=native, kind=kind, driver="x", name="MI", ha_instance="ha_mi", **extra)
        self.instances = self.instances + [{"id": "ha_mi", "name": "MI", "site": "", "default": False}]
        self.rooms = [{"uid": UID, "name": "Kitchen", "address": "10.0.0.58", "household": "Sonos_SP", "hidden": []}]
        inventory.refresh(force=True)
        self.assertEqual(set(Speaker.objects.values_list("native_id", flat=True)),
                         {f"sonos:{UID}", "alexa:1:media_player.echo", "ha:1:media_player.tv"})
        self.assertEqual(set(self.ha_calls), {1})
        self.assertEqual([p[0] for p in inventory.pairs()],
                         ["alexa:1:media_player.echo", f"sonos:{UID}", "ha:1:media_player.tv"])

    def test_saved_speaker_settings_switch_to_native_ids_once(self):
        from hub_settings.models import AppSetting

        inventory.refresh(force=True)
        Speaker.objects.filter(native_id=f"sonos:{UID}").update(aliases=["media_player.kitchen_sub"])
        saved = {
            ("timers", "speakers"): ["media_player.kitchen", "media_player.kitchen_sub", "alexa:1:media_player.echo",
                                     "media_player.gone"],
            ("shuttle", "speakers"): "media_player.tv",
            ("smarthq", "speakers"): ["media_player.kitchen"],  # the laundry connector's picker
            ("announcements", "speakers"): [],
            ("frame", "tv"): "media_player.tv",  # not a speaker picker: left alone
        }
        for (app_id, key), value in saved.items():
            AppSetting.objects.create(app_id=app_id, key=key, value=value)
        with self.assertLogs("hub_settings.speakers.inventory", "INFO") as logs:
            self.assertEqual(inventory.native_settings(), 3)
        self.assertIn("switched 3 saved setting(s)", logs.output[0])
        value = {(s.app_id, s.key): s.value for s in AppSetting.objects.all()}
        self.assertEqual(value[("timers", "speakers")],
                         [f"sonos:{UID}", "alexa:1:media_player.echo", "media_player.gone"])
        self.assertEqual(value[("shuttle", "speakers")], "ha:1:media_player.tv")
        self.assertEqual(value[("smarthq", "speakers")], [f"sonos:{UID}"])
        self.assertEqual(value[("announcements", "speakers")], [])
        self.assertEqual(value[("frame", "tv")], "media_player.tv")
        self.assertEqual(inventory.native_settings(), 0)  # idempotent
        # Old ids still play after the switch.
        got = inventory.resolve(["media_player.kitchen", "media_player.kitchen_sub"])
        self.assertEqual({g.native_id for g in got.values()}, {f"sonos:{UID}"})

    def test_settings_wait_for_speakers_then_switch_once_per_process(self):
        from hub_settings.models import AppSetting

        AppSetting.objects.create(app_id="timers", key="speakers", value=["media_player.kitchen"])
        self.ha_up, self.rooms = False, None
        inventory._safe_refresh(force=True)  # nothing known yet: kept, tried again later
        self.assertFalse(inventory._settings_done["done"])
        self.ha_up, self.rooms = True, [{"uid": UID, "name": "Kitchen", "address": "10.0.0.58",
                                         "household": "Sonos_SP", "hidden": []}]
        inventory._safe_refresh(force=True)
        self.assertEqual(AppSetting.objects.get(app_id="timers").value, [f"sonos:{UID}"])
        AppSetting.objects.filter(app_id="timers").update(value=["media_player.kitchen"])
        with mock.patch.object(inventory, "native_settings") as again:
            inventory._safe_refresh(force=True)
        again.assert_not_called()

    def test_satellites_subs_and_pair_secondaries_mean_their_room(self):
        bar, left, sub = "RINCON_BAR", "RINCON_SAT_L", "RINCON_SUB"
        Speaker.objects.create(native_id=f"sonos:{left}", kind=Speaker.SONOS, driver="sonos", name="Surround L",
                               legacy_id="media_player.unnamed_room_6", ha_instance="1",
                               ha_entity="media_player.unnamed_room_6")
        self.rooms = [{"uid": bar, "name": "Living Room", "address": "10.0.0.101", "household": "Sonos_SP",
                       "hidden": [left, sub]}]
        self.entries = [
            {"entity_id": "media_player.unnamed_room_3", "platform": "sonos", "unique_id": bar},
            {"entity_id": "media_player.unnamed_room_6", "platform": "sonos", "unique_id": left},
            {"entity_id": "media_player.sub", "platform": "sonos", "unique_id": sub},
        ]
        self.states = [{"entity_id": e["entity_id"], "state": "idle", "attributes": {}} for e in self.entries]
        with mock.patch.object(sonos, "capabilities", mock.AsyncMock(return_value={bar: ["AUDIO_CLIP"]})):
            inventory.refresh(force=True)
        self.assertEqual(inventory.pairs(), [(f"sonos:{bar}", "Living Room (Sonos)")])
        ids = ["media_player.unnamed_room_6", "media_player.sub", f"sonos:{sub}", f"sonos:{bar}"]
        got = inventory.resolve(ids)
        self.assertEqual({i: got[i].native_id for i in ids}, dict.fromkeys(ids, f"sonos:{bar}"))
        (job,), _ = hub.plan({"x": got["media_player.sub"]}, "hi")
        self.assertEqual((job.route, job.row.native_id), ("sonos", f"sonos:{bar}"))


class TopologyTests(SimpleTestCase):
    """``sonos.topology`` against fake soco players: SP's household and MI's, reachable over a routed link."""

    def setUp(self):
        def zone(uid, ip, name, household, visible=True, sat_map=None):
            return mock.Mock(uid=uid, ip_address=ip, player_name=name, household_id=household, is_visible=visible,
                             _ht_sat_chan_map=sat_map, _channel_map=None, group=None)

        sat = "RINCON_BAR:LF,RF;RINCON_SUB:SW;RINCON_L:LR,LTR;RINCON_R:RR,RTR"
        sp = [zone("RINCON_BAR", "192.168.10.101", "Living Room", "SP", sat_map=sat),
              zone("RINCON_L", "192.168.10.10", "Living Room", "SP", False, "RINCON_BAR:LF,RF;RINCON_L:LR,LTR"),
              zone("RINCON_R", "192.168.10.149", "Living Room", "SP", False, "RINCON_BAR:LF,RF;RINCON_R:RR,RTR"),
              zone("RINCON_SUB", "192.168.10.18", "Sub", "SP", False, "RINCON_BAR:LF,RF;RINCON_SUB:SW"),
              zone("RINCON_DECK", "192.168.10.8", "Lower Deck", "SP")]
        mi = [zone("RINCON_MI", "192.168.1.94", "Living Room", "MI")]
        for group in (sp, mi):
            for z in group:
                z.all_zones = set(group)
        players = {z.ip_address: z for z in sp + mi}
        self.discover = mock.Mock(return_value=set(players.values()))
        for target, value in (("soco.SoCo", mock.Mock(side_effect=lambda ip: players[ip])),
                              ("soco.discover", self.discover),
                              ("hub_settings.speakers.sonos.lan_address", mock.Mock(return_value="192.168.10.216"))):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def rooms(self, **kw):
        return {r["uid"]: r for r in sonos.topology(**kw)}

    def test_keeps_the_household_local_ha_knows_with_members_under_their_room(self):
        rooms = self.rooms(seeds=["192.168.1.94"], local_uids={"RINCON_L"})
        self.assertEqual(set(rooms), {"RINCON_BAR", "RINCON_DECK"})
        self.assertEqual(rooms["RINCON_BAR"]["hidden"], ["RINCON_L", "RINCON_R", "RINCON_SUB"])
        self.assertEqual(rooms["RINCON_BAR"]["household"], "SP")
        self.discover.assert_called_once()  # the seed was the other site's

    def test_without_local_ha_it_keeps_the_hubs_subnet(self):
        with mock.patch.object(sonos, "local_network", return_value=sonos.ipaddress.IPv4Network("192.168.10.0/24")):
            self.assertEqual(set(self.rooms(seeds=["192.168.10.8"])), {"RINCON_BAR", "RINCON_DECK"})
        self.discover.assert_not_called()

    def test_local_network_is_the_on_link_route(self):
        import os
        import tempfile

        table = ("Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
                 "eth0\t00000000\t010AA8C0\t0003\t0\t0\t0\t00000000\n"
                 "eth0\t000AA8C0\t00000000\t0001\t0\t0\t0\t00FEFFFF\n"
                 "wg0\t0001A8C0\t020AA8C0\t0003\t0\t0\t0\t00FFFFFF\n")
        with tempfile.NamedTemporaryFile("w", suffix=".route", delete=False) as f:
            f.write(table)
        self.addCleanup(os.unlink, f.name)
        self.assertEqual(str(sonos.local_network("192.168.10.216", f.name)), "192.168.10.0/23")
        self.assertEqual(str(sonos.local_network("192.168.1.5", f.name)), "192.168.1.0/24")  # routed: a /24 guess


class LoopTests(SimpleTestCase):
    def test_close_closes_the_session_and_a_later_use_starts_again(self):
        session = loop.run(loop.session(), 5)
        first = loop.loop()
        loop.close()
        self.assertTrue(session.closed)
        self.assertIsNot(loop.loop(), first)
        self.assertEqual(loop.run(asyncio.sleep(0, "ok"), 5), "ok")


def row(kind, online=True, **kw):
    native = {"sonos": f"sonos:{UID}", "alexa": "alexa:1:media_player.echo", "ha": "ha:1:media_player.tv"}[kind]
    return Speaker(native_id=native, kind=kind, name=kind, online=online, **kw)


class PlanTests(SimpleTestCase):
    def test_routes(self):
        clip = {"audio_clip": True}
        resolved = {
            "a": row("sonos", caps=clip, address="10.0.0.58"),
            "b": row("sonos", caps={}, address="10.0.0.58", ha_instance="1", ha_entity="media_player.k"),
            "c": row("sonos", caps={}, address="10.0.0.58"),
            "d": row("sonos", online=False, caps={}),
            "e": row("alexa", ha_instance="1", ha_entity="media_player.echo"),
            "f": row("alexa", online=False),
            "g": row("ha", ha_instance="1", ha_entity="media_player.tv"),
            "h": row("ha", online=False),
            "i": None,
        }
        jobs, statuses = hub.plan(resolved, "hello")
        self.assertEqual({j.id: j.route for j in jobs}, {"a": "sonos", "b": "ha_media", "e": "alexa", "g": "ha_media"})
        self.assertEqual(statuses, {"c": sdk.UNSUPPORTED, "d": sdk.OFFLINE, "f": sdk.OFFLINE, "h": sdk.OFFLINE,
                                    "i": sdk.FAILED})
        # Alexa can't play audio.
        jobs, statuses = hub.plan({"e": resolved["e"]}, None)
        self.assertEqual((jobs, statuses), ([], {"e": sdk.UNSUPPORTED}))


class SonosFallbackTests(SimpleTestCase):
    def job(self, ha=True):
        r = row("sonos", caps={"audio_clip": True}, address="10.0.0.58",
                **({"ha_instance": "1", "ha_entity": "media_player.kitchen"} if ha else {}))
        job = hub.Job("x", r, "sonos")
        job.urls = [("http://hub/clip", 1.0)]
        return job

    def run_job(self, job, play_clip):
        call = mock.Mock(return_value=(True, None))
        with mock.patch.object(sonos, "play_clip", play_clip), mock.patch.object(hub, "_call_service", call):
            return asyncio.run(hub._sonos_play(job, 30)), call

    def test_unreachable_falls_back_to_ha(self):
        job = self.job()
        status, call = self.run_job(job, mock.AsyncMock(side_effect=sonos.NotSent("refused")))
        self.assertEqual((status, job.path), (sdk.PLAYED, "sonos>ha"))
        self.assertEqual(call.call_args.args[:3], ("media_player", "play_media", ["media_player.kitchen"]))
        self.assertEqual(call.call_args.args[3]["media_content_id"], "http://hub/clip")
        self.assertEqual(call.call_args.args[3]["extra"], {"volume": 30})

    def test_sent_but_unconfirmed_is_not_retried(self):
        status, call = self.run_job(self.job(), mock.AsyncMock(side_effect=TimeoutError()))
        self.assertEqual(status, sdk.FAILED)
        call.assert_not_called()

    def test_quiet_hours_are_rechecked_before_the_fallback(self):
        # Sonos isn't reached; by the time the Home Assistant fallback would play, it's night (A6).
        night = {"on": False}

        async def unreachable(*a):
            night["on"] = True
            raise sonos.NotSent("refused")

        job = self.job()
        call = mock.Mock(return_value=(True, None))
        with mock.patch.object(sonos, "play_clip", mock.AsyncMock(side_effect=unreachable)), \
                mock.patch.object(hub, "_call_service", call):
            status = asyncio.run(hub._sonos_play(job, 30, lambda: night["on"]))
        self.assertEqual(status, sdk.QUIET)
        call.assert_not_called()

    def test_unreachable_without_ha_is_offline(self):
        status, call = self.run_job(self.job(ha=False), mock.AsyncMock(side_effect=sonos.NotSent("x")))
        self.assertEqual(status, sdk.OFFLINE)
        call.assert_not_called()


class GateTests(SimpleTestCase):
    def test_holds_for_the_clip_and_bounds_the_queue(self):
        async def main():
            gate = hub.Gate()
            await gate.acquire(1)
            start = time.monotonic()
            gate.hold(0.3)
            waiters = [asyncio.create_task(gate.acquire(5)) for _ in range(hub.MAX_WAITING)]
            await asyncio.sleep(0)
            with self.assertRaises(hub.Busy):
                await gate.acquire(5)
            await waiters[0]
            waited = time.monotonic() - start
            for w in waiters[1:]:
                w.cancel()
            return waited

        self.assertGreaterEqual(asyncio.run(main()), 0.28)

    def test_wait_budget(self):
        async def main():
            gate = hub.Gate()
            await gate.acquire(1)
            with self.assertRaises(hub.Busy):
                await gate.acquire(0.05)

        asyncio.run(main())


class BackendCase(InventoryCase):
    def setUp(self):
        super().setUp()
        from . import speech as hub_speech

        hub_speech.clear_memory()
        self.addCleanup(hub_speech.clear_memory)
        for name, value in (("gate", hub.Gate()), ("night_now", mock.Mock(return_value=False))):
            patcher = mock.patch.object(hub, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.play_clip = mock.AsyncMock(return_value={})
        self.call = mock.Mock(return_value=(True, None))
        self.tts = mock.Mock(return_value=(speech(), "audio/mpeg"))
        for patcher in (mock.patch.object(sonos, "play_clip", self.play_clip),
                        mock.patch.object(hub, "_call_service", self.call),
                        mock.patch.object(hub, "HOLD_MARGIN", -60),
                        mock.patch("bdh_sdk.speakers.ha_tts_audio", self.tts)):
            patcher.start()
            self.addCleanup(patcher.stop)
        inventory.refresh(force=True)

    def fetch(self, url):
        resp = self.client.get(url[url.index(clips.PREFIX):], HTTP_HOST="10.0.0.2:8000")
        self.assertEqual(resp.status_code, 200)
        return resp.content


class BackendTests(BackendCase):
    def test_installed(self):
        self.assertIsInstance(sdk._backend, hub.HubSpeakers)

    def test_disabled_speaker_never_plays(self):
        kitchen = Speaker.objects.get(native_id=f"sonos:{UID}")
        kitchen.aliases, kitchen.enabled = ["sonos:RINCON_SUB", "media_player.kitchen_sub"], False
        kitchen.save()
        Speaker.objects.filter(native_id="alexa:1:media_player.echo").update(enabled=False)
        ids = ["media_player.kitchen", f"sonos:{UID}", "sonos:RINCON_SUB", "media_player.kitchen_sub",
               "media_player.echo"]
        result = sdk.announce("Dinner is ready", ids + ["media_player.tv"], chime="ding-dong", detail=True)
        self.assertEqual(result, {**dict.fromkeys(ids, sdk.UNSUPPORTED), "media_player.tv": sdk.PLAYED})
        self.play_clip.assert_not_called()
        self.assertEqual([c.args[:2] for c in self.call.call_args_list], [("media_player", "play_media")])
        self.call.reset_mock()
        result = sdk.play(speech(), ids, detail=True)
        self.assertEqual(result, dict.fromkeys(ids, sdk.UNSUPPORTED))
        self.play_clip.assert_not_called()
        self.call.assert_not_called()
        self.assertEqual(sdk.list_speakers(), [("ha:1:media_player.tv", "TV (Home Assistant)")])

    def test_announce_detail(self):
        result = sdk.announce("Dinner is ready", ["media_player.kitchen", "alexa:1:media_player.echo",
                                                  "media_player.tv", "nope"], volume=40, chime="ding-dong",
                              detail=True)
        self.assertEqual(result, {"media_player.kitchen": sdk.PLAYED, "alexa:1:media_player.echo": sdk.PLAYED,
                                  "media_player.tv": sdk.PLAYED, "nope": sdk.FAILED})
        uid, address, url, volume = self.play_clip.call_args.args
        self.assertEqual((uid, address, volume), (UID, "10.0.0.58", 40))
        self.assertTrue(url.startswith("http://10.0.0.2:8000/speech/clip/"))
        # One clip: the chime and the speech joined.
        joined = audio.parse_mp3(self.fetch(url))
        chime = audio.parse_mp3(hub.chime_bytes("ding-dong"))
        self.assertAlmostEqual(joined.duration, chime.duration + 1.2, places=3)
        services = {c.args[:2]: c for c in self.call.call_args_list}
        self.assertEqual(services[("notify", "alexa_media")].args[3]["message"], "Dinner is ready")
        tv = services[("media_player", "play_media")]
        self.assertEqual(tv.args[2], ["media_player.tv"])
        self.assertEqual(tv.args[3]["media_content_id"], url)

    def test_announce_respecting_quiet_hours_skips_every_speaker(self):
        ids = ["media_player.kitchen", "alexa:1:media_player.echo", "media_player.tv", "nope"]
        with mock.patch("hub.quiet_hours.quiet_now", return_value=True):
            self.assertEqual(sdk.announce("Hi", ids, detail=True, respect_quiet_hours=True),
                             {**dict.fromkeys(ids[:3], sdk.QUIET), "nope": sdk.FAILED})
            self.assertEqual(sdk.announce("Hi", ids[:3], respect_quiet_hours=True), sdk.QUIET)
            self.assertEqual(sdk.announce("Hi", ids, respect_quiet_hours=True), ["nope"])
        self.play_clip.assert_not_called()
        self.call.assert_not_called()
        self.tts.assert_not_called()
        # Without the flag, quiet hours change nothing.
        with mock.patch("hub.quiet_hours.quiet_now", return_value=True):
            self.assertEqual(sdk.announce("Hi", ["media_player.kitchen"]), [])
        self.play_clip.assert_called_once()

    def test_quiet_hours_that_begin_while_waiting_for_a_turn_skip_too(self):
        answers = iter([False, True])  # not quiet at the start; quiet once it's our turn
        with mock.patch("hub.quiet_hours.quiet_now", side_effect=lambda: next(answers)):
            self.assertEqual(sdk.announce("Hi", ["media_player.kitchen"], detail=True, respect_quiet_hours=True),
                             {"media_player.kitchen": sdk.QUIET})
        self.play_clip.assert_not_called()
        # The turn was given back: the next announcement plays.
        self.assertEqual(sdk.announce("Hi", ["media_player.kitchen"]), [])
        self.play_clip.assert_called_once()

    def test_quiet_hours_are_rechecked_before_every_playback_attempt(self):
        # Mixed routes across the boundary: Sonos plays, then quiet hours begin before the Home Assistant
        # speaker and the Alexa call. The one that played stays played; the batch isn't reported as unsent.
        night = {"on": False}

        async def played(*a):
            night["on"] = True
            return {}

        self.play_clip.side_effect = played
        ids = ["media_player.kitchen", "media_player.tv", "alexa:1:media_player.echo"]
        with mock.patch("hub.quiet_hours.quiet_now", return_value=False), \
                mock.patch("hub.quiet_hours.checker", return_value=lambda: night["on"]):
            self.assertEqual(sdk.announce("Hi", ids, detail=True, respect_quiet_hours=True),
                             {"media_player.kitchen": sdk.PLAYED, "media_player.tv": sdk.QUIET,
                              "alexa:1:media_player.echo": sdk.QUIET})
            night["on"] = False
            self.assertEqual(sdk.announce("Hi", ids, respect_quiet_hours=True), [])
        self.call.assert_not_called()

    def test_announce_legacy_list_result(self):
        self.play_clip.side_effect = RuntimeError("rejected")
        self.assertEqual(sdk.announce("Hi", ["media_player.kitchen", "media_player.tv"]), ["media_player.kitchen"])
        with self.assertRaises(sdk.AnnounceError):
            sdk.announce("Hi", ["media_player.kitchen"])

    def test_lan_base_override(self):
        AppSetting.objects.create(app_id="hub", key=hub.LAN_BASE_KEY, value="http://hub.lan:9000")
        sdk.announce("Hi", ["media_player.kitchen"])
        self.assertTrue(self.play_clip.call_args.args[2].startswith("http://hub.lan:9000/speech/clip/"))

    def test_play_checks(self):
        with self.assertRaisesRegex(ValueError, "MP3 or WAV"):
            sdk.play(b"OggS" + bytes(100), ["media_player.kitchen"])
        with self.assertRaisesRegex(ValueError, "2 MB"):
            hub.HubSpeakers().play(speech() + bytes(sdk.MAX_PLAY_BYTES), ["media_player.kitchen"])
        with self.assertRaisesRegex(ValueError, "60 seconds"):
            sdk.play(wav(61), ["media_player.kitchen"])
        self.play_clip.assert_not_called()
        hub.night_now.return_value = True
        with self.assertRaisesRegex(sdk.AnnounceError, "night"):
            sdk.play(wav(1), ["media_player.kitchen"])
        self.play_clip.assert_not_called()
        self.assertEqual(sdk.play(wav(1), ["media_player.kitchen"], volume=95, night=True, detail=True),
                         {"media_player.kitchen": sdk.PLAYED})
        self.assertEqual(self.play_clip.call_args.args[3], hub.DEFAULT_MAX_VOLUME)
        url = self.play_clip.call_args.args[2]
        self.assertIn(".wav?", url)
        self.assertEqual(self.fetch(url), wav(1))
        self.assertEqual(SpeechClip.objects.get(kind=SpeechClip.CUSTOM).content_type, "audio/wav")

    def test_play_skips_alexa(self):
        result = sdk.play(wav(1), ["alexa:1:media_player.echo"], detail=True)
        self.assertEqual(result, {"alexa:1:media_player.echo": sdk.UNSUPPORTED})

    def test_message_limit_is_200_characters_before_anything_plays(self):
        ids = ["media_player.kitchen", "alexa:1:media_player.echo"]
        self.assertEqual(sdk.announce("x" * 200, ids, detail=True), {i: sdk.PLAYED for i in ids})
        self.call.reset_mock(), self.play_clip.reset_mock(), self.tts.reset_mock()
        with mock.patch.object(hub.inventory, "resolve") as resolve:
            for announce in (sdk.announce, hub.HubSpeakers().announce):
                with self.assertRaisesRegex(ValueError, "message must be at most 200 characters"):
                    announce("x" * 201, ids)
        resolve.assert_not_called()
        self.tts.assert_not_called()
        self.play_clip.assert_not_called()
        self.call.assert_not_called()

    def test_slow_speech_leaves_no_time_and_is_refused_at_once(self):
        def slow(*args, **kwargs):
            time.sleep(0.3)
            return speech(), "audio/mpeg"

        self.tts.side_effect = slow
        with mock.patch.object(hub, "CALL_TIMEOUT", hub.SEND_MARGIN + 0.2):
            start = time.monotonic()
            with self.assertRaisesRegex(sdk.AnnounceError, "busy"):
                sdk.announce("Hi", ["media_player.kitchen"])
        self.assertLess(time.monotonic() - start, 2)
        self.play_clip.assert_not_called()

    def test_waiting_for_a_turn_is_bounded_by_the_call_deadline(self):
        loop.run(hub.gate.acquire(1), 5)  # another announcement is playing
        self.addCleanup(hub._release)
        with mock.patch.object(hub, "CALL_TIMEOUT", hub.SEND_MARGIN + 0.5):
            start = time.monotonic()
            with self.assertRaisesRegex(sdk.AnnounceError, "busy"):
                sdk.announce("Hi", ["media_player.kitchen"])
            with self.assertRaisesRegex(sdk.AnnounceError, "busy"):
                sdk.play(wav(1), ["media_player.kitchen"])
        self.assertLess(time.monotonic() - start, 3)
        self.play_clip.assert_not_called()
        # An app's clip is only stored once it's about to play.
        self.assertFalse(SpeechClip.objects.filter(kind=SpeechClip.CUSTOM).exists())

    def test_play_stores_only_what_plays_and_keeps_few(self):
        from . import speech as hub_speech

        self.assertEqual(sdk.play(wav(1), ["alexa:1:media_player.echo"], detail=True),
                         {"alexa:1:media_player.echo": sdk.UNSUPPORTED})
        self.assertFalse(SpeechClip.objects.filter(kind=SpeechClip.CUSTOM).exists())
        with mock.patch.object(hub, "MAX_CUSTOM", 2):
            for n in range(4):
                sdk.play(wav(1 + n / 10), ["media_player.kitchen"])
        self.assertEqual(SpeechClip.objects.filter(kind=SpeechClip.CUSTOM).count(), 2)
        self.assertEqual(self.fetch(self.play_clip.call_args.args[2]), wav(1.3))
        self.assertEqual(len(hub_speech._mem), 0)

# --- wall screens (#597) -----------------------------------------------------------------

def _done(status, reason=""):
    import concurrent.futures

    future = concurrent.futures.Future()
    future.set_result((status, reason))
    return future


def screen_row(online=True, enabled=True, reason="offline", name="Great room"):
    return inventory.ScreenRow("abc123", name, enabled=enabled, online=online, reason=reason)


class RouteClassTests(SimpleTestCase):
    """The class of bug: a kind planned to one sender and sent by another (or by none). Every kind must plan
    to its own route, every route plan() emits must have a sender in deliver(), and a kind or route nobody
    taught the hub fails without sending anything."""

    SENDERS = {"sonos": "_sonos_play", "ha_media": "_media", "display": "_display", "alexa": "_alexa"}

    def setUp(self):
        patcher = mock.patch("hub.screen_speakers.volume", return_value=70)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_deliver(self, jobs):
        calls = {}

        def sender(name):
            async def send(job_or_jobs, *a, **kw):
                jobs_ = job_or_jobs if isinstance(job_or_jobs, list) else [job_or_jobs]
                calls.setdefault(name, []).extend(j.id for j in jobs_)
                if name == "_alexa":
                    return {j.id: sdk.PLAYED for j in jobs_}
                return sdk.PLAYED
            return send

        patchers = [mock.patch.object(hub, name, sender(name)) for name in self.SENDERS.values()]
        for p in patchers:
            p.start()
        try:
            for job in jobs:
                job.urls, job.parts, job.wait = ["http://hub/clip"], [], 1.0
            async def main():
                await hub.gate.acquire(1)
                return await hub.deliver(jobs, "hi", None, 1.0)

            with mock.patch.object(hub, "gate", hub.Gate()):
                results = asyncio.run(main())
        finally:
            for p in patchers:
                p.stop()
        return results, calls

    def test_each_kind_reaches_its_own_sender(self):
        clip = {"audio_clip": True}
        cases = {
            "sonos": (row("sonos", caps=clip, address="10.0.0.58"), "sonos"),
            "sonos via HA": (row("sonos", caps={}, address="10.0.0.58", ha_instance="1", ha_entity="media_player.k"),
                             "ha_media"),
            "alexa": (row("alexa", ha_instance="1", ha_entity="media_player.echo"), "alexa"),
            "ha": (row("ha", ha_instance="1", ha_entity="media_player.tv"), "ha_media"),
            "display": (screen_row(), "display"),
        }
        kinds = {r.kind for r, _route in cases.values()}
        self.assertEqual(kinds, {"sonos", "alexa", "ha", inventory.DISPLAY}, "a kind without a case here")
        for name, (r, route) in cases.items():
            with self.subTest(name):
                jobs, statuses = hub.plan({name: r}, "hello")
                self.assertEqual(([j.route for j in jobs], statuses), ([route], {}))
                self.assertIn(route, hub.ROUTES)
                results, calls = self.run_deliver(jobs)
                self.assertEqual(results, {name: sdk.PLAYED})
                self.assertEqual(calls, {self.SENDERS[route]: [name]})
        self.assertEqual(set(hub.ROUTES), set(self.SENDERS), "a route without a sender (or the reverse)")

    def test_sonos_unreachable_falls_back_to_its_ha_entity_only(self):
        r = row("sonos", caps={"audio_clip": True}, address="10.0.0.58", ha_instance="1",
                ha_entity="media_player.kitchen")
        job = hub.Job("k", r, "sonos")
        job.urls = [("http://hub/clip", 1.0)]
        call = mock.Mock(return_value=(True, None))
        with mock.patch.object(sonos, "play_clip", mock.AsyncMock(side_effect=sonos.NotSent("x"))), \
                mock.patch.object(hub, "_call_service", call), \
                mock.patch("hub.screen_speakers.start", side_effect=AssertionError("a screen")):
            self.assertEqual(asyncio.run(hub._sonos_play(job, 30)), sdk.PLAYED)
        self.assertEqual((job.path, call.call_args.args[2]), ("sonos>ha", ["media_player.kitchen"]))

    def test_unknown_kind_and_route_fail_without_sending(self):
        odd = Speaker(native_id="cast:1", kind="cast", name="Cast", online=True)
        reasons = {}
        jobs, statuses = hub.plan({"cast:1": odd}, "hello", reasons)
        self.assertEqual((jobs, statuses, reasons), ([], {"cast:1": sdk.FAILED}, {"cast:1": "unknown_kind"}))
        stray = hub.Job("x", screen_row(), "carrier_pigeon")
        results, calls = self.run_deliver([stray])
        self.assertEqual((results, calls, stray.reason), ({"x": sdk.FAILED}, {}, "unknown_route"))

    def test_display_statuses_before_sending(self):
        cases = [
            (screen_row(online=False, reason="old_kiosk"), {}, (sdk.OFFLINE, "old_kiosk")),
            (screen_row(online=False), {}, (sdk.OFFLINE, "offline")),
            (screen_row(enabled=False), {}, (sdk.UNSUPPORTED, "switched_off")),
            (screen_row(), {"volume": 0}, (sdk.UNSUPPORTED, "volume_0")),
        ]
        for r, patch, want in cases:
            with self.subTest(want), \
                    mock.patch("hub.screen_speakers.volume", return_value=patch.get("volume", 70)):
                reasons = {}
                jobs, statuses = hub.plan({"d": r}, "hi", reasons)
                self.assertEqual((jobs, statuses["d"], reasons["d"]), ([], *want))
        # An app that speaks through alerts isn't offered screens and can't send to one.
        with mock.patch.object(inventory, "screens_ok", return_value=False):
            reasons = {}
            jobs, statuses = hub.plan({"d": screen_row()}, "hi", reasons)
        self.assertEqual((jobs, statuses, reasons), ([], {"d": sdk.UNSUPPORTED}, {"d": "app_speaks_alerts"}))

    def test_screen_results_map_to_sdk_statuses(self):
        cases = [(("played", ""), sdk.PLAYED, ""), (("quiet", "quiet"), sdk.QUIET, "quiet"),
                 (("failed", "busy"), sdk.FAILED, "busy"), (("failed", "error"), sdk.FAILED, "error"),
                 (("failed", "timeout"), sdk.FAILED, "timeout"), (("offline", "offline"), sdk.OFFLINE, "offline"),
                 (("unsupported", "volume_0"), sdk.UNSUPPORTED, "volume_0"), (("weird", "x"), sdk.FAILED, "x")]
        for answer, status, reason in cases:
            with self.subTest(answer), mock.patch("hub.screen_speakers.start", return_value=_done(*answer)):
                job = hub.Job("d", screen_row(), "display")
                job.parts, job.wait = [], 1.0
                self.assertEqual((asyncio.run(hub._display(job)), job.reason), (status, reason))
        with mock.patch("hub.screen_speakers.start", return_value=None):
            job = hub.Job("d", screen_row(), "display")
            job.parts, job.wait = [], 1.0
            self.assertEqual((asyncio.run(hub._display(job)), job.reason), (sdk.OFFLINE, "offline"))


class ScreenClipTests(TestCase):
    def test_speech_starts_after_the_chime(self):
        joined = hub.announce_clips("hi", "ding-dong", speech())
        chime = audio.parse_mp3(hub.chime_bytes("ding-dong"))
        self.assertEqual(len(joined), 1)
        self.assertAlmostEqual(joined[0].speech_from, chime.duration, places=3)
        self.assertAlmostEqual(hub.speech_offset(joined), chime.duration, places=3)  # no GAP inside one MP3
        separate = hub.announce_clips("hi", "ding-dong", wav(1.0, byte_rate=16000))
        self.assertEqual([c.speech_from for c in separate], [None, 0.0])
        self.assertAlmostEqual(hub.speech_offset(separate), separate[0].seconds + hub.GAP, places=3)
        alone = hub.announce_clips("hi", None, speech())
        self.assertEqual((len(alone), hub.speech_offset(alone)), (1, 0.0))

    def test_screen_parts_are_signed_same_origin_paths(self):
        import re

        clip_list = hub.announce_clips("hi", "ding-dong", wav(1.0, byte_rate=16000))
        job = hub.Job("d", screen_row(), "display")
        hub.urls_for([job], clip_list)
        self.assertEqual(job.urls, [])
        self.assertEqual([p["speech_from"] for p in job.parts], [None, 0.0])
        for part in job.parts:
            self.assertRegex(part["clip"], r"^/speech/clip/[0-9a-f]{64}\.(mp3|wav)\?exp=\d{1,12}&sig=[0-9a-f]{64}$")
            self.assertFalse(re.match(r"^https?:", part["clip"]))
        self.assertGreater(job.wait, hub.speech_offset(clip_list))


class ScreenBackendTests(BackendCase):
    """Announce/play with a wall screen next to the other speakers (the screen's socket is mocked at
    hub.screen_speakers.start; hub/tests/test_screen_speakers.py covers the socket)."""

    def setUp(self):
        super().setUp()
        from hub import screen_speakers
        from wallscreens.tests.rig import Wall

        screen_speakers.reset()
        self.addCleanup(screen_speakers.reset)
        self.wall = Wall("Great room")
        screen_speakers.mark("chan.x", self.wall.id, "k")
        self.screen = "display:" + self.wall.id
        self.start = mock.Mock(return_value=_done("played"))
        for patcher in (mock.patch("hub.screen_speakers.start", self.start),
                        mock.patch("hub.screen_speakers.volume", return_value=70)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_listed_with_its_label(self):
        self.assertIn((self.screen, "Great room (Wall screen)"), sdk.list_speakers())
        from hub import screen_speakers

        screen_speakers.unmark("chan.x")
        self.assertIn((self.screen, "Great room (Wall screen) - offline"), sdk.list_speakers())

    def test_announce_plays_the_chime_and_speech_on_the_screen(self):
        self.assertEqual(sdk.announce("Dinner", [self.screen], chime="ding-dong", detail=True),
                         {self.screen: sdk.PLAYED})
        public_id, parts, wait, quiet = self.start.call_args.args
        self.assertIsNone(quiet)  # the app didn't ask to respect quiet hours
        self.assertEqual(public_id, self.wall.id)
        self.assertEqual(len(parts), 1)
        self.assertGreater(parts[0]["speech_from"], 0)
        self.assertGreater(wait, parts[0]["speech_from"])

    def test_shared_quiet_hours_keep_screens_quiet_like_the_others(self):
        # #602: a screen takes the same quiet hours as the Sonos next to it, and only when the app asks.
        ids = ["media_player.kitchen", self.screen]
        with mock.patch("hub.quiet_hours.quiet_now", return_value=True), \
                mock.patch("hub.quiet_hours.checker", return_value=lambda: True):
            self.assertEqual(sdk.announce("Hi", ids, detail=True, respect_quiet_hours=True),
                             {"media_player.kitchen": sdk.QUIET, self.screen: sdk.QUIET})
            self.assertEqual(sdk.announce("Hi", [self.screen], respect_quiet_hours=True), sdk.QUIET)
            self.play_clip.assert_not_called()
            self.start.assert_not_called()
            # Without the flag, quiet hours change nothing, for either.
            self.assertEqual(sdk.announce("Hi", ids, detail=True),
                             {"media_player.kitchen": sdk.PLAYED, self.screen: sdk.PLAYED})
        self.start.assert_called_once()
        self.assertIsNone(self.start.call_args.args[3])  # no quiet() handed to the web loop either

    def test_dark_overnight_alone_never_silences_a_screen(self):
        # The display is in its Dark overnight window right now (the rig runs on UTC).
        from django.utils import timezone

        from hub.quiet_hours import site_tz

        local = timezone.now().astimezone(site_tz())
        minute = local.hour * 60 + local.minute
        night = {"from": (minute - 60) % 1440, "until": (minute + 60) % 1440, "offset": 0}
        ids = ["media_player.kitchen", self.screen]
        with mock.patch("display.schedule.window", return_value=night):
            self.assertEqual(sdk.announce("Hi", ids, detail=True),
                             {"media_player.kitchen": sdk.PLAYED, self.screen: sdk.PLAYED})
            # It is the hub's quiet hours (the display's night makes them), for everyone who respects them.
            self.assertEqual(sdk.announce("Hi", ids, detail=True, respect_quiet_hours=True),
                             {"media_player.kitchen": sdk.QUIET, self.screen: sdk.QUIET})
        self.start.assert_called_once()

    def test_the_web_loop_gets_the_same_quiet_check(self):
        night = mock.Mock(return_value=False)
        with mock.patch("hub.quiet_hours.quiet_now", return_value=False), \
                mock.patch("hub.quiet_hours.checker", return_value=night):
            self.assertEqual(sdk.announce("Hi", [self.screen], detail=True, respect_quiet_hours=True),
                             {self.screen: sdk.PLAYED})
        self.assertIs(self.start.call_args.args[3], night)

    def test_play_follows_the_hubs_night_rule_like_the_others(self):
        with mock.patch.object(hub, "night_now", return_value=True):
            with self.assertRaisesRegex(sdk.AnnounceError, "night"):
                sdk.play(speech(), [self.screen])
            self.start.assert_not_called()
            self.assertEqual(sdk.play(speech(), ["media_player.kitchen", self.screen], night=True, detail=True),
                             {"media_player.kitchen": sdk.PLAYED, self.screen: sdk.PLAYED})

    def test_quiet_begins_while_waiting_for_the_turn(self):
        answers = iter([False, True])  # not quiet before the speech is made; quiet once it's our turn
        with mock.patch("hub.quiet_hours.quiet_now", side_effect=lambda: next(answers)):
            self.assertEqual(sdk.announce("Hi", [self.screen], detail=True, respect_quiet_hours=True),
                             {self.screen: sdk.QUIET})
        self.start.assert_not_called()

    def test_result_shapes_with_a_quiet_screen(self):
        # Quiet hours began on the web loop, right before the screen's speak (the last check).
        self.start.return_value = _done("quiet", "quiet")
        ids = ["media_player.kitchen", self.screen]
        with mock.patch("hub.quiet_hours.quiet_now", return_value=False), \
                mock.patch("hub.quiet_hours.checker", return_value=lambda: False):
            self.assertEqual(sdk.announce("Hi", ids, respect_quiet_hours=True), [])  # nothing failed
            self.play_clip.side_effect = RuntimeError("rejected")
            # Sonos failed, screen quiet: the Sonos is the failure; the quiet screen isn't, so no AnnounceError.
            self.assertEqual(sdk.announce("Hi", ids, respect_quiet_hours=True), ["media_player.kitchen"])

    def test_page_errors_and_busy_are_failures_with_reasons(self):
        for answer in (("failed", "error"), ("failed", "busy"), ("failed", "timeout")):
            with self.subTest(answer):
                self.start.return_value = _done(*answer)
                reasons = {}
                self.assertEqual(hub.HubSpeakers().announce("Hi", [self.screen], detail=True, reasons=reasons),
                                 {self.screen: sdk.FAILED})
                self.assertEqual(reasons[self.screen], answer[1])
                with self.assertRaises(sdk.AnnounceError):
                    sdk.announce("Hi", [self.screen])
        # A mixed call: the screen failing doesn't fail the Sonos that played.
        self.start.return_value = _done("failed", "busy")
        self.assertEqual(sdk.announce("Hi", ["media_player.kitchen", self.screen]), [self.screen])

    def test_offline_and_volume_zero(self):
        from hub import screen_speakers

        with mock.patch("hub.screen_speakers.volume", return_value=0):
            reasons = {}
            self.assertEqual(hub.HubSpeakers().announce("Hi", [self.screen], detail=True, reasons=reasons),
                             {self.screen: sdk.UNSUPPORTED})
            self.assertEqual(reasons[self.screen], "volume_0")
        screen_speakers.unmark("chan.x")
        self.assertEqual(sdk.announce("Hi", [self.screen], detail=True), {self.screen: sdk.OFFLINE})
        self.start.assert_not_called()

    def test_play_on_a_screen(self):
        self.assertEqual(sdk.play(speech(), [self.screen], detail=True), {self.screen: sdk.PLAYED})
        parts = self.start.call_args.args[1]
        self.assertEqual([p["speech_from"] for p in parts], [0.0])

    def test_play_hands_the_calls_own_volume_to_the_screen(self):
        # #606 / #605 item 2: the screen caps at min(call, its Pop-up sound volume); the cap itself is applied
        # on the web loop (hub/tests/test_screen_speakers.py). The Sonos max_volume cap isn't the screen's.
        for given, sent in ((30, 30), (90, 90), (None, None)):
            with self.subTest(given=given), mock.patch.object(hub, "max_volume", return_value=60):
                self.start.reset_mock()
                self.assertEqual(sdk.play(speech(), [self.screen], volume=given, detail=True),
                                 {self.screen: sdk.PLAYED})
                self.assertEqual(self.start.call_args.kwargs.get("volume"), sent)

    def test_announce_keeps_the_screens_own_volume(self):
        sdk.announce("Hi", [self.screen], volume=20, detail=True)
        self.assertIsNone(self.start.call_args.kwargs.get("volume"))


class SharedQuietHoursTests(BackendCase):
    """#602 class of bug: every kind of speaker takes the same quiet hours, at every check point.

    A new route (or a route with its own quiet rule) fails here: each one is QUIET with nothing sent while the
    app respects quiet hours and they're on, and PLAYED outside them."""

    def setUp(self):
        super().setUp()
        from hub import screen_speakers
        from wallscreens.tests.rig import Wall

        screen_speakers.reset()
        self.addCleanup(screen_speakers.reset)
        wall = Wall("Great room")
        screen_speakers.mark("chan.x", wall.id, "k")
        self.start = mock.Mock(return_value=_done("played"))
        for patcher in (mock.patch("hub.screen_speakers.start", self.start),
                        mock.patch("hub.screen_speakers.volume", return_value=70)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.kinds = {
            "sonos": "media_player.kitchen",
            "alexa": "alexa:1:media_player.echo",
            "ha_media": "media_player.tv",
            "display": "display:" + wall.id,
        }

    def sent(self):
        return self.play_clip.call_count + self.call.call_count + self.start.call_count

    def test_every_route_is_covered(self):
        self.assertEqual(set(self.kinds), set(hub.ROUTES))

    def test_quiet_at_every_check_point_for_every_kind(self):
        points = {
            "before": {"quiet_now": [True], "checker": False},
            "at the turn": {"quiet_now": [False, True], "checker": False},
            "right before sending": {"quiet_now": [False, False], "checker": True},
        }
        for kind, sid in self.kinds.items():
            for point, how in points.items():
                with self.subTest(kind=kind, point=point):
                    for m in (self.play_clip, self.call, self.start):
                        m.reset_mock()
                    answers = iter(how["quiet_now"])
                    with mock.patch("hub.quiet_hours.quiet_now", side_effect=lambda: next(answers, False)), \
                            mock.patch("hub.quiet_hours.checker", return_value=lambda: how["checker"]):
                        self.assertEqual(sdk.announce("Hi", [sid], detail=True, respect_quiet_hours=True),
                                         {sid: sdk.QUIET})
                    self.assertEqual(self.sent(), 0)

    def test_every_kind_plays_outside_quiet_hours(self):
        for kind, sid in self.kinds.items():
            with self.subTest(kind=kind), \
                    mock.patch("hub.quiet_hours.quiet_now", return_value=False), \
                    mock.patch("hub.quiet_hours.checker", return_value=lambda: False):
                for m in (self.play_clip, self.call, self.start):
                    m.reset_mock()
                self.assertEqual(sdk.announce("Hi", [sid], detail=True, respect_quiet_hours=True),
                                 {sid: sdk.PLAYED})
                self.assertEqual(self.sent(), 1)

    def test_display_night_is_not_a_speaker_rule(self):
        # Dark overnight on and the display in it, quiet hours not respected: every kind plays alike.
        with mock.patch("display.schedule.window", return_value={"from": 0, "until": 1439, "offset": 0}):
            got = sdk.announce("Hi", list(self.kinds.values()), detail=True)
        self.assertEqual(got, dict.fromkeys(self.kinds.values(), sdk.PLAYED))
