from unittest import mock

import requests
from bdh_sdk import speakers
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import speech, vault
from .models import AppSetting, Speaker, SpeechClip
from hub.tests import clocks

# Every test here runs at 23:30 and at 12:00, so one that leans on the time of day fails on every run.
load_tests = clocks.night_and_noon

KEY = b"\x07" * 32
AZURE_SECRET = "azure-speech-key-0123456789abcdef"
GOOGLE_AUDIO = (b"ID3-google", "audio/mpeg")


def _resp(status=200, content=b"ID3-azure", json=None):
    r = mock.Mock(status_code=status, content=content)
    r.json.return_value = json
    return r


class SpeechCase(TestCase):
    def setUp(self):
        vault.set_provider(vault.StaticKeyProvider(("k1", KEY)))
        self.addCleanup(vault.set_provider, None)
        speech.clear_memory()
        speech.clear_voices()
        self.addCleanup(speech.clear_memory)
        # The SDK's own Home Assistant clip cache too, or a test that runs twice gets its first run's clip.
        patcher = mock.patch.dict(speakers._tts_cache, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Nothing here may reach the network.
        for target in ("requests.post", "requests.get"):
            patcher = mock.patch(f"hub_settings.speech.{target}", side_effect=AssertionError("network"))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.google = mock.Mock(return_value=GOOGLE_AUDIO)
        patcher = mock.patch.dict(speech._ENGINE_FUNCS, {speech.GOOGLE: self.google})
        patcher.start()
        self.addCleanup(patcher.stop)

    def use_azure(self, voice=None):
        AppSetting.objects.create(app_id="hub", key=speech.ENGINE_KEY, value=speech.AZURE)
        if voice:
            AppSetting.objects.create(app_id="hub", key=speech.VOICE_KEY, value=voice)
        vault.set_secret(speech.VAULT_OWNER, speech.AZURE_KEY, AZURE_SECRET)


class SynthTests(SpeechCase):
    def test_installed_as_sdk_synth(self):
        self.assertIs(speakers._synth, speech.synth)

    def test_google_by_default_then_cached(self):
        self.assertEqual(speech.synth(" Dinner   is ready "), GOOGLE_AUDIO)
        self.google.assert_called_once()
        self.assertEqual(self.google.call_args.args[0], "Dinner is ready")
        clip = SpeechClip.objects.get()
        self.assertEqual((clip.engine, clip.voice, bytes(clip.audio)), ("google", "", GOOGLE_AUDIO[0]))
        speech.clear_memory()  # from the database this time
        self.assertEqual(speech.synth("Dinner is ready", "AvaNeural"), GOOGLE_AUDIO)
        self.google.assert_called_once()

    def test_azure_request(self):
        self.use_azure()
        with mock.patch("hub_settings.speech.requests.post", return_value=_resp()) as post:
            self.assertEqual(speech.synth("Fish & chips <now>", "AvaNeural"), (b"ID3-azure", "audio/mpeg"))
        url = post.call_args.args[0]
        self.assertEqual(url, "https://westus3.tts.speech.microsoft.com/cognitiveservices/v1")
        headers = post.call_args.kwargs["headers"]
        self.assertEqual(headers["Ocp-Apim-Subscription-Key"], AZURE_SECRET)
        self.assertEqual(headers["X-Microsoft-OutputFormat"], "audio-24khz-96kbitrate-mono-mp3")
        self.assertEqual(headers["Content-Type"], "application/ssml+xml")
        body = post.call_args.kwargs["data"].decode()
        self.assertIn("xml:lang=\"en-US\"", body)
        self.assertIn("<voice name=\"en-US-AvaNeural\">Fish &amp; chips &lt;now&gt;</voice>", body)
        self.google.assert_not_called()
        self.assertEqual(SpeechClip.objects.get().voice, "en-US-AvaNeural")

    def test_house_voice_beats_app_voice(self):
        self.use_azure(voice="en-GB-SoniaNeural")
        with mock.patch("hub_settings.speech.requests.post", return_value=_resp()) as post:
            speech.synth("hi", "AvaNeural")
        self.assertIn("en-GB-SoniaNeural", post.call_args.kwargs["data"].decode())

    def test_app_voice_names(self):
        self.assertEqual(speech.azure_voice("AvaNeural", None), "en-US-AvaNeural")
        self.assertEqual(speech.azure_voice("en-AU-NatashaNeural", None), "en-AU-NatashaNeural")
        self.assertEqual(speech.azure_voice("bogus", None), speech.DEFAULT_VOICE)
        self.assertEqual(speech.azure_voice(None, None), speech.DEFAULT_VOICE)

    def test_cache_hit_skips_engine(self):
        self.use_azure()
        with mock.patch("hub_settings.speech.requests.post", return_value=_resp()) as post:
            speech.synth("Dinner")
            speech.clear_memory()
            speech.synth("Dinner")
        post.assert_called_once()

    def test_azure_failure_falls_back_to_google(self):
        self.use_azure()
        with mock.patch("hub_settings.speech.requests.post", return_value=_resp(status=401)), \
                self.assertLogs("hub_settings.speech", "WARNING") as logs:
            self.assertEqual(speech.synth("hi"), GOOGLE_AUDIO)
        self.assertIn("falling back to google", "\n".join(logs.output))
        self.assertNotIn(AZURE_SECRET, "\n".join(logs.output))
        with mock.patch("hub_settings.speech.requests.post", side_effect=requests.ConnectionError(AZURE_SECRET)):
            speech.clear_memory()
            SpeechClip.objects.all().delete()
            self.assertEqual(speech.synth("hi"), GOOGLE_AUDIO)

    def test_google_failure_falls_back_to_home_assistant(self):
        self.google.side_effect = RuntimeError("blocked")
        with self.assertRaises(speech.SpeechError):
            speech.synth("hi")
        with mock.patch("bdh_sdk.ha.get_tts", return_value=(b"HA", "audio/mpeg")) as get_tts, \
                mock.patch("bdh_sdk.speakers._engine", return_value="tts.google_en_com"):
            self.assertEqual(speakers.tts_audio("hi"), (b"HA", "audio/mpeg"))
        get_tts.assert_called_once()
        self.assertFalse(SpeechClip.objects.exists())

    def test_ha_engine_returns_none(self):
        AppSetting.objects.create(app_id="hub", key=speech.ENGINE_KEY, value=speech.HA)
        self.assertIsNone(speech.synth("hi"))
        self.google.assert_not_called()

    def test_text_limits(self):
        for bad in ("", "  ", "x" * 301):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                speech.synth(bad)

    def test_prune_drops_old_clips(self):
        speech.synth("old")
        speech.synth("new")
        SpeechClip.objects.filter(text="old").update(last_used=timezone.now() - timezone.timedelta(days=91))
        call_command("speech_prune", stdout=mock.Mock())
        self.assertEqual(list(SpeechClip.objects.values_list("text", flat=True)), ["new"])

    def test_voice_list_filtered_and_cached(self):
        vault.set_secret(speech.VAULT_OWNER, speech.AZURE_KEY, AZURE_SECRET)
        rows = [
            {"ShortName": "en-US-AvaNeural", "DisplayName": "Ava", "Locale": "en-US", "Gender": "Female",
             "VoiceType": "Neural"},
            {"ShortName": "en-GB-SoniaNeural", "DisplayName": "Sonia", "Locale": "en-GB", "Gender": "Female",
             "VoiceType": "Neural"},
            {"ShortName": "en-XX-NewNeural", "DisplayName": "New", "Locale": "en-XX", "Gender": "Male",
             "VoiceType": "Neural"},
            {"ShortName": "fr-FR-DeniseNeural", "Locale": "fr-FR", "VoiceType": "Neural"},
            {"ShortName": "en-US-Old", "Locale": "en-US", "VoiceType": "Standard"},
        ]
        with mock.patch("hub_settings.speech.requests.get", return_value=_resp(json=rows)) as get:
            self.assertEqual(speech.voices("westus3"), [
                ("en-US-AvaNeural", "Ava (American, Female)"),
                ("en-XX-NewNeural", "New (en-XX, Male)"),
                ("en-GB-SoniaNeural", "Sonia (British, Female)"),
            ])
            speech.voices("westus3")
        get.assert_called_once()
        self.assertEqual(get.call_args.args[0],
                         "https://westus3.tts.speech.microsoft.com/cognitiveservices/voices/list")


class SpeechPageTests(SpeechCase):
    def setUp(self):
        super().setUp()
        User = get_user_model()
        self.staff = User.objects.create_user("staff", password="pw", is_staff=True)
        self.guest = User.objects.create_user("guest", password="pw")
        self.url = reverse("hub_settings_speech")
        self.client.force_login(self.staff)
        patcher = mock.patch("bdh_sdk.speakers.list_speakers", return_value=[("media_player.kitchen", "Kitchen (Sonos)")])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_non_staff_refused(self):
        self.client.force_login(self.guest)
        for name in ("hub_settings_speech", "hub_settings_speech_preview", "hub_settings_speech_test",
                     "hub_settings_speech_voice"):
            with self.subTest(name=name):
                resp = self.client.post(reverse(name), {"engine": "azure", "key": AZURE_SECRET})
                self.assertEqual(resp.status_code, 302)
        self.assertFalse(vault.names(speech.VAULT_OWNER))

    def test_save_azure_key_never_rendered(self):
        resp = self.client.post(self.url, {"engine": "azure", "region": "westus3", "voice": "en-US-AvaNeural",
                                           "key": AZURE_SECRET})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(vault.get_secret(speech.VAULT_OWNER, speech.AZURE_KEY), AZURE_SECRET)
        self.assertEqual(speech.config(), {"engine": "azure", "region": "westus3", "voice": "en-US-AvaNeural"})
        with mock.patch("hub_settings.speech.requests.get", return_value=_resp(status=500)):
            page = self.client.get(self.url).content.decode()
        self.assertNotIn(AZURE_SECRET, page)
        self.assertIn("saved", page)
        self.assertIn("Kitchen (Sonos)", page)

    def test_azure_needs_key_and_bad_values_refused(self):
        resp = self.client.post(self.url, {"engine": "azure", "region": "West US!", "voice": "nope"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(set(resp.context["errors"]), {"key", "region", "voice"})
        self.assertFalse(AppSetting.objects.filter(app_id="hub").exists())

    def test_clear_key(self):
        vault.set_secret(speech.VAULT_OWNER, speech.AZURE_KEY, AZURE_SECRET)
        self.client.post(self.url, {"clear_key": "1"})
        self.assertFalse(speech.key_saved())

    def test_preview_plays_saved_engine(self):
        resp = self.client.post(reverse("hub_settings_speech_preview"), {"text": "Testing"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, GOOGLE_AUDIO[0])
        self.assertEqual(resp["X-Speech-Engine"], "google")

    def test_voice_preview_plays_the_unsaved_voice(self):
        from .speech_views import VOICE_SAMPLE

        self.use_azure(voice="en-US-AvaNeural")
        rows = [{"ShortName": v, "DisplayName": v, "Locale": v[:5], "Gender": "Female", "VoiceType": "Neural"}
                for v in ("en-US-AvaNeural", "en-GB-SoniaNeural")]
        url = reverse("hub_settings_speech_voice")
        pick = {"engine": "azure", "region": "westus3", "voice": "en-GB-SoniaNeural"}
        with mock.patch("hub_settings.speech.requests.get", return_value=_resp(json=rows)), \
                mock.patch("hub_settings.speech.requests.post", return_value=_resp(content=b"ID3-sonia")) as post:
            resp = self.client.post(url, pick)
            again = self.client.post(url, pick)
            bad = [self.client.post(url, {**pick, "voice": v}).status_code
                   for v in ("en-US-MadeUpNeural", "<speak>x</speak>", "")]
        self.assertEqual((resp.status_code, resp["Content-Type"], resp.content, resp["X-Speech-Engine"]),
                         (200, "audio/mpeg", b"ID3-sonia", "azure"))
        self.assertEqual(again.content, b"ID3-sonia")
        post.assert_called_once()  # the second came from the clip cache
        self.assertIn("<voice name=\"en-GB-SoniaNeural\">" + VOICE_SAMPLE, post.call_args.kwargs["data"].decode())
        self.assertEqual(bad, [400, 400, 400])
        self.assertEqual(speech.config()["voice"], "en-US-AvaNeural")  # nothing saved
        self.assertTrue(SpeechClip.objects.filter(voice="en-GB-SoniaNeural", text=VOICE_SAMPLE).exists())

    def test_voice_preview_without_a_key_is_the_engine_default(self):
        resp = self.client.post(reverse("hub_settings_speech_voice"),
                                {"engine": "azure", "voice": "en-GB-SoniaNeural"})
        self.assertEqual((resp.status_code, resp.content, resp["X-Speech-Engine"]),
                         (200, GOOGLE_AUDIO[0], "google"))
        self.google.side_effect = RuntimeError("blocked")
        speech.clear_memory()
        SpeechClip.objects.all().delete()
        resp = self.client.post(reverse("hub_settings_speech_voice"), {"engine": "google", "voice": "en-US-AvaNeural"})
        self.assertEqual(resp.status_code, 502)
        self.assertIn("Google", resp.json()["message"])

    def test_speaker_test(self):
        from . import speakers as hub_speakers

        played = mock.Mock(side_effect=lambda text, ids, **kw: {i: "played" for i in ids})
        with mock.patch.object(hub_speakers.HubSpeakers, "announce", played) as announce:
            resp = self.client.post(reverse("hub_settings_speech_test"),
                                    {"text": "Testing", "speaker": "media_player.kitchen"})
            self.assertTrue(resp.json()["ok"])
            self.assertEqual(announce.call_args.args, ("Testing", ["media_player.kitchen"]))
            self.assertTrue(announce.call_args.kwargs["detail"])
            resp = self.client.post(reverse("hub_settings_speech_test"), {"speaker": "media_player.elsewhere"})
            self.assertEqual(resp.status_code, 400)
            announce.assert_called_once()
            Speaker.objects.create(native_id="sonos:RINCON_X", kind=Speaker.SONOS, name="Deck")
            resp = self.client.post(reverse("hub_settings_speech_test"), {"text": "Hi", "speaker": "sonos:RINCON_X"})
            self.assertEqual(resp.json(), {"ok": True, "tone": "ok", "message": "Played on Deck (Sonos)."})
            self.assertEqual(announce.call_args.args, ("Hi", ["sonos:RINCON_X"]))

    def test_speakers_section(self):
        Speaker.objects.create(native_id="sonos:RINCON_X", kind=Speaker.SONOS, name="Deck", online=False,
                               legacy_id="media_player.deck", caps={"audio": True, "audio_clip": True})
        page = self.client.get(self.url).content.decode()
        self.assertIn("sonos:RINCON_X", page)
        self.assertIn("media_player.deck", page)
        with mock.patch("hub_settings.speakers.inventory.refresh") as refresh:
            self.assertEqual(self.client.post(self.url, {"refresh_speakers": "1"}).status_code, 302)
        refresh.assert_called_once_with(force=True)
        resp = self.client.post(self.url, {"engine": "google", "max_volume": "101", "lan_base": "hub.lan/x"})
        self.assertEqual(set(resp.context["errors"]), {"max_volume", "lan_base"})
        resp = self.client.post(self.url, {"engine": "google", "max_volume": "45", "lan_base": "http://10.0.0.2:8000/"})
        self.assertEqual(resp.status_code, 302)
        from . import speakers as hub_speakers

        self.assertEqual((hub_speakers.max_volume(), hub_speakers.lan_base_override()), (45, "http://10.0.0.2:8000"))

    def test_offer_for_announcements_switch(self):
        Speaker.objects.create(native_id="alexa:1:media_player.rivian", kind=Speaker.ALEXA, name="Rivian")
        url = reverse("hub_settings_speaker_enabled")
        self.assertIn('data-speaker="alexa:1:media_player.rivian" checked', self.client.get(self.url).content.decode())
        resp = self.client.post(url, {"id": "alexa:1:media_player.rivian", "enabled": "0"})
        self.assertEqual(resp.json(), {"ok": True, "enabled": False})
        self.assertFalse(Speaker.objects.get(name="Rivian").enabled)
        self.assertIn('<tr class="disabled">', self.client.get(self.url).content.decode())
        self.assertEqual(self.client.post(url, {"id": "nope", "enabled": "1"}).status_code, 404)
        self.assertEqual(self.client.post(url, {"id": "alexa:1:media_player.rivian", "enabled": "x"}).status_code,
                         400)
        self.assertEqual(self.client.get(url).status_code, 405)
        # Only staff may switch it.
        self.client.force_login(self.guest)
        self.assertEqual(self.client.post(url, {"id": "alexa:1:media_player.rivian", "enabled": "1"}).status_code,
                         302)
        self.client.logout()
        self.assertEqual(self.client.post(url, {"id": "alexa:1:media_player.rivian", "enabled": "1"}).status_code,
                         302)
        self.assertFalse(Speaker.objects.get(name="Rivian").enabled)

class ScreenSpeakerPageTests(SpeechPageTests):
    """Wall screens on Settings → Speech (#597): the table row, the switch, the card note and the Test texts."""

    def setUp(self):
        super().setUp()
        from hub import screen_speakers, screens
        from wallscreens.tests.rig import Wall

        screens.reset()
        screen_speakers.reset()
        self.addCleanup(screens.reset)
        self.addCleanup(screen_speakers.reset)
        self.great = Wall("Great room")
        self.lobby = Wall("Lobby Screen")
        self.lobby.check_in()  # its kiosk says 1.18
        self.lobby.connect()
        screen_speakers.mark("chan.great", self.great.id, "k")
        self.gid = "display:" + self.great.id

    def test_table_rows_and_status(self):
        page = self.client.get(self.url)
        rows = {r["row"].name: r for r in page.context["speaker_rows"]}
        self.assertEqual((rows["Great room"]["status"], rows["Great room"]["can"]), ("online", "Plays audio"))
        self.assertEqual(rows["Lobby Screen"]["status"], "update")
        html = page.content.decode()
        self.assertIn('<span class="dot upd" aria-hidden="true"></span>Needs update', html)
        self.assertIn("Wall screen", html)
        self.assertNotIn("Apps may use either id", html)
        self.assertIn("Doesn&rsquo;t apply to wall screens; they use their Pop-up sound volume.", html)
        self.assertIn("own speaker at its Pop-up sound volume (", html)
        self.assertNotIn("Pop-up chime", html)

    def test_screens_come_first_on_the_page(self):
        # #601: the Speakers table and the Test picker both start with the wall screens.
        import re

        from .speakers import HubSpeakers, inventory
        from .test_speaker_order import TABLE_OTHERS, assert_screens_first, make_mixed

        make_mixed()
        screens = [self.gid, "display:" + self.lobby.id]  # "Great room", "Lobby Screen"
        with mock.patch.object(inventory, "_safe_refresh"), \
                mock.patch("bdh_sdk.speakers.list_speakers", side_effect=HubSpeakers().list_speakers):
            page = self.client.get(self.url)
        assert_screens_first(self, [r["row"].native_id for r in page.context["speaker_rows"]], screens,
                             TABLE_OTHERS)
        assert_screens_first(self, [i for i, _label in page.context["speakers"]], screens)
        html = page.content.decode()
        # The rendered order, not just the context: table rows, then the Test picker's options.
        assert_screens_first(self, re.findall(r'data-speaker="([^"]+)"', html), screens, TABLE_OTHERS)
        options = re.findall(r'<option value="((?:display|sonos|alexa|ha):[^"]+)"', html)
        assert_screens_first(self, options, screens)

    def test_display_card_heading_matches_the_speech_texts(self):
        # Speech says "Pop-up sound volume"; the Display card it points at must be called that.
        html = self.client.get(reverse("display_settings")).content.decode()
        self.assertIn("<h3>Pop-up sound</h3>", html)
        self.assertIn("Also sets how loud announcements play on this screen. 0 turns them off.", html)
        self.assertNotIn("Pop-up chime", html)
        # The setting's own label (validation errors, settings lists) says the same.
        from display.options import SETTINGS

        self.assertEqual({s.key: s.label for s in SETTINGS}["chime_volume"], "Pop-up sound volume")

    def test_switch(self):
        from .models import ScreenSpeakerSetting

        url = reverse("hub_settings_speaker_enabled")
        self.assertEqual(self.client.post(url, {"id": self.gid, "enabled": "0"}).json(), {"ok": True, "enabled": False})
        self.assertFalse(ScreenSpeakerSetting.objects.get(public_id=self.great.id).enabled)
        from .speakers import inventory
        self.assertNotIn(self.gid, dict(inventory.pairs()))
        self.assertEqual(self.client.post(url, {"id": "display:nope", "enabled": "0"}).status_code, 404)
        self.client.post(url, {"id": self.gid, "enabled": "1"})
        self.assertTrue(ScreenSpeakerSetting.objects.get(public_id=self.great.id).enabled)

    def test_card_names_the_apps_that_dont_get_screens(self):
        from broker.tests.base import make_install, manifest

        from .speech_views import apps_sentence

        self.assertEqual(apps_sentence(), "")
        self.assertNotIn("Apps that already speak", self.client.get(self.url).content.decode())
        make_install("timers", requested=["alerts", "speakers"], manifest=manifest(id="timers", name="Timers", tiles=[]))
        self.assertEqual(apps_sentence(), "Apps that already speak through pop-ups on the screen, such as Timers, "
                                          "don't list wall screens.")
        make_install("shuttle", requested=["alerts", "speakers"], manifest=manifest(id="shuttle", name="Shuttle", tiles=[]))
        # Allowlisted (their alerts are silenced) or without alerts: they do list screens.
        make_install("announcements", requested=["alerts", "speakers"],
                     manifest=manifest(id="announcements", name="Announcements", tiles=[]))
        make_install("radio", requested=["speakers"], manifest=manifest(id="radio", name="Radio", tiles=[]))
        text = apps_sentence()
        self.assertEqual(text, "Apps that already speak through pop-ups on the screen, such as Shuttle and Timers, "
                               "don't list wall screens.")
        self.assertIn(text, self.client.get(self.url).content.decode().replace("&#x27;", "'"))

    def test_test_texts(self):
        from hub import screen_speakers as ss

        from . import speakers as hub_speakers

        from hub import navpath

        cases = [
            ("played", "", "ok", "Played on Great room (Wall screen)."),
            ("offline", "offline", "error",
             "Great room (Wall screen) is offline. Check that the screen is on and showing the hub."),
            ("offline", "old_kiosk", "neutral",
             "Great room (Wall screen) can't play announcements until its BDH Display app is updated "
             "(it has 1.18; needs 1.24 or later)."),
            ("offline", "old_kiosk_unknown", "neutral", "Great room (Wall screen) needs BDH Display 1.24 or later."),
            ("quiet", "quiet", "neutral", "Not played: Great room (Wall screen) is in quiet hours."),
            ("unsupported", "volume_0", "neutral",
             f"Not played: Great room (Wall screen) has Pop-up sound volume at 0 ({navpath.settings('Display')})."),
            ("unsupported", "switched_off", "neutral", "Not played: Great room (Wall screen) is switched off for announcements."),
            ("failed", "busy", "neutral", "Not played: Great room (Wall screen) was busy with the doorbell or the "
                                          "voice assistant. Try again in a moment."),
        ] + [("failed", r, "error", "Sent, but Great room (Wall screen) didn't confirm it played.")
             for r in ("timeout", "error", "gone", "busy_hub", "something_new")]
        # The version an old_kiosk text names is the screen's last check-in.
        self.great.screen.__class__.objects.filter(pk=self.great.screen.pk).update(app_version="1.18")
        for status, reason, tone, text in cases:
            def fake(_self, message, ids, detail=False, reasons=None, **kw):
                if reason:
                    reasons[ids[0]] = reason
                return {ids[0]: status}

            with self.subTest(reason=reason or status), mock.patch.object(hub_speakers.HubSpeakers, "announce", fake):
                got = self.client.post(reverse("hub_settings_speech_test"), {"text": "Hi", "speaker": self.gid}).json()
                self.assertEqual((got["tone"], got["message"]), (tone, text))
                self.assertEqual(got["ok"], status == "played")
                self.assertNotIn(" - offline", got["message"])
        self.assertEqual(ss.OLD_KIOSK, "old_kiosk")
        # Offline: the label in the text never carries the picker's " - offline".
        ss.unmark("chan.great")

        def offline(_self, message, ids, detail=False, reasons=None, **kw):
            reasons[ids[0]] = "offline"
            return {ids[0]: "offline"}

        with mock.patch.object(hub_speakers.HubSpeakers, "announce", offline):
            got = self.client.post(reverse("hub_settings_speech_test"), {"text": "Hi", "speaker": self.gid}).json()
        self.assertEqual(got["message"], "Great room (Wall screen) is offline. Check that the screen is on and showing the hub.")
